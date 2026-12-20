"""Optional pre-screen observations. Only the separate blue_dot/ tree is writable."""
from __future__ import annotations

from collections import Counter
import copy
import gzip
import hashlib
import json
import os
from pathlib import Path
import tempfile

import numpy as np
import pandas as pd

TRACKS = {"KOSPI": "KR", "KOSDAQ": "KR", "SP500": "US", "NASDAQ100": "US"}
HORIZONS = (5, 10, 20)


def grade(history, benchmark, features, calendar):
    """Use the official flag only when every session has an observed denominator."""
    if not features or history.empty or benchmark.empty:
        return "unknown"
    day = pd.Timestamp(features["as_of"])
    if day != benchmark.index[-1] or day != history.index[-1]:
        return "late"
    stock = history.tail(252)
    if len(stock) < 180 or not features["volume_observed"]:
        return "unknown"
    if not stock.index.equals(calendar.sessions_in_range(stock.index[0], day)):
        return "unknown"
    for frame in (stock, benchmark.reindex(stock.index)):
        close = frame.Close
        if not (np.isfinite(close) & close.gt(0)).all() or not frame["_session_confirmed"].eq(True).fillna(False).all():
            return "unknown"
    if "IsHalt" in stock and not stock.IsHalt.tail(1).eq(False).fillna(False).all():
        return "unknown"
    return "dot" if features["rs_blue_dot"] else "off"


def metrics(path, signal_close, calendar, horizon):
    """Descriptive next-open path only. No simulated order or official performance."""
    if len(path) != horizon + 1 or not path.index.equals(
            calendar.sessions_in_range(path.index[0], path.index[-1])):
        return None
    if path.Close.iloc[0] != signal_close:
        return None
    if "IsHalt" in path and not path.IsHalt.eq(False).fillna(False).all():
        return None
    if "Stock Splits" in path and not path["Stock Splits"].eq(0).fillna(False).all():
        return None
    flags = ["_session_confirmed", "_raw_open_valid", "_raw_ohlc_valid"]
    if not set(flags) <= set(path) or not path[flags].eq(True).fillna(False).all().all():
        return None
    p = path.iloc[1:][["Open", "High", "Low", "Close"]]
    if not (np.isfinite(p) & p.gt(0)).all().all():
        return None
    if (p.High < p[["Open", "Close"]].max(axis=1)).any() or (p.Low > p[["Open", "Close"]].min(axis=1)).any():
        return None
    entry = float(p.Open.iloc[0])
    values = {"return": p.Close.iloc[-1], "mae": p.Low.min(), "mfe": p.High.max()}
    result = {name: round((float(value) / entry - 1) * 100, 4) for name, value in values.items()}
    result["path_hash"] = hashlib.sha256(p.to_numpy(dtype=">f8").tobytes()).hexdigest()
    return result


def advance(state, day, data, official, calendar, generated, prices):
    """Keep a one-session checkpoint so a corrected run replaces the same day."""
    if state.get("day", "") > day:
        raise ValueError("older observation")
    prior = state.get("before", {}) if state.get("day") == day else {
        k: state[k] for k in ("active", "signals", "day") if k in state}
    active = dict(prior.get("active", {}))
    signals = copy.deepcopy(prior.get("signals", []))
    rows = []
    for ticker in sorted(active.keys() | data.keys()):
        item = data.get(ticker, {})
        status = item.get("status", "unknown")
        if status != "dot" and ticker not in active:
            continue
        selected, actionable = official.get(ticker, (False, False))
        passed = ticker in official
        if status == "dot":
            status = "continued" if ticker in active else "new"
            if status == "new":
                active[ticker] = day
                signals.append(dict(ticker=ticker, first=day, generated=generated,
                                    close=item["close"], lead=0 if passed else None,
                                    gap_at=None, converted=day if passed else None, results={}))
        elif status == "off":
            status = "ended"
        rows.append(dict(ticker=ticker, name=item.get("name", ""), state=status,
                         first=active[ticker], passed=passed, selected=selected,
                         actionable=actionable, reason=item.get("reason", "")))
        if status == "ended":
            del active[ticker]

    sessions = calendar.sessions
    current = sessions.get_loc(pd.Timestamp(day))
    retained = []
    for signal in signals:
        start = sessions.get_loc(pd.Timestamp(signal["first"]))
        age = current - start
        if age > 60:
            continue
        retained.append(signal)
        if not age:
            continue
        ticker = signal["ticker"]
        if signal["lead"] is None and signal["gap_at"] is None:
            previous = sessions.get_loc(pd.Timestamp(prior["day"])) - start
            if previous < 20 and previous + 1 != age:
                signal["gap_at"] = previous + 1
            elif age <= 20:
                if ticker in official:
                    signal.update(lead=age, converted=day)
                elif ticker not in data or data[ticker]["status"] in ("late", "unknown"):
                    signal["gap_at"] = age
        for horizon in HORIZONS:
            key = str(horizon)
            if age < horizon or key in signal["results"]:
                continue
            result = None
            try:
                entry = sessions[start + 1]
                end = sessions[start + horizon]
                if pd.Timestamp(signal["generated"]) < calendar.session_open(entry) and (
                        pd.Timestamp(generated) >= calendar.session_close(end)):
                    path = prices(ticker).loc[sessions[start]:end]
                    result = metrics(path, signal["close"], calendar, horizon)
                    for earlier, old in signal["results"].items():
                        if old is None or int(earlier) >= horizon:
                            continue
                        prefix = metrics(path.iloc[:int(earlier)+1], signal["close"], calendar, int(earlier))
                        if prefix != old:
                            result = None
                            break
            except (KeyError, TypeError, ValueError, OSError, IndexError):
                pass
            signal["results"][key] = result
    state.update(before=prior, day=day, active=active, signals=retained)
    return rows


def encode(obj):
    return json.dumps(obj, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()


def policy_hash(cfg):
    # The core cache key does not cover ranking, liquidity or benchmark changes.
    inputs = {key: cfg.get(key, {}) for key in ("universe", "market", "screen", "market_regime")}
    return hashlib.sha256(encode(dict(method="blue-dot-v1", inputs=inputs))).hexdigest()


def publish(base, manifest, scans, candidates, load_prices, calendar_for, *, cfg):
    root = Path(base) / "blue_dot"
    target = root / "latest.json.gz"
    raw = (base / "latest/manifest.json").read_bytes()
    if json.loads(raw) != manifest:
        raise ValueError("core moved")
    policy = policy_hash(cfg)
    tracks = {}
    if target.exists():
        with gzip.open(target, "rb") as stream:
            prior = stream.read(16_000_001)
        if len(prior) > 16_000_000:
            raise ValueError("invalid archive size")
        old = json.loads(prior)
        if old["schema"] != 1 or old["sha256"] != hashlib.sha256(encode(old["body"])).hexdigest():
            raise ValueError("invalid observation archive")
        body = old["body"]
        if body.get("policy") != policy:
            raise ValueError("observation rules changed")
        if body["config"] != manifest["config_hash"] or pd.Timestamp(body["generated"]) > pd.Timestamp(manifest["generated_at"]):
            raise ValueError("incompatible observation")
        tracks = body["tracks"]
    records = candidates.to_dict("records")
    for track, market in TRACKS.items():
        day = manifest["as_of"][track]
        if market == "KR" and pd.Timestamp(day).year > 2026:
            raise ValueError("unreviewed calendar")
        data = scans[track]
        official = {}
        for rec in records:
            if rec["sub_market"] != track:
                continue
            ticker = str(rec["ticker"])
            if ticker in official or rec["market"] != market or ticker not in data:
                raise ValueError("ambiguous candidate")
            if not data[ticker].get("eligible_snapshot", True):
                continue
            if rec.get("as_of") != day or data[ticker]["status"] == "late":
                data = {**data, ticker: {**data[ticker], "status": "late"}}
                continue
            official[ticker] = tuple(str(rec[k]).lower() in ("true", "1", "1.0")
                                     for k in ("selected", "is_actionable"))
        state = tracks.setdefault(track, {})
        # Preserve prior edition fingerprints without duplicating the full universe.
        versions = state.setdefault("editions", [])
        digest = hashlib.sha256(raw).hexdigest()
        same_day = bool(versions and versions[-1]["day"] == day)
        prior_rows = state.get("rows", [])
        prior_signals = state.get("signals", [])
        state["rows"] = advance(state, day, data, official, calendar_for(market),
                                manifest["generated_at"], lambda ticker: load_prices(market, ticker))
        for signal in state["signals"]:
            if signal["first"] == day:
                signal["origin"] = digest
        if not versions or versions[-1]["sha256"] != digest:
            if same_day:
                # Save only revised observations, never a second analytic cohort.
                visible = {r["ticker"]: r for r in state["rows"]}
                latest = {(s["ticker"], s["first"]): s for s in state["signals"]}
                versions[-1]["revised_rows"] = [r for r in prior_rows if visible.get(r["ticker"]) != r]
                versions[-1]["revised_signals"] = [
                    s for s in prior_signals if latest.get((s["ticker"], s["first"])) != s]
            versions.append(dict(day=day, sha256=digest))
        state["editions"] = versions[-180:]
        state["coverage"] = dict(Counter(row["status"] for row in data.values()))
    body = dict(tracks=tracks, policy=policy, generated=manifest["generated_at"], config=manifest["config_hash"],
                manifest_sha256=hashlib.sha256(raw).hexdigest())
    payload = encode(dict(schema=1, body=body, sha256=hashlib.sha256(encode(body)).hexdigest()))
    if len(payload) > 16_000_000:
        raise ValueError("observation capacity exceeded")
    packed = gzip.compress(payload, mtime=0)
    if len(packed) > 8_000_000:
        raise ValueError("packed observation too large")
    root.mkdir(exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=root, delete=False) as tmp:
        path = Path(tmp.name)
    try:
        path.write_bytes(packed)
        if (base / "latest/manifest.json").read_bytes() != raw:
            raise ValueError("core moved")
        os.replace(path, target)
    finally:
        path.unlink(missing_ok=True)


class Scan:
    """Transient per-track records. Never add observation columns to official rows."""

    def __init__(self, market, calendar):
        self.calendar = calendar
        self.data = {t: {} for t, m in TRACKS.items() if m == market}
        self.invalid = False

    def add(self, track, ticker, name, history, benchmark, features, exclusion=None):
        try:
            if ticker in self.data[track]:
                self.invalid = True
                return
            if exclusion:
                status = "unknown"
                if not history.empty and not benchmark.empty:
                    if history.index[-1] != benchmark.index[-1]:
                        status = "late"
                    elif (history["_session_confirmed"].iloc[-1] and history.Close.iloc[-1] > 0
                          and history.Volume.iloc[-1] > 0 and not history.iloc[-1].get("IsHalt", False)):
                        status = "off"
            else:
                status = grade(history, benchmark, features, self.calendar)
            self.data[track][ticker] = dict(status=status, name=str(name), reason=exclusion or "",
                                            close=float(features["last_close"]) if status == "dot" else None)
        except (KeyError, ValueError, IndexError, TypeError, AttributeError):
            if track in self.data:
                self.data[track][ticker] = dict(status="unknown", reason="", name=str(name), close=None)
            else:
                self.invalid = True
        except Exception:
            self.invalid = True

    def finish(self, failures, regimes, stale, universe_day=None):
        if self.invalid:
            return {}
        for track, records in self.data.items():
            regime = regimes[track]
            universe_issue = None
            if TRACKS[track] == "KR":
                date = str(universe_day).replace("-", "")
                if not date.isdigit() or len(date) != 8:
                    universe_issue = "unknown"
                elif date != str(regime.get("as_of")).replace("-", ""):
                    universe_issue = "late"
            for ticker, item in records.items():
                if stale or regime.get("regime_quality") != "ok":
                    item["status"] = "late" if stale or regime.get("expected_as_of") != regime.get("as_of") else "unknown"
                if universe_issue:
                    item["status"] = universe_issue
                item["eligible_snapshot"] = not (stale or universe_issue or regime.get("regime_quality") != "ok")
                item["reason"] = failures[track].get(ticker, {}).get("drop_reason", item.get("reason", ""))
        return self.data
