"""Independent, prospective observation. Invoke as python -m watchlist.sp400_observation."""
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import logging
import math
import os
from time import monotonic

import pandas as pd
from . import trend_watchlist as core
from .sp400_members import constituents
from .sp400_status import HEADER, atomic_json, disable
from .sp400_prices import Prices

BENCH = "IJH"
LIMIT = 20
LOG = logging.getLogger(__name__)


@contextmanager
def timed(metrics, stage):
    start = monotonic()
    try:
        yield
    finally:
        metrics["seconds"][stage] = round(monotonic() - start, 3)


def latest_session(now):
    cal = core.get_calendar("US")
    day = pd.Timestamp(now).tz_convert("America/New_York").date()
    session = cal.date_to_session(day, direction="previous")
    if core.session_ready_times([session], "US").iloc[0] > now:
        session = cal.previous_session(session)
    return session.date().isoformat()


def latest_price(history):
    if history is None or history.empty or "Close" not in history:
        return None
    close = history["Close"].iloc[-1]
    if pd.isna(close) or not math.isfinite(close) or close <= 0:
        return None
    return history.index[-1].date().isoformat(), float(close)


def scan(cfg, members, histories, caps, target, now):
    bench = histories.get(BENCH, pd.DataFrame())
    if len(bench) < 200 or not latest_price(bench) or bench.index[-1] != pd.Timestamp(target):
        raise ValueError("benchmark_missing_or_stale")
    market = cfg["market"]
    below = cfg["market_regime"]["risk_off_below_200dma"]
    preliminary = core.calc_market_regime(bench, below, BENCH)
    floor = market["sp500_min_market_cap_usd"]
    raw, breadth_rows = [], []
    drops = Counter()
    stages = dict(members=len(members), valid_cap=len(caps), current_price=0, price_floor=0,
                  history=0, liquidity=0, features=0)
    drops["시총 미확인"] = len(members) - len(caps)
    for member in members:
        t = member["ticker"]
        if t not in caps:
            continue
        h = histories.get(t, pd.DataFrame())
        if h.empty or h.index[-1] != pd.Timestamp(target):
            drops["가격 누락·지연"] += 1
            continue
        stages["current_price"] += 1
        if h.Close.iloc[-1] < market["us_min_price"]:
            drops["주가 하한"] += 1
            continue
        stages["price_floor"] += 1
        if h.Close.count() < cfg["screen"]["min_history_days"]:
            drops["최소 이력"] += 1
            continue
        stages["history"] += 1
        feature = core.compute_features(h, bench, cfg, rs_mode=cfg["screen"]["rs_mode"],
                                        is_risk_off=preliminary["regime"] == "RISK_OFF",
                                        is_megacap=caps[t] >= 200_000_000_000)
        if feature:
            breadth_rows.append(feature)
        value = h.Close * h.Volume
        turnover = max(value.tail(20).mean(), value.tail(5).mean())
        if not math.isfinite(turnover) or turnover < market["sp500_min_avg_daily_value_usd"]:
            drops["거래대금 하한"] += 1
            continue
        stages["liquidity"] += 1
        if feature is None or not math.isfinite(feature["raw_rs"]):
            drops["기술 지표 미확인"] += 1
            continue
        macro, sector = core.map_us_sub_industry(member["gics_sector"], member["industry"])
        raw.append(dict(feature, ticker=t, name=member["name"], macro_theme=macro, sector=sector,
                        market_cap=caps[t], sub_market="SP400"))
    if not stages["current_price"]:
        raise ValueError("no_current_constituent_prices")
    stages["features"] = len(raw)
    breadth = core.compute_universe_breadth(breadth_rows, len(members), target)
    regime = core.calc_market_regime(bench, below, BENCH, breadth, market="US", evaluated_at=now)
    passed, failed = core.apply_percentile_rs_and_filter(raw, cfg, "SP400")
    for row in failed.values():
        # Multi-label reasons overlap; the funnel counts each security once.
        drops.update(reason.split("(")[0] for reason in row["drop_reason"].split(" · "))
    _, sectors, _ = core.build_topdown_sector_tables(raw, pd.DataFrame(passed))
    ranked = sorted(passed, key=lambda r: (-r["rs_score"], -r["raw_rs"], r["ticker"]))
    candidates = [{k: r[k] for k in ("ticker", "name", "sector", "rs_score", "last_close", "as_of")}
                  for r in ranked[:LIMIT]]
    stages.update(technical_pass=len(passed), tracked=len(candidates))
    comparison_raw = [r for r in raw if r["market_cap"] >= floor]
    comparison, _ = core.apply_percentile_rs_and_filter(comparison_raw, cfg, "SP400")
    cap_series = pd.Series(caps, dtype=float)
    return dict(full_scan_date=target, benchmark=BENCH,
                regime={k: regime.get(k) for k in ("regime", "signal_light", "regime_quality", "as_of")},
                breadth=breadth, sectors=sectors.reindex(columns=["sub_rank", "sector", "sector_power",
                        "univ_total", "passed_cnt"]).to_dict("records"),
                stages=stages, rejection_reasons=dict(drops), cap_distribution_usd={
                    k: cap_series.quantile(q) for k, q in (("min", 0), ("p25", .25), ("median", .5),
                                                            ("p75", .75), ("max", 1))},
                with_sp500_floor=dict(floor_usd=floor, valid_cap=int((cap_series >= floor).sum()),
                                      features=len(comparison_raw), technical_pass=len(comparison))), candidates


def refresh(rows, histories, target):
    result = []
    for row in rows:
        row = dict(row)
        h = histories.get(row["ticker"], pd.DataFrame())
        price = latest_price(h)
        if price is not None:
            as_of, close = price
            if row["as_of"] <= as_of <= target:
                row.update(as_of=as_of, last_close=close)
        row["stale"] = row["as_of"] != target
        result.append(row)
    return result


def candidate_charts(rows, histories, previous):
    """Use only the worker's already confirmed inputs, bounded to one grid of candidates."""
    charts = {}
    fields = {"o": "Open", "h": "High", "l": "Low", "c": "Close", "v": "Volume"}
    for row in rows:
        ticker, day = row["ticker"], row["as_of"]
        h = histories.get(ticker)
        old = previous.get(ticker, {})
        if old.get("d") and old["d"][-1] == day and old["c"][-1] == round(row["last_close"], 6):
            charts[ticker] = old
        if h is None or h.empty or not set(fields.values()).issubset(h.columns):
            continue
        confirmed = h.loc[:day]
        if "_session_confirmed" not in confirmed:
            continue
        confirmed = confirmed.loc[confirmed["_session_confirmed"].eq(True)]
        tail = confirmed.tail(130)
        if tail.empty or latest_price(tail) != (day, row["last_close"]):
            continue
        prices = tail[list(fields.values())].apply(pd.to_numeric, errors="coerce")
        valid = (prices.notna().all(axis=1) & prices.lt(math.inf).all(axis=1)
                 & prices.Low.gt(0) & prices.Volume.ge(0)
                 & prices.High.ge(prices[["Open", "Close"]].max(axis=1))
                 & prices.Low.le(prices[["Open", "Close"]].min(axis=1)))
        if "_raw_ohlc_valid" in tail:
            valid &= tail["_raw_ohlc_valid"].eq(True)
        if not valid.all():
            # Only show the contiguous suffix after an invalid source candle.
            prices = prices.loc[prices.index > valid[~valid].index[-1]]
        if len(prices) < 2:
            continue
        chart = {key: prices[col].tolist() for key, col in fields.items()}
        chart["d"] = prices.index.strftime("%Y-%m-%d").tolist()
        for window in (20, 50, 200):
            chart[f"s{window}"] = pd.to_numeric(confirmed.Close, errors="coerce").rolling(window).mean().loc[prices.index].tolist()
        charts[ticker] = chart
    return charts


def observe(directory, enabled, now, cfg, prices, get_members=constituents):
    path = directory / "latest.json"
    if not enabled:
        return disable(directory)
    previous = json.loads(path.read_bytes()) if path.exists() else {}
    target = latest_session(now)
    if previous.get("session", "") >= target:
        return previous
    last = previous.get("scan", {})
    due = not last or len(core.get_calendar("US").sessions_in_range(last["full_scan_date"], target)) >= 3
    metrics = dict(price_targets=0, price_cache_hits=0, price_cache_misses=0, price_missing_or_stale=0,
                   download_batch_calls=0, download_batch_retries=0, download_batch_exceptions=0, http_requests=None, seconds={})
    doc = dict(HEADER, checked_at=now.isoformat(), session=target, mode="full" if due else "tracked",
               status="ok", scan=last, membership=previous.get("membership", {}), metrics=metrics)
    rows = previous.get("candidates", [])
    histories = {}
    attempted = set()
    try:
        if due:
            with timed(metrics, "constituents"):
                snapshot, source_state = get_members(directory / "constituents.json", target, now)
                members = snapshot["members"]
                doc["membership"] = {**{k: v for k, v in snapshot.items() if k != "members"}, **source_state}
            with timed(metrics, "caps"):
                symbols = {r["ticker"] for r in members}
                caps = {k: v for k, v in prices.caps(symbols, metrics).items()
                        if k in symbols and v is not None and math.isfinite(v) and v > 0}
                metrics["cap_unknown_excluded"] = len(symbols) - len(caps)
                if not caps:
                    raise ValueError("no_valid_caps")
                metrics["cap_cache_hits"] = len(symbols) - metrics.get("us_cap_requested", len(symbols))
            with timed(metrics, "prices"):
                attempted = set(caps) | {BENCH}
                histories = prices.histories(sorted(attempted), target, metrics)
            with timed(metrics, "screen"):
                gaps = {}
                for ticker in sorted(caps):
                    frame = histories.get(ticker)
                    price = latest_price(frame)
                    if price and price[0] == target:
                        continue
                    if frame is None or frame.empty:
                        reason = "no_history"
                    elif price is None:
                        reason = "invalid_close"
                    else:
                        reason = "session_mismatch"
                    gaps[ticker] = {
                        "reason": reason,
                        "last_bar": (frame.index[-1].date().isoformat()
                                     if frame is not None and not frame.empty else None),
                    }
                metrics["full_scan_missing_prices"] = len(gaps)
                metrics["full_scan_price_gaps"] = gaps
                if gaps:
                    raise ValueError("incomplete_constituent_prices")
                doc["scan"], rows = scan(cfg, members, histories, caps, target, now)
                doc["scan"]["membership"] = doc["membership"]
    except Exception as exc:
        # Preserve the last completed scan. Daily price refresh still runs.
        LOG.exception("SP400 full scan failed")
        doc.update(status="failed", error=type(exc).__name__, mode="full_failed")
    try:
        with timed(metrics, "tracked_prices"):
            needed = [r["ticker"] for r in rows if r["ticker"] not in attempted]
            if needed:
                histories.update(prices.histories(needed, target, metrics))
            rows = refresh(rows, histories, target)
    except Exception as exc:
        LOG.exception("SP400 tracked price update failed")
        doc.update(status="failed", error=type(exc).__name__)
        rows = refresh(rows, {}, target)
    if doc["status"] == "ok" and (doc["membership"].get("stale") or any(r["stale"] for r in rows)):
        doc["status"] = "stale"
    doc["charts"] = candidate_charts(rows, histories, previous.get("charts", {}))
    doc["candidates"] = rows
    doc["price_as_of"] = max((r["as_of"] for r in rows), default=None)
    doc = core._json_safe(doc)
    size = atomic_json(path, doc)
    LOG.info("SP400 latest_bytes=%d membership_bytes=%d metrics=%s", size,
             (directory / "constituents.json").stat().st_size if (directory / "constituents.json").exists() else 0,
             json.dumps(metrics))
    return doc


def main():
    logging.basicConfig(level=logging.INFO)
    enabled = os.environ.get("SP400_OBSERVATION_ENABLED", "").lower() == "true"
    cfg = core.load_config()
    core.set_regime_params(cfg)
    directory = core.ROOT / "published" / "sp400-observation"
    observe(directory, enabled, datetime.now(timezone.utc), cfg,
            Prices(cfg, core.STATE_DIR, core.ROOT / "sp400-cache"))


if __name__ == "__main__":
    main()
