from concurrent.futures import ThreadPoolExecutor
import copy
import csv
from datetime import datetime
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pandas as pd
import pytest

from test_market_intelligence import publication
from watchlist import market_intelligence as core
from watchlist import portfolio_cohort_store as store
from watchlist import portfolio_cohorts as cohort
from watchlist.trend_watchlist import DEFAULT_CONFIG, _exposure_rule

DAY = "2026-10-30"
LATE = "2026-12-08T23:00:00Z"
READY = "2026-11-02T14:30:00Z"
SETTINGS = {k: DEFAULT_CONFIG["screen"][k] for k in cohort.SCREEN_KEYS}


def candidate(i):
    return dict(market="US", sub_market="SP500", ticker=f"SYN{i:02}", as_of=DAY,
                sector=f"Sector {i % 4}", macro_theme=f"Theme {i % 3}",
                selected=True, is_actionable=True, in_buy_zone=True, volume_observed=True,
                is_leading_sector=False, is_breakout=True, is_true_vcp=False,
                rs_score=100-i, topdown_score=100-i, is_stale_price=False, stale_bars=0,
                last_close=100, pivot_price=100, buy_zone_low=97.5, buy_zone_high=105,
                stop_price=95, position_size_pct=18, raw_stop_dist_pct=-.05)


def snapshot(rows=None, regime="ATTACK"):
    regimes = {t: {"as_of": DAY, "regime": regime, "regime_quality": "ok"} for t in core.TRACKS["US"]}
    exposure, risk, _ = _exposure_rule(regimes, {"screen": SETTINGS})
    return dict(day=DAY, rows=[candidate(i) for i in range(12)] if rows is None else rows,
                regimes=regimes, ok=dict.fromkeys(regimes, True),
                published_limits=dict(exposure_cap=exposure, risk_cap=risk))


def event(commit="a" * 40, at="2026-10-30T22:00:00Z", evidence_at=None, kind="publish"):
    return dict(kind=kind, commit=commit, available_at=at, evidence_at=evidence_at or at)


def evidence(commit="a" * 40):
    return dict(market="US", session=DAY, observed_through=READY, complete=True, screen=SETTINGS,
                screen_source_commit=commit, events=[])


def freeze(rows=None):
    return cohort.freeze(evidence(), [event()], lambda *_: snapshot(rows), READY)


def bars(plan):
    market = plan["market"]
    days = core.calendar(market).sessions_in_range(DAY, "2026-12-08")
    h = pd.DataFrame(dict(Open=100.0, High=112.0, Low=99.0, Close=110.0,
                          _raw_open_valid=True, _raw_ohlc_valid=True, _session_confirmed=True, _session_finality_version=3,
                          _base_price_basis=cohort.PRICE_BASIS[market], IsHalt=False,
                          _split_evidence=cohort.identity({"fixture": "reviewed split coverage"})), index=days)
    if market == "US":
        h["Stock Splits"] = 0.0
        h["_split_source"] = "yfinance:actions=True"
    else:
        h["_split_ratio"] = 0.0
        h["_split_source"] = "krx:corporate_actions"
    h.loc[DAY, "Close"] = 100
    return h


def test_edition_cutoff_tie_withdrawal_and_kr_calendar():
    _, cutoff = cohort.session_details("US", DAY)
    assert cutoff.isoformat() == "2026-11-02T14:29:00+00:00"
    assert cohort.session_details("KR", "2026-11-18")[1].isoformat() == "2026-11-19T00:59:00+00:00"
    assert cohort.session_details("US", "2026-11-25")[0] == "2026-11-27"
    tied = event("b" * 40)
    later = event("b" * 40, "2026-11-01T06:00:00Z")
    assert cohort.select_edition([event(), tied], cutoff)[2] == "AMBIGUOUS_EDITION_ORDER"
    assert cohort.select_edition([event(), later], cutoff)[0] == later
    after = event("c" * 40, cutoff.isoformat())
    late_evidence = dict(later, evidence_at="2026-11-02T14:30:00Z")
    assert cohort.select_edition([event(), after, late_evidence], cutoff)[0] == event()
    withdrawal = dict(later, kind="withdraw", commit="a" * 40)
    assert cohort.select_edition([event(), withdrawal], cutoff)[2] == "EDITION_WITHDRAWN"
    missing = cohort.freeze(dict(evidence(), complete=False), [], lambda *_: pytest.fail("read"), READY)
    assert missing["reason"] == "DECISION_EVIDENCE_INCOMPLETE"


def test_common_order_and_worst_prices_respect_all_budgets():
    inputs = [candidate(i) for i in reversed(range(15))]
    inputs[0]["in_buy_zone"] = False
    inputs[1]["selected"] = False
    plan = freeze(inputs)
    ranked = plan["eligible"]
    assert [x["ticker"] for x in ranked] == [f"SYN{i:02}" for i in range(13)]
    assert plan["ineligible_selected"] == 1
    assert len(plan["plans"]["equal10"]) == 10
    assert len(plan["plans"]["sequential"]) < 10
    assert {r["target_pct"] for r in plan["plans"]["equal10"]} == {10}
    for orders in plan["plans"].values():
        by_ticker = {r["ticker"]: r for r in ranked}
        for p in orders:
            row = by_ticker[p["ticker"]]
            assert p["planned_pct"] <= row["position_size_pct"]
            assert p["planned_pct"] * row["worst_stop_fraction"] <= row["trade_budget_pct"]
            assert p["quantity"] * row["buy_zone_high"] == pytest.approx(p["planned_pct"])
        metrics = cohort.metrics([(by_ticker[p["ticker"]], p["planned_pct"],
                                   by_ticker[p["ticker"]]["worst_stop_fraction"]) for p in orders], plan)
        assert metrics["risk_pct"] <= 5
        assert metrics["exposure_pct"] <= 100 / 1.0015
        assert metrics["sector_max_pct"] <= 35
        assert metrics["theme_max_pct"] <= 45
    assert freeze([candidate(1), dict(candidate(1), stop_price=94)])["status"] == "withheld"
    assert freeze([dict(candidate(1), sector=None)])["status"] == "withheld"


def test_horizons_fees_and_independent_cash():
    plan = freeze([candidate(0)])
    frame = bars(plan)
    initial = copy.deepcopy(plan)
    calls = []
    result = cohort.evaluate(plan, lambda m, t: calls.append((m, t)) or frame, LATE)
    assert calls == [("US", "SYN00")]
    assert plan == initial
    for row in result:
        qty = plan["plans"][row["strategy"]][0]["quantity"]
        assert row["return_pct"] == pytest.approx(qty * (110 * .9985 - 100 * 1.0015))
        assert row["costs_pct"] == pytest.approx(qty * 210 * .0015)
        assert row["filled"]["exposure_pct"] == pytest.approx(qty * 100)
        assert row["trades"]["SYN00"]["price_through"] == core.offset("US", plan["entry_session"], row["horizon"] - 1)
    assert cohort.evaluate(plan, lambda *_: frame, LATE) == result
    assert len([r for r in result if r["status"] == "complete"]) == 6
    next_plan = dict(plan, session=plan["entry_session"], entry_session=core.offset("US", plan["entry_session"], 1))
    assert all(r["planned"] == result[i]["planned"] for i, r in enumerate(cohort.pending_rows(next_plan)))
    just_before_five = core.offset("US", plan["entry_session"], 4) + "T20:59:59Z"
    assert all(r["status"] == "pending" for r in cohort.evaluate(plan, lambda *_: pytest.fail("future price read"), just_before_five))


@pytest.mark.parametrize("case, status, facts", [
    ("same_day", "complete", ("exit_price", 95)), ("gap", "complete", ("exit_price", 90)),
    ("high_gap", "unfilled", ("reason", "ENTRY_OUTSIDE_BOUNDS")),
    ("low_gap", "unfilled", ("reason", "ENTRY_OUTSIDE_BOUNDS")),
    ("halt", "unfilled", ("reason", "ENTRY_HALT")), ("missing", "withheld", ("reason", "PRICE_SESSION_MISSING")),
    ("invalid_ohlc", "withheld", ("reason", "RAW_OHLC_UNVERIFIED")),
    ("stale_basis", "withheld", ("reason", "OPEN_OR_BASIS_UNVERIFIED")),
    ("deferred_exit", "complete", ("exit_reason", "DEFERRED_EXIT")),
])
def test_execution_priority(case, status, facts):
    plan = freeze([candidate(0)])
    frame = bars(plan)
    start = plan["entry_session"]
    if case == "same_day":
        frame.loc[start, "Low"] = 94
    if case == "gap":
        frame.loc[core.offset("US", start, 1), ["Open", "Low", "_raw_ohlc_valid"]] = [90, 88, False]
    if case in ("high_gap", "low_gap"):
        frame.loc[start, "Open"] = 106 if case == "high_gap" else 93
    if case == "halt":
        frame.loc[start, ["IsHalt", "Open"]] = [True, float("nan")]
    if case == "missing":
        frame = frame.drop(pd.Timestamp(start))
    if case == "invalid_ohlc":
        frame.loc[start, "_raw_ohlc_valid"] = False
    if case == "stale_basis":
        frame.loc[start, "_base_price_basis"] = "unverified"
    if case == "deferred_exit":
        frame.loc[core.offset("US", start, 4), ["IsHalt", "Open"]] = [True, float("nan")]
    if case in ("halt", "deferred_exit"):
        frame["_halt_verified"] = frame["IsHalt"]
        frame["_halt_evidence"] = "synthetic independently verified halt"
    result = cohort.evaluate(plan, lambda *_: frame, LATE)[0]
    assert result["status"] == status
    assert result["trades"]["SYN00"][facts[0]] == facts[1]


def test_no_candidate_and_withheld_have_distinct_returns():
    nobody = cohort.evaluate(freeze([]), lambda *_: pytest.fail("price read"), LATE)
    assert all(r["status"] == "no_candidate" and r["return_pct"] == 0 for r in nobody)
    withheld = cohort.evaluate(freeze([dict(candidate(0), volume_observed=None)]), lambda *_: pytest.fail("price read"), LATE)
    assert all(r["status"] == "withheld" and r["return_pct"] is None for r in withheld)


def git(repo, *args):
    return subprocess.check_output(["git", "-C", repo, *args], text=True).strip()


def pin_edition(repo, publish):
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "core.autocrlf", "false")
    commit = ("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm")
    git(repo, *commit, "parent", "--allow-empty")
    parent = git(repo, "rev-parse", "HEAD")
    available_at = publish(parent)
    git(repo, "add", ".")
    git(repo, *commit, "edition")
    head = git(repo, "rev-parse", "HEAD")
    return dict(evidence(head), events=[dict(kind="publish", available_at=available_at,
                receipt=dict(after=head, before=parent, ref="refs/heads/main", activity_type="push",
                             timestamp=available_at))])


def pinned_repo(repo, *, candidates=None):
    return pin_edition(repo, lambda _: write_edition(repo, candidates))


def write_edition(repo, candidates):
    meta, files = publication(DAY)
    market = snapshot()
    if candidates is None:
        candidates = [candidate(0), dict(candidate(1), sub_market="NASDAQ100")]
    files["candidates.csv"] = candidates
    files["summary.json"].update(d_str=DAY, regimes=market["regimes"],
                                 market_limits={"US": market["published_limits"]})
    root = repo / core.CORE_PATH
    root.mkdir(parents=True)
    manifest = dict(d_str=DAY, run_id="synthetic", as_of=meta["as_of"], generated_at=meta["generated_at"],
                    config_hash="synthetic", engine_commit="f"*40, tactical_calculation_version="tactical-session-v2",
                    compass_calculation_version="regime-budget-v1.1", files={})
    for filename, content in files.items():
        path = root / filename
        if filename.endswith(".csv"):
            with path.open("w", newline="") as output:
                writer = csv.DictWriter(output, fieldnames=list(content[0]))
                writer.writeheader()
                writer.writerows(content)
        else:
            path.write_bytes(core.encode(content))
        raw = path.read_bytes()
        manifest["files"][filename] = dict(sha256=core.digest(raw), bytes=len(raw), rows=len(content))
    (root / "manifest.json").write_bytes(core.encode(manifest))
    return meta["available_at"]


def publish_tracks(repo, parent, rows, monkeypatch):
    from test_chart_publish import publication_row
    from watchlist import trend_watchlist as publisher

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat(DAY + "T22:00:00+00:00").astimezone(tz)

    monkeypatch.setenv("GITHUB_SHA", parent)
    monkeypatch.setattr(publisher, "datetime", Clock)
    for market in ("US", "KR"):
        monkeypatch.setattr(publisher, market + "_HISTORY_CACHE_DIR", repo.parent / market)
    selected, candidates, regimes = {}, {}, {}
    for row in rows:
        track = row["sub_market"]
        item = publication_row(row["ticker"], True) | row
        picked = item.pop("selected")
        candidates[track] = pd.DataFrame([item])
        selected[track] = candidates[track].copy() if picked else candidates[track].iloc[:0]
        regimes[track] = dict(signal_light="ATTACK", regime="ATTACK", regime_quality="ok",
                              benchmark=track, as_of=DAY)
    out = publisher._publish_artifacts(
        DAY, selected, candidates, regimes, {}, pd.DataFrame(), pd.DataFrame(),
        copy.deepcopy(DEFAULT_CONFIG), base_dir=(repo / core.CORE_PATH).parent)
    assert out and not publisher.validate_published_dir(out)
    with (out / "candidates.csv").open(encoding="utf-8-sig") as source:
        actual = sorted((r["sub_market"], r["ticker"], r["selected"]) for r in csv.DictReader(source))
    assert actual == sorted((r["sub_market"], r["ticker"], str(r["selected"])) for r in rows)
    with (out.parent / "history/candidates_daily.csv").open(encoding="utf-8-sig") as source:
        history = list(csv.DictReader(source))
    assert len(history) == 1
    picked_tracks = {r["sub_market"] for r in rows if r["selected"]}
    assert history[0]["selected"] == str(bool(picked_tracks))
    if picked_tracks:
        assert history[0]["sub_market"] in picked_tracks
    return DAY + "T22:05:00Z"


@pytest.mark.parametrize("real_publish", [False, True], ids=["fixture", "publisher"])
@pytest.mark.parametrize("reverse", [False, True], ids=["sp-first", "nasdaq-first"])
@pytest.mark.parametrize("sp_selected,nasdaq_selected,expected", [
    (True, False, "SP500"),
    (False, True, "NASDAQ100"),
    (True, True, "withheld"),
    (False, False, "no_candidate"),
])
def test_published_selection_is_track_specific(tmp_path, monkeypatch, real_publish, reverse, sp_selected, nasdaq_selected, expected):
    """Exercise the consumer with per-track flags from a pinned synthetic edition."""
    rows = [dict(candidate(1), selected=sp_selected),
            dict(candidate(1), sub_market="NASDAQ100", selected=nasdaq_selected)]
    # Keep both-selected rows identical except for track, but make a price leak
    # from an unselected track observable in either input order.
    for row in rows:
        if not row["selected"]:
            row["buy_zone_high"] = 102
    if reverse:
        rows.reverse()
    repo, root = tmp_path / "repo", tmp_path / "study"
    if real_publish:
        receipt = pin_edition(repo, lambda parent: publish_tracks(repo, parent, rows, monkeypatch))
    else:
        receipt = pinned_repo(repo, candidates=rows)
    status = store.capture(root, repo, receipt, READY)
    plan = json.loads((root / "inputs/US" / (DAY + ".json")).read_bytes())["plan"]

    if expected in ("SP500", "NASDAQ100"):
        assert status == "ready"
        assert [(r["sub_market"], r["ticker"]) for r in plan["eligible"]] == [(expected, "SYN01")]
        assert plan["eligible"][0]["buy_zone_high"] == 105
        assert set(plan["plans"]) == {"sequential", "equal10"}
        for orders in plan["plans"].values():
            assert [order["ticker"] for order in orders] == ["SYN01"]
            assert orders[0]["quantity"] == pytest.approx(orders[0]["planned_pct"] / 105)
        prices = bars(plan)
        results = store.evaluate(root, "US", DAY, lambda *_: prices, LATE)
        assert len(results) == 6 and all(row["status"] == "complete" for row in results)
    else:
        assert status == expected
        assert plan["reason"] == ("CONFLICTING_CANDIDATE" if expected == "withheld" else "")
        assert not plan["eligible"] and not any(plan["plans"].values())
        results = store.evaluate(root, "US", DAY, lambda *_: pytest.fail("unexpected price read"), LATE)
        assert len(results) == 6
        assert all(row["status"] == expected for row in results)
        assert all(row["return_pct"] == (None if expected == "withheld" else 0) for row in results)


@pytest.mark.parametrize("setting", [None, "false"])
def test_both_cli_commands_are_off_before_any_research_io(tmp_path, monkeypatch, setting):
    if setting is None:
        monkeypatch.delenv("PORTFOLIO_COHORTS_ENABLED", raising=False)
    else:
        monkeypatch.setenv("PORTFOLIO_COHORTS_ENABLED", setting)
    with monkeypatch.context() as patch:
        for name in ("capture", "evaluate", "cached_prices"):
            patch.setattr(store, name, lambda *_: pytest.fail("research I/O while OFF"))
        patch.setattr(Path, "read_bytes", lambda *_: pytest.fail("input read while OFF"))
        store.main(["capture", "--repo", "unavailable", "--evidence", "unavailable",
                    "--output-root", str(tmp_path)])
        store.main(["evaluate", "--market", "US", "--session", DAY, "--data", "unavailable",
                    "--output-root", str(tmp_path)])
    assert not list(tmp_path.iterdir())


def test_enabled_cli_captures_and_reads_private_cache(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    receipt = tmp_path / "receipt.json"
    receipt.write_bytes(core.encode(pinned_repo(repo)))
    data = tmp_path / "private-prices"
    cache = data / "us_history_cache"
    cache.mkdir(parents=True)
    prices = bars(freeze())
    for ticker in ("SYN00", "SYN01"):
        prices.to_pickle(cache / f"{ticker}.pkl")
    output = tmp_path / "private-output"
    monkeypatch.setenv("PORTFOLIO_COHORTS_ENABLED", "true")
    monkeypatch.setattr(store, "datetime", SimpleNamespace(now=lambda _: pd.Timestamp(LATE)))
    store.main(["capture", "--repo", str(repo), "--evidence", str(receipt), "--output-root", str(output)])
    store.main(["evaluate", "--market", "US", "--session", DAY, "--data", str(data),
                "--output-root", str(output)])
    root = output / store.ROOT
    summary = store.checked_summary((root / "summary.json").read_bytes(), cohort.identity(cohort.contract()))
    rows = summary["cohorts"][f"US/{DAY}"]["rows"]
    assert len(rows) == 6 and all(row["status"] == "complete" for row in rows)
    assert all("trades" not in row for row in rows)


def test_off_and_on_preserve_official_artifacts_pinned_capture_and_atomicity(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    receipt = pinned_repo(repo)
    official = repo / "watchlist/published"
    for name in ("history/signals.csv", "history/signal_outcomes.csv",
                 "analysis/latest.md", "exit_experiments/exit-research-v2/registry.json"):
        file = official / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(b"synthetic official regression fixture")
    original = {str(p): p.read_bytes() for p in official.rglob("*") if p.is_file()}
    root = official / store.ROOT
    monkeypatch.delenv("PORTFOLIO_COHORTS_ENABLED", raising=False)
    store.main(["capture", "--repo", str(repo), "--evidence", "/nonexistent-evidence", "--output-root", str(official)])
    assert not root.exists()
    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(lambda _: store.capture(root, repo, receipt, READY), range(2))) == ["ready", "ready"]
    plan_path = root / "inputs/US" / (DAY + ".json")
    frozen = plan_path.read_bytes()
    assert b'"published_at"' in frozen and b'"generated_at"' in frozen
    late = dict(receipt, observed_through=LATE, events=[dict(
        kind="withdraw", source_commit=receipt["screen_source_commit"],
        available_at="2026-11-02T14:30:00Z", evidence_at="2026-11-02T14:30:00Z",
    )])
    assert store.capture(root, repo, late, LATE) == "ready"
    assert store.capture(root, repo, late, LATE) == "ready"
    assert len(list((root / "late-evidence").rglob("*.json"))) == 1
    assert plan_path.read_bytes() == frozen
    plan = freeze([candidate(0), candidate(1)])
    frame = bars(plan)
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: store.evaluate(root, "US", DAY, lambda *_: frame, LATE), range(2)))
    assert results[0] == results[1]
    assert len(list((root / "evaluations").glob("*.json"))) == 2
    assert all(Path(path).read_bytes() == raw for path, raw in original.items())
    last_good = (root / "summary.json").read_bytes()
    with pytest.raises(ValueError, match="OLDER_EVALUATION"):
        store.evaluate(root, "US", DAY, lambda *_: frame, READY)
    assert (root / "summary.json").read_bytes() == last_good
    changed = frame.copy()
    changed.loc[core.offset("US", plan["entry_session"], 4), "Close"] = 111
    atomic_write = core._atomic_write

    def fail_promote(path, raw):
        if path.name == "summary.json":
            raise OSError("synthetic disk failure")
        atomic_write(path, raw)

    with monkeypatch.context() as patch:
        patch.setattr(core, "_atomic_write", fail_promote)
        with pytest.raises(OSError, match="disk failure"):
            store.evaluate(root, "US", DAY, lambda *_: changed, "2026-12-09T23:00:00Z")
    assert (root / "summary.json").read_bytes() == last_good
    invalidated = store.evaluate(root, "US", DAY, lambda *_: changed, "2026-12-09T23:00:00Z")
    assert invalidated[0]["reasons"] == ["VALIDATED_PRICE_PATH_CHANGED"]
    assert invalidated[0]["return_pct"] is None
    assert (root / "previous-summary.json").read_bytes() == last_good
    assert all(Path(path).read_bytes() == raw for path, raw in original.items())


def test_real_official_publisher_outputs_are_byte_identical_off_and_on(tmp_path, monkeypatch):
    from test_base_count_publish import install_engine_fixture

    cfg, publish, _ = install_engine_fixture(tmp_path, monkeypatch)
    cfg.pop("base_count")
    monkeypatch.delenv("PORTFOLIO_COHORTS_ENABLED", raising=False)
    off = publish(tmp_path / "off").parent
    monkeypatch.setenv("PORTFOLIO_COHORTS_ENABLED", "true")
    on = publish(tmp_path / "on").parent
    reference = {p.relative_to(off): p.read_bytes() for p in off.rglob("*") if p.is_file()}
    candidate = {p.relative_to(on): p.read_bytes() for p in on.rglob("*") if p.is_file()}
    assert reference == candidate
    assert Path("latest/watchlist.csv") in reference
    assert Path("history/signals.csv") in reference
    assert Path("history/signal_outcomes.csv") in reference
    assert Path("analysis/latest.md") in reference
    assert not (on / store.ROOT).exists()


def test_same_core_date_kr_and_us_are_separate_virtual_pools():
    us = freeze([candidate(0)])
    kr_base = dict(candidate(0), market="KR", sub_market="KOSPI", ticker="000001")
    kr_regimes = {name: dict(regime="CAUTION", regime_quality="ok") for name in core.TRACKS["KR"]}
    kr_snapshot = dict(day=DAY, rows=[kr_base], ok=dict.fromkeys(kr_regimes, True),
                       regimes=kr_regimes, published_limits=dict(exposure_cap=50, risk_cap=5))
    kr = cohort.freeze(dict(evidence(), market="KR"), [event()], lambda *_: kr_snapshot, READY)
    assert kr["status"] == "ready"
    assert kr["cutoff"] != us["cutoff"]
    prices = bars(kr)
    kr_result = cohort.evaluate(kr, lambda m, _: prices if m == "KR" else pytest.fail(m), LATE)
    assert all(r["status"] == "complete" for r in kr_result)
    assert all(r["filled"]["cash_pct"] > 0 for r in kr_result)
    assert us["caps"]["market_exposure_pct"] == 100 and kr["caps"]["market_exposure_pct"] == 50


def test_binding_sector_and_theme_caps_leave_cash_without_refilling():
    rows = [dict(candidate(i), sector="Single sector", macro_theme="Single theme") for i in range(12)]
    settings = dict(SETTINGS, max_sector_alloc_pct=14, max_global_theme_alloc_pct=10)
    plan = cohort.freeze(dict(evidence(), screen=settings), [event()], lambda *_: snapshot(rows), READY)
    assert sum(order["planned_pct"] for order in plan["plans"]["sequential"]) == 10
    assert plan["plans"]["equal10"] == []
    assert len(plan["eligible"]) == 12
