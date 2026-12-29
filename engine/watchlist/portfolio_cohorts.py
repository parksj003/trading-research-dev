"""Offline Phase 1A cohort calculation. See PORTFOLIO_COHORTS.md."""
from collections import Counter, defaultdict
from datetime import timedelta
from importlib.metadata import version
from numbers import Real
from pathlib import Path
import math
import re

import pandas as pd

from . import market_intelligence as core
from . import trend_watchlist as engine
from .exit_policy_experiments import frame_hash, price_frame, row_valid, session_time, stamp, truth
from .session_calendar import calendar_policy

HORIZONS = (5, 10, 20)
STRATEGIES = ("sequential", "equal10")
SPLIT_EVIDENCE = {
    "KR": ("_split_ratio", "krx:corporate_actions"),
    "US": ("Stock Splits", "yfinance:actions=True"),
}
POLICY = {
    "version": "v1", "model": "conditional_open", "principal": 100,
    "minutes_before_open": 1, "fee_per_leg": 0.0015, "horizons": HORIZONS,
    "primary_horizon": 10, "target_names": 10, "minimum_weight_pct": 2,
    "weight_increment_pct": 0.1, "sizing": "fractional_units_at_maximum_open",
    "exit": "initial_stop_or_maturity_close_halt_defers_due_exit",
    "cohort_key": "market_core_session",
    "entry": "frozen_two_sided_zone_no_retry",
    "price_basis": {"KR": "pykrx:date:adjusted=True", "US": "yfinance:auto_adjust=True"},
    "split_evidence": SPLIT_EVIDENCE,
    "cost_assumption": "all_in_per_side_rate_KR_US",
    "paired_complete_statuses": ["complete", "unfilled", "no_candidate"],
}
PRICE_BASIS = POLICY["price_basis"]
SCREEN_KEYS = (
    "max_position_size_pct", "risk_per_trade_pct", "caution_risk_per_trade_pct",
    "risk_off_risk_per_trade_pct", "slippage_pct", "max_sector_alloc_pct",
    "max_global_theme_alloc_pct", "max_portfolio_risk_pct", "risk_off_max_portfolio_risk_pct",
)
ACTION_FIELDS = ("is_leading_sector", "is_breakout", "is_true_vcp")
# The publisher can supply a fallback theme even with a populated sector.
UNCLASSIFIED = {
    "", "unknown", "none", "null", "nan", "n/a", "일반산업", "미분류",
    "기타·미분류", "기타·일반산업",
}


def identity(document):
    return core.digest(core.encode(document))


def contract():
    root = Path(__file__).parent
    sources = (
        "portfolio_cohorts.py", "portfolio_cohort_store.py", "trend_watchlist.py",
        "exit_policy_experiments.py", "exit_experiment_publish.py", "session_calendar.py",
        "market_intelligence.py",
    )
    return dict(
        POLICY, source_hashes={name: core.digest((root / name).read_bytes()) for name in sources},
        runtime={name: version(name) for name in ("pandas", "numpy", "exchange-calendars")},
        calendars={market: calendar_policy(market) for market in core.TRACKS},
    )


def session_details(market, day):
    if market not in core.TRACKS or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        raise ValueError("INVALID_COHORT_KEY")
    entry = core.offset(market, day, 1)
    cutoff = session_time(market, entry, "open") - timedelta(minutes=POLICY["minutes_before_open"])
    return entry, cutoff


def source_time(event):
    available, evidence = stamp(event["available_at"]), stamp(event["evidence_at"])
    if evidence < available:
        raise ValueError("EVIDENCE_CHRONOLOGY")
    return available, evidence


def select_edition(events, cutoff):
    known = {}
    activity_ids = defaultdict(list)
    for event in events:
        available, evidence = source_time(event)
        if available >= cutoff or evidence >= cutoff:
            continue
        receipt = event.get("receipt")
        if event["kind"] == "publish" and receipt:
            # Availability is an attested field of the activity, not its identity.
            key = ("publish", receipt["ref"], stamp(receipt["timestamp"]).isoformat(), event["commit"])
            if receipt.get("id") is not None:
                activity_ids[str(receipt["id"])].append((key, event))
        else:
            key = (event["kind"], event["commit"], available.isoformat())
        known.setdefault(key, []).append(event)
    for activity_id in sorted(activity_ids):
        records = activity_ids[activity_id]
        if len({key for key, _ in records}) > 1:
            return None, sorted((event for _, event in records), key=core.encode), "CONFLICTING_EDITION_EVIDENCE"
    ordered = []
    for key in sorted(known):
        versions = sorted(known[key], key=core.encode)
        if len({stamp(v["available_at"]) for v in versions}) > 1:
            return None, versions, "CONFLICTING_EDITION_EVIDENCE"
        merged = dict(versions[0])
        receipt = {}
        for version in versions:
            for field, value in version.get("receipt", {}).items():
                if value is not None and field not in ("evidence_at", "first_observed_at"):
                    if field in receipt and receipt[field] != value:
                        return None, versions, "CONFLICTING_EDITION_EVIDENCE"
                    receipt[field] = value
        merged["evidence_at"] = max(versions, key=lambda v: stamp(v["evidence_at"]))["evidence_at"]
        manifests = {v["manifest_hash"] for v in versions if v.get("manifest_hash")}
        if len(manifests) > 1:
            return None, versions, "CONFLICTING_EDITION_EVIDENCE"
        if manifests:
            merged["manifest_hash"] = manifests.pop()
        if receipt:
            merged["receipt"] = receipt
        ordered.append(merged)
    ordered.sort(key=lambda item: source_time(item)[0])
    if any(source_time(a)[0] == source_time(b)[0] for a, b in zip(ordered, ordered[1:])):
        return None, ordered, "AMBIGUOUS_EDITION_ORDER"
    current = None
    withdrawn = False
    for event in ordered:
        if event["kind"] == "publish":
            current = event
            withdrawn = False
        elif event["kind"] == "withdraw":
            if current is None or current["commit"] != event["commit"]:
                return None, ordered, "WITHDRAWAL_LINEAGE_UNVERIFIED"
            current = None
            withdrawn = True
        else:
            raise ValueError("INVALID_EDITION_EVENT")
    return current, ordered, ("EDITION_WITHDRAWN" if withdrawn else "NO_TIMELY_EDITION") if current is None else ""


def require_number(row, key):
    value = core.number(row.get(key))
    if value is None:
        raise ValueError("UNVERIFIED_" + key.upper())
    return value


def freeze_candidates(snapshot, settings, *, day, market):
    candidates = {}
    for raw in snapshot["rows"]:
        if core.flag(raw.get("selected")) is None:
            raise ValueError("UNVERIFIED_SELECTION")
        if not core.flag(raw["selected"]):
            continue
        if any(core.flag(raw.get(k)) is None for k in ("is_actionable", "in_buy_zone")):
            raise ValueError("UNVERIFIED_ACTIONABLE")
        if not (core.flag(raw["is_actionable"]) and core.flag(raw["in_buy_zone"])):
            continue
        track = raw["sub_market"]
        if not core.fresh(raw, day) or core.flag(raw.get("volume_observed")) is not True:
            raise ValueError("UNVERIFIED_SIGNAL_PRICE_OR_VOLUME")
        row = {k: raw[k] for k in ("ticker", "sub_market", "sector", "macro_theme")}
        if any(str(row[k] or "").strip().lower() in UNCLASSIFIED for k in ("sector", "macro_theme")):
            raise ValueError("UNVERIFIED_CLASSIFICATION")
        row.update(market=market, is_actionable=True)
        for key in ACTION_FIELDS:
            row[key] = core.flag(raw.get(key))
            if row[key] is None:
                raise ValueError("UNVERIFIED_ALLOCATION_ORDER")
        for key in (
            "last_close", "pivot_price", "buy_zone_low", "buy_zone_high", "stop_price",
            "raw_stop_dist_pct", "position_size_pct", "topdown_score", "rs_score",
        ):
            row[key] = require_number(raw, key)
        close, low, high, stop = (row[k] for k in ("last_close", "buy_zone_low", "buy_zone_high", "stop_price"))
        if not (0 < low <= close <= high and 0 < stop < close and row["pivot_price"] > 0
                and row["raw_stop_dist_pct"] < 0 and row["position_size_pct"] >= 0):
            raise ValueError("UNVERIFIED_ENTRY_BOUNDS")
        nominal = max(abs(row["raw_stop_dist_pct"]) + settings["slippage_pct"], .02)
        worst = max(nominal, 1 - stop / high + settings["slippage_pct"])
        regime = engine._risk_regime(snapshot["regimes"][track])
        trade_budget = settings[{
            "ATTACK": "risk_per_trade_pct", "CAUTION": "caution_risk_per_trade_pct",
            "RISK_OFF": "risk_off_risk_per_trade_pct",
        }[regime]]
        row.update(worst_stop_fraction=worst, trade_budget_pct=100 * trade_budget)
        row["candidate_cap_pct"] = min(row["position_size_pct"], settings["max_position_size_pct"],
                                       100 * trade_budget / worst)
        if row["ticker"] in candidates and candidates[row["ticker"]] != row:
            raise ValueError("CONFLICTING_CANDIDATE")
        candidates[row["ticker"]] = row
    return list(candidates.values())


def reduce_groups(weights, rows, field, limit):
    groups = defaultdict(list)
    for i, row in enumerate(rows):
        groups[row[field]].append(i)
    for indices in groups.values():
        total = sum(weights[i] for i in indices)
        if total > limit:
            for i in indices:
                weights[i] *= limit / total


def risk_caps(snapshot, settings, market):
    regimes = {track: snapshot["regimes"][track] for track in core.TRACKS[market]}
    if any(engine._risk_regime(r) == "UNKNOWN" for r in regimes.values()):
        raise ValueError("UNVERIFIED_REGIME")
    exposure, risk, _ = engine._exposure_rule(regimes, {"screen": settings})
    published = snapshot["published_limits"]
    if (not math.isclose(exposure, require_number(published, "exposure_cap"))
            or not math.isclose(risk, require_number(published, "risk_cap"))):
        raise ValueError("SOURCE_LIMITS_DISAGREE")
    return regimes, {
        "market_exposure_pct": exposure, "market_risk_pct": risk,
        "overall_exposure_pct": exposure, "overall_risk_pct": risk,
        "sector_pct": settings["max_sector_alloc_pct"], "theme_pct": settings["max_global_theme_alloc_pct"],
        "buyable_pct": min(exposure, 100 / (1 + POLICY["fee_per_leg"])),
    }


def plans_for(rows, regimes, settings, caps):
    if not rows:
        return [], {strategy: [] for strategy in STRATEGIES}
    order = pd.DataFrame(rows)
    order["position_size_pct"] = order["candidate_cap_pct"]
    # Adapt conservative risk distances to the official allocator's input units.
    order["raw_stop_dist_pct"] = -(order["worst_stop_fraction"] - settings["slippage_pct"])
    _, ranked, _ = engine.build_action_table({"cohort": order}, regimes, {"screen": settings})
    original = {row["ticker"]: row for row in rows}
    ordered = [dict(original[ticker], rank=rank) for rank, ticker in enumerate(ranked.ticker, 1)]
    seq = ranked.portfolio_alloc_pct.tolist()
    target_count = min(POLICY["target_names"], len(ordered))
    targets = [caps["market_exposure_pct"] / target_count if i < target_count else 0
               for i in range(len(ordered))]
    equal = [min(weight, row["candidate_cap_pct"]) for weight, row in zip(targets, ordered)]
    reduce_groups(equal, ordered, "sector", caps["sector_pct"])
    reduce_groups(equal, ordered, "macro_theme", caps["theme_pct"])
    risk = sum(weight * row["worst_stop_fraction"] for weight, row in zip(equal, ordered))
    risk_scale = min(1, caps["overall_risk_pct"] / risk) if risk else 1
    equal = [weight * risk_scale for weight in equal]

    def orders(weights, target):
        remaining = caps["buyable_pct"]
        planned = []
        for row, weight, requested in zip(ordered, weights, target):
            pct = engine._weight_floor(min(remaining, weight))
            if pct >= POLICY["minimum_weight_pct"]:
                planned.append(dict(ticker=row["ticker"], target_pct=requested, planned_pct=pct,
                                    quantity=pct / row["buy_zone_high"]))
                remaining -= pct
        return planned

    total = sum(equal)
    scale = min(1, caps["buyable_pct"] / total) if total else 1
    return ordered, {"sequential": orders(seq, [r["position_size_pct"] for r in ordered]),
                     "equal10": orders([weight * scale for weight in equal], targets)}


def freeze(evidence, events, read_snapshot, now):
    market, day = evidence["market"], evidence["session"]
    entry, cutoff = session_details(market, day)
    through, now = stamp(evidence["observed_through"]), stamp(now)
    if now < cutoff or through > now:
        raise ValueError("DECISION_WINDOW_NOT_CLOSED")
    selected, lineage, reason = select_edition(events, cutoff)
    result = dict(market=market, session=day, entry_session=entry, cutoff=cutoff.isoformat(),
                  observed_through=through.isoformat(), source_evidence_hash=identity(dict(evidence, events=lineage)),
                  lineage=lineage, edition=selected, screen={}, eligible=[], plans={}, caps={})
    if evidence.get("complete") is not True or through < cutoff:
        reason = "DECISION_EVIDENCE_INCOMPLETE"
    elif selected and evidence.get("screen_source_commit") != selected["commit"]:
        reason = "SOURCE_SCREEN_UNVERIFIED"
    if reason:
        return dict(result, status="withheld", reason=reason)
    try:
        snapshot = read_snapshot(selected, market)
    except (ValueError, KeyError):
        snapshot = None
    if not snapshot or snapshot["day"] != day or not all(snapshot["ok"].values()):
        return dict(result, status="withheld", reason="CORE_SESSION_UNVERIFIED")
    try:
        settings = {k: require_number(evidence.get("screen", {}), k) for k in SCREEN_KEYS}
        for key, value in settings.items():
            limit = 1 if "per_trade" in key or key == "slippage_pct" else 100
            if not 0 <= value <= limit:
                raise ValueError("INVALID_SCREEN_LIMIT")
        regimes, caps = risk_caps(snapshot, settings, market)
        rows = freeze_candidates(snapshot, settings, day=day, market=market)
        eligible, plans = plans_for(rows, regimes, settings, caps)
    except (ValueError, KeyError) as failure:
        return dict(result, status="withheld", reason=str(failure))
    return dict(result, status="ready" if eligible else "no_candidate", reason="",
                regimes=regimes, caps=caps, eligible=eligible, plans=plans, screen=settings,
                ineligible_selected=sum(core.flag(r["selected"]) is True for r in snapshot["rows"]) - len(eligible),
                source_metadata=snapshot.get("edition_metadata", {}))


def tracked_prices(load_prices, market, ticker):
    frame = load_prices(market, ticker)
    if frame is None or frame.empty:
        return pd.DataFrame()
    try:
        frame = price_frame(frame)
        return engine._completed_cached_bars(Path(), frame, market)
    except (TypeError, ValueError):
        return pd.DataFrame()


def split_attestation(row, market):
    field, expected_source = SPLIT_EVIDENCE[market]
    source, evidence = row.get("_split_source"), row.get("_split_evidence")
    raw = row.get(field)
    if (not isinstance(source, str) or source != expected_source
            or not isinstance(evidence, str) or not re.fullmatch(r"[0-9a-f]{64}", evidence)
            or isinstance(raw, bool) or not isinstance(raw, Real)):
        return None
    try:
        ratio = core.number(raw)
    except OverflowError:
        return None
    if ratio is None or ratio < 0 or (ratio == 0 and raw != 0):
        return None
    return source, evidence, ratio


def continuous_price_basis(row, market):
    observed = row.get("_base_price_basis")
    split = split_attestation(row, market)
    return isinstance(observed, str) and observed == PRICE_BASIS[market] and split is not None and split[2] == 0


def open_valid(row, market):
    value = core.number(row.get("Open"))
    return (value is not None and value > 0 and truth(row.get("_raw_open_valid"))
            and truth(row.get("_session_confirmed")) and continuous_price_basis(row, market))


def track_bars(frame, plan, last_day):
    """Closed sessions only, clipped by the caller's evaluation timestamp."""
    if frame.empty:
        return frame
    bars = frame.loc[plan["session"]:last_day]
    calendar = core.calendar(plan["market"])
    sessions = calendar.sessions_in_range(plan["session"], last_day)
    return bars.loc[bars.index.isin(sessions)]


def price_prefix_hash(frame, market):
    """Seal the official price serialization and the private evidence."""
    halts, splits = [], []
    for day, row in frame.iterrows():
        split = split_attestation(row, market)
        if split is None:
            return None
        splits.append(split)
        if truth(row.get("IsHalt")):
            halts.append([str(day.date()), truth(row.get("_halt_verified")), str(row.get("_halt_evidence") or "")])
    return identity(dict(prices=frame_hash(frame), halt_attestations=halts, split_attestations=splits))


def simulate_order(plan, candidate, frame, end, last_day):
    market = plan["market"]
    anchor = pd.Timestamp(plan["session"])
    start = pd.Timestamp(plan["entry_session"])
    bars = track_bars(frame, plan, last_day)
    if anchor not in bars.index:
        return {"status": "withheld", "reason": "SIGNAL_ANCHOR_MISSING"}
    base = bars.loc[anchor]
    if (not continuous_price_basis(base, market) or not row_valid(base)
            or not math.isclose(float(base.Close), candidate["last_close"], rel_tol=1e-6)):
        return {"status": "withheld", "reason": "SIGNAL_ANCHOR_INVALID"}

    def known(status, through, **facts):
        prefix = bars.loc[:through]
        return dict(status=status, price_hash=price_prefix_hash(prefix, market),
                    price_through=through.date().isoformat(), **facts)

    entry_price = None
    exit_due = False
    stop = candidate["stop_price"]
    for day in core.calendar(market).sessions_in_range(start, last_day):
        if day not in bars.index:
            return {"status": "withheld", "reason": "PRICE_SESSION_MISSING"}
        row = bars.loc[day]
        halt = truth(row.get("IsHalt"))
        confirmed_halt = (halt and truth(row.get("_session_confirmed"))
                          and truth(row.get("_halt_verified"))
                          and isinstance(row.get("_halt_evidence"), str)
                          and bool(row["_halt_evidence"].strip()))
        if halt and not confirmed_halt:
            return {"status": "withheld", "reason": "HALT_EVIDENCE_UNVERIFIED"}
        if confirmed_halt:
            if not continuous_price_basis(row, market):
                return {"status": "withheld", "reason": "HALT_PRICE_BASIS_UNVERIFIED"}
            if day == start:
                return known("unfilled", day, reason="ENTRY_HALT")
            exit_due |= day >= end
            continue
        if not open_valid(row, market):
            return {"status": "withheld", "reason": "OPEN_OR_BASIS_UNVERIFIED"}
        opening = float(row.Open)
        if day == start:
            if opening <= stop or not candidate["buy_zone_low"] <= opening <= candidate["buy_zone_high"]:
                return known("unfilled", day, reason="ENTRY_OUTSIDE_BOUNDS")
            entry_price = opening
        elif exit_due or opening <= stop:
            return known("filled", day, entry_price=entry_price, exit_price=opening,
                         exit_reason="DEFERRED_EXIT" if exit_due else "STOP_GAP")
        if not row_valid(row):
            return {"status": "withheld", "reason": "RAW_OHLC_UNVERIFIED"}
        if float(row.Low) <= stop:
            return known("filled", day, entry_price=entry_price, exit_price=stop, exit_reason="STOP_TOUCH")
        if day == end:
            return known("filled", day, entry_price=entry_price, exit_price=float(row.Close),
                         exit_reason="MATURITY_CLOSE")
    return {"status": "withheld", "reason": "HALT_EXIT_PENDING"}


def metrics(weights, plan):
    exposure = sum(x[1] for x in weights)
    sectors, themes = defaultdict(float), defaultdict(float)
    risk = 0.0
    for row, weight, fraction in weights:
        sectors[row["sector"]] += weight
        themes[row["macro_theme"]] += weight
        risk += weight * fraction
    risk_cap = plan["caps"].get("market_risk_pct", 0)
    return {
        "exposure_pct": exposure, "risk_pct": risk,
        "risk_use_pct": 100 * risk / risk_cap if risk_cap else None,
        "cash_pct": max(0, 100 - exposure * (1 + POLICY["fee_per_leg"])),
        "positions": len(weights),
        "top3_pct_invested": 100 * sum(sorted((x[1] for x in weights), reverse=True)[:3]) / exposure if exposure else None,
        "sector_max_pct": max(sectors.values(), default=0),
        "theme_max_pct": max(themes.values(), default=0),
    }


def closed_through(market, cutoff):
    local = cutoff.tz_convert("Asia/Seoul" if market == "KR" else "America/New_York")
    cal = core.calendar(market)
    day = cal.date_to_session(local.date().isoformat(), direction="previous")
    # For expired KR coverage, permit already reviewed dates but never assume
    # the actual close of an unreviewed future session.
    if market == "KR" and day.year > 2026:
        return cal.date_to_session("2026-12-31", direction="previous")
    return day if session_time(market, day, "close") <= cutoff else cal.previous_session(day)


def pending_rows(plan):
    candidates = {row["ticker"]: row for row in plan["eligible"]}
    return [
        dict(strategy=strategy, horizon=days,
             planned=metrics([(candidates[o["ticker"]], o["planned_pct"],
                               candidates[o["ticker"]]["worst_stop_fraction"])
                              for o in plan["plans"].get(strategy, [])], plan),
             filled=None, status="withheld" if plan["status"] == "withheld" else "pending",
             return_pct=None, costs_pct=None, nonfills=0,
             reasons=[plan["reason"]] if plan["reason"] else [])
        for days in HORIZONS for strategy in STRATEGIES
    ]


def evaluate(plan, load_prices, evaluated_at, price_seals=None):
    cutoff = stamp(evaluated_at)
    if cutoff < stamp(plan["cutoff"]):
        raise ValueError("EVALUATION_BEFORE_DECISION")
    market = plan["market"]
    cal = core.calendar(market)
    paths, rows = {}, pending_rows(plan)
    eligible = {row["ticker"]: row for row in plan["eligible"]}
    through = closed_through(market, cutoff)
    decisions = {}
    changed = set()
    for ticker, seals in (price_seals or {}).items():
        paths[ticker] = tracked_prices(load_prices, market, ticker)
        for day, expected in seals.items():
            prefix = track_bars(paths[ticker], plan, day)
            if prefix.empty or price_prefix_hash(prefix, market) != expected:
                changed.add(ticker)
    for row in rows:
        strategy, days = row["strategy"], row["horizon"]
        end = cal.session_offset(pd.Timestamp(plan["entry_session"]), days - 1)
        if changed.intersection(o["ticker"] for o in plan["plans"].get(strategy, [])):
            row.update(status="withheld", reasons=["VALIDATED_PRICE_PATH_CHANGED"])
        if row["status"] == "withheld":
            continue
        if market == "KR" and end.year > 2026:
            row.update(status="withheld", reasons=["CALENDAR_REVIEW_EXPIRED"])
            continue
        if through < end:
            continue
        orders = plan["plans"].get(strategy, [])
        cash, proceeds, costs = 100.0, 0.0, 0.0
        fills, trades, reasons = [], {}, Counter()
        for order in orders:
            ticker = order["ticker"]
            candidate = eligible[ticker]
            if (ticker, days) not in decisions:
                if ticker not in paths:
                    paths[ticker] = tracked_prices(load_prices, market, ticker)
                last_day = min(through, paths[ticker].index[-1]) if not paths[ticker].empty else end
                # Evaluate through maturity even when its expected bar is missing.
                decisions[ticker, days] = simulate_order(plan, candidate, paths[ticker], end, max(end, last_day))
            trade = decisions[ticker, days]
            trades[ticker] = trade
            if trade["status"] == "withheld":
                reasons[trade["reason"]] += 1
                continue
            if trade["status"] == "unfilled":
                row["nonfills"] += 1
                continue
            buy = order["quantity"] * trade["entry_price"]
            sell = order["quantity"] * trade["exit_price"]
            fee = POLICY["fee_per_leg"]
            cash -= buy * (1 + fee)
            proceeds += sell * (1 - fee)
            costs += (buy + sell) * fee
            risk = max(abs(candidate["raw_stop_dist_pct"]) + plan["screen"]["slippage_pct"], .02,
                       1 - candidate["stop_price"] / trade["entry_price"] + plan["screen"]["slippage_pct"])
            fills.append((candidate, buy, risk))
        row.update(trades=trades)
        if reasons:
            row.update(status="withheld", reasons=sorted(reasons))
            continue
        status = ("no_candidate" if plan["status"] == "no_candidate" else
                  "unfilled" if orders and not fills else "complete")
        row.update(status=status, filled=metrics(fills, plan), return_pct=cash + proceeds - 100, costs_pct=costs)
        if status == "complete" and not orders:
            row["reasons"] = ["NO_ALLOCATION"]
    return rows
