"""Regression counterexamples from the independent PR #17 review."""
import copy
import itertools
import json

import pandas as pd
import pytest

from test_portfolio_cohorts import DAY, LATE, READY, bars, candidate, freeze, pinned_repo
from watchlist import portfolio_cohorts as cohort
from watchlist import portfolio_cohort_store as store
from watchlist import trend_watchlist as engine
from watchlist.analysis_report import tag_raw_price_quality
from watchlist.exit_policy_experiments import session_time


@pytest.mark.parametrize("offset", [0, 1])
def test_missing_open_cannot_certify_halt(offset):
    plan = freeze([candidate(0)])
    prices = bars(plan).assign(Volume=50000)
    day = cohort.core.offset("US", plan["entry_session"], offset)
    prices.loc[day, "Open"] = float("nan")
    prices = engine.tag_completed_sessions(engine.normalize_index(tag_raw_price_quality(prices)), "US")
    assert prices.loc[day, "IsHalt"]
    result = cohort.evaluate(plan, lambda *_: prices, LATE)
    assert all(row["status"] == "withheld" and row["return_pct"] is None for row in result)


def test_kr_old_special_session_is_rejected():
    plan = freeze([candidate(0)])
    plan.update(market="KR", session="2026-11-18", entry_session="2026-11-19",
                cutoff="2026-11-19T00:59:00Z")
    dates = cohort.core.calendar("KR").sessions_in_range("2026-11-18", "2026-12-08")
    prices = bars(freeze()).iloc[:len(dates)].copy()
    prices.index = dates
    prices["_base_price_basis"] = cohort.PRICE_BASIS["KR"]
    prices["_session_finality_version"] = 1
    prices.loc[plan["session"], "Close"] = 100
    assert pd.Timestamp(plan["entry_session"]) not in engine.kr_completed_cached_bars(None, prices).index
    result = cohort.evaluate(plan, lambda *_: prices, LATE)
    assert all(row["status"] == "withheld" for row in result if row["horizon"] in (5, 10))


@pytest.mark.parametrize("changed", [True, False])
def test_all_horizons_share_previously_verified_price_evidence(tmp_path, changed):
    repo = tmp_path / "git"
    evidence = pinned_repo(repo)
    root = tmp_path / "study"
    store.capture(root, repo, evidence, READY)
    plan = freeze()
    prices = bars(plan)
    five = cohort.core.offset("US", plan["entry_session"], 4)
    ten = cohort.core.offset("US", plan["entry_session"], 9)
    twenty = cohort.core.offset("US", plan["entry_session"], 19)
    store.evaluate(root, "US", DAY, lambda *_: prices.loc[:five], session_time("US", five, "close"))
    extended = prices.copy()
    if changed:
        extended.loc[plan["entry_session"], "Open"] = 103
    result = store.evaluate(root, "US", DAY, lambda *_: extended.loc[:ten], session_time("US", ten, "close"))
    if changed:
        assert all(r["status"] == "withheld" and r["return_pct"] is None for r in result)
        result = store.evaluate(root, "US", DAY, lambda *_: extended, session_time("US", twenty, "close"))
        assert all(r["status"] == "withheld" for r in result)
    else:
        assert all(r["status"] == "complete" for r in result if r["horizon"] <= 10)
        assert all(r["status"] == "pending" for r in result if r["horizon"] == 20)


def test_duplicate_receipt_order_and_conflict(tmp_path):
    repo = tmp_path / "git"
    evidence = pinned_repo(repo)
    good = evidence["events"][0]
    incomplete = copy.deepcopy(good)
    incomplete["receipt"].pop("before")
    plans = []
    for i, events in enumerate(itertools.permutations([good, incomplete])):
        root = tmp_path / str(i)
        assert store.capture(root, repo, dict(evidence, events=list(events)), READY) == "ready"
        plans.append(json.loads((root / "inputs/US" / (DAY + ".json")).read_bytes())["plan"])
    assert plans[0] == plans[1]
    conflicting = copy.deepcopy(good)
    conflicting["receipt"]["before"] = "f" * 40
    for i, events in enumerate(itertools.permutations([good, conflicting])):
        root = tmp_path / ("conflict" + str(i))
        assert store.capture(root, repo, dict(evidence, events=list(events)), READY) == "withheld"


def test_missing_first_summary_requires_recovery(tmp_path):
    repo = tmp_path / "git"
    evidence = pinned_repo(repo)
    root = tmp_path / "study"
    store.capture(root, repo, evidence, READY)
    saved = {p.relative_to(root): p.read_bytes() for p in root.rglob("*.json")}
    (root / "summary.json").unlink()
    with pytest.raises(ValueError, match="RECOVERY_REQUIRED"):
        store.capture(root, repo, dict(evidence, market="KR", events=[], complete=False), READY)
    assert not (root / "inputs/KR").exists()
    for name, raw in saved.items():
        if name.name != "summary.json":
            assert (root / name).read_bytes() == raw


@pytest.mark.parametrize("offset", [0, 1])
def test_independent_halt_evidence_and_return_after_halt(offset):
    plan = freeze([candidate(0)])
    prices = bars(plan)
    day = cohort.core.offset("US", plan["entry_session"], offset)
    prices.loc[day, ["IsHalt", "Open", "Low", "_raw_open_valid"]] = [True, float("nan"), float("nan"), False]
    prices["_halt_verified"] = False
    prices["_halt_evidence"] = ""
    assert all(r["status"] == "withheld" for r in cohort.evaluate(plan, lambda *_: prices, LATE))
    prices.loc[day, ["_halt_verified", "_halt_evidence"]] = [True, "synthetic reviewed exchange notice"]
    result = cohort.evaluate(plan, lambda *_: prices, LATE)
    assert all(r["status"] == ("unfilled" if offset == 0 else "complete") for r in result)


def test_legacy_seals_are_not_silently_discarded():
    with pytest.raises(ValueError, match="PRICE_SEAL_REVIEW_REQUIRED"):
        store.price_seals({"seals": {"sequential/5": "legacy"}})
