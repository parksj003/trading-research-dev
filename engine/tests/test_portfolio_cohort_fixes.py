"""Regression counterexamples from the independent PR #17 review."""
import copy
import itertools
import json
from shutil import copytree

import pandas as pd
import pytest

from test_portfolio_cohorts import DAY, LATE, READY, bars, candidate, evidence, event, freeze, pinned_repo, snapshot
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
    prices = bars(plan).iloc[:len(dates)].copy()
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


def test_summary_restore_preserves_completed_price_seals(tmp_path):
    repo = tmp_path / "git"
    evidence = pinned_repo(repo)
    root = tmp_path / "study"
    store.capture(root, repo, evidence, READY)
    plan = freeze()
    prices = bars(plan)
    prices.loc[pd.Timestamp("2026-11-01")] = prices.iloc[0]
    first = (root / "summary.json").read_bytes()
    five = cohort.core.offset("US", plan["entry_session"], 4)
    at = session_time("US", five, "close")
    initial = store.evaluate(root, "US", DAY, lambda *_: prices, at)
    assert all(row["status"] == "complete" for row in initial if row["horizon"] == 5)
    latest = (root / "summary.json").read_bytes()
    evaluations = {p: p.read_bytes() for p in (root / "evaluations").glob("*.json")}

    (root / "summary.json").unlink()
    with pytest.raises(ValueError, match="RECOVERY_REQUIRED"):
        store.evaluate(root, "US", DAY, lambda *_: prices, LATE)
    assert (root / "previous-summary.json").read_bytes() == first
    (root / "summary.json").write_bytes(first)

    corrected = prices.copy()
    corrected.loc[plan["entry_session"], "Open"] = 103
    invalidated = store.evaluate(root, "US", DAY, lambda *_: corrected, LATE)
    assert all(r["reasons"] == ["VALIDATED_PRICE_PATH_CHANGED"] and r["return_pct"] is None
               for r in invalidated)
    assert (root / "previous-summary.json").read_bytes() == latest
    assert all(path.read_bytes() == raw for path, raw in evaluations.items())
    assert store.evaluate(root, "US", DAY, lambda *_: corrected, LATE) == invalidated


@pytest.fixture(scope="module")
def captured_study(tmp_path_factory):
    fixture = tmp_path_factory.mktemp("captured-study")
    repo = fixture / "git"
    root = fixture / "study"
    assert store.capture(root, repo, pinned_repo(repo), READY) == "ready"
    return root


@pytest.fixture(scope="module")
def five_day_study(tmp_path_factory, captured_study):
    root = copytree(captured_study, tmp_path_factory.mktemp("five-day-study") / "study")
    plan = freeze()
    prices = bars(plan)
    five = cohort.core.offset("US", plan["entry_session"], 4)
    rows = store.evaluate(root, "US", DAY, lambda *_: prices.loc[:five], session_time("US", five, "close"))
    assert {row["strategy"] for row in rows if row["horizon"] == 5 and row["status"] == "complete"} == {
        "sequential", "equal10",
    }
    return root, plan, prices


def json_snapshot(root):
    return {path.relative_to(root): path.read_bytes() for path in root.rglob("*.json")}


@pytest.mark.parametrize("market", ["KR", "US"])
@pytest.mark.parametrize("condition", ["confirmed", "absent", "missing", "invalid", "boolean", "overflow", "split",
                                       "halt-and-split", "unrecognized-source", "no-attestation"])
def test_split_evidence_is_explicit_for_each_market(market, condition):
    selected = candidate(0)
    if market == "KR":
        selected.update(market="KR", sub_market="KOSPI", ticker="000001")
    published = snapshot([selected])
    if market == "KR":
        published.update(regimes=dict.fromkeys(cohort.core.TRACKS[market], {"regime": "CAUTION"}),
                         ok=dict.fromkeys(cohort.core.TRACKS[market], True),
                         published_limits={"exposure_cap": 50, "risk_cap": 5})
    plan = cohort.freeze(dict(evidence(), market=market), [event()], lambda *_: published, READY)
    assert plan["status"] == "ready"
    prices = bars(plan)
    field = "_split_ratio" if market == "KR" else "Stock Splits"
    start = plan["entry_session"]
    if condition == "absent":
        alternate = "Stock Splits" if market == "KR" else "_split_ratio"
        prices = prices.rename(columns={field: alternate})
    if condition in {"missing", "invalid", "boolean", "overflow", "split", "halt-and-split"}:
        prices[field] = prices[field].astype(object)
        prices.loc[start, field] = {"missing": None, "invalid": "n/a", "boolean": False, "overflow": 10**400,
                                    "split": 2.0, "halt-and-split": 0.5}[condition]
    if condition == "halt-and-split":
        prices.loc[start, ["IsHalt", "Open", "_raw_open_valid"]] = [True, float("nan"), False]
        prices["_halt_verified"] = prices["IsHalt"]
        prices["_halt_evidence"] = "synthetic reviewed exchange notice"
    if condition == "unrecognized-source":
        prices.loc[start, "_split_source"] = "inferred from adjusted prices"
    if condition == "no-attestation":
        prices.loc[start, "_split_evidence"] = " "
    rows = cohort.evaluate(plan, lambda *_: prices, LATE)
    if condition == "confirmed":
        assert all(row["status"] == "complete" and row["return_pct"] is not None for row in rows)
    else:
        assert all(row["status"] == "withheld" and row["return_pct"] is None for row in rows)
    if condition == "halt-and-split":
        assert all(row["reasons"] == ["HALT_PRICE_BASIS_UNVERIFIED"] for row in rows)


@pytest.mark.parametrize("changed", ["signal-attestation", "holding-attestation", "holding-overflow"])
def test_revised_split_attestation_invalidates_every_horizon(tmp_path, five_day_study, changed):
    original, plan, prices = five_day_study
    restored = copytree(original, tmp_path / "restored")
    prices = prices.copy()
    day = DAY if changed == "signal-attestation" else cohort.core.offset("US", plan["entry_session"], 2)
    if changed == "holding-overflow":
        prices["Stock Splits"] = prices["Stock Splits"].astype(object)
        prices.loc[day, "Stock Splits"] = 10**400
    else:
        prices.loc[day, "_split_evidence"] = cohort.identity({"replacement": "reviewed split evidence"})
    preceding = json_snapshot(restored)
    rows = store.evaluate(restored, "US", DAY, lambda *_: prices, LATE)
    assert {(r["status"], r["return_pct"], tuple(r["reasons"])) for r in rows} == {
        ("withheld", None, ("VALIDATED_PRICE_PATH_CHANGED",)),
    }
    for path, data in preceding.items():
        if path.parts[0] in {"inputs", "evaluations"} or path.name == "contract.json":
            assert (restored / path).read_bytes() == data


def test_kr_reviewed_coverage_guards_new_year_boundaries():
    for day in ("2027-01-01", "2027-01-04"):
        with pytest.raises(ValueError, match="CALENDAR_REVIEW_EXPIRED"):
            session_time("KR", day, "open")
    with pytest.raises(ValueError, match="CALENDAR_REVIEW_EXPIRED"):
        cohort.session_details("KR", "2026-12-30")

    for signal, expected_complete in (("2026-12-10", {5, 10}), ("2026-12-29", set())):
        entry, cutoff = cohort.session_details("KR", signal)
        plan = dict(freeze([]), market="KR", session=signal, entry_session=entry, cutoff=cutoff.isoformat())
        rows = cohort.evaluate(plan, lambda *_: pytest.fail("read prices"), "2027-01-15T23:00:00Z")
        assert {row["horizon"] for row in rows} == {5, 10, 20}
        for row in rows:
            if row["horizon"] in expected_complete:
                assert (row["status"], row["reasons"]) == ("no_candidate", [])
            else:
                assert (row["status"], row["reasons"], row["return_pct"]) == (
                    "withheld", ["CALENDAR_REVIEW_EXPIRED"], None,
                )


def test_summary_limit_keeps_all_saved_files(tmp_path, five_day_study, monkeypatch):
    original, _, prices = five_day_study
    root = copytree(original, tmp_path / "study")
    before = json_snapshot(root)
    evaluate = cohort.evaluate

    def oversized_rows(*args):
        rows = evaluate(*args)
        rows[0]["reasons"] = ["x" * store.MAX_SUMMARY_BYTES]
        return rows

    with monkeypatch.context() as patch:
        patch.setattr(cohort, "evaluate", oversized_rows)
        with pytest.raises(ValueError, match="RESEARCH_SUMMARY_LIMIT"):
            store.evaluate(root, "US", DAY, lambda *_: prices, LATE)
    assert json_snapshot(root) == before

    repo = tmp_path / "git"
    publication = pinned_repo(repo)
    new_input = dict(publication, market="KR", complete=False, events=[])
    size = (root / "summary.json").stat().st_size
    with monkeypatch.context() as patch:
        patch.setattr(store, "MAX_SUMMARY_BYTES", size)
        with pytest.raises(ValueError, match="RESEARCH_SUMMARY_LIMIT"):
            store.capture(root, repo, new_input, READY)
    assert json_snapshot(root) == before

    rows = store.evaluate(root, "US", DAY, lambda *_: prices, LATE)
    assert all(row["status"] == "complete" for row in rows)


def test_restored_backup_remains_consistent_after_contract_change(tmp_path, five_day_study, monkeypatch):
    original, _, prices = five_day_study
    restored = copytree(original, tmp_path / "restored")
    before = json_snapshot(original)
    assert json_snapshot(restored) == before
    assert (restored / "summary.json").read_bytes() == (restored / "recovery-summary.json").read_bytes()
    assert (restored / "previous-summary.json").read_bytes() != (restored / "summary.json").read_bytes()

    repo = tmp_path / "git"
    publication = pinned_repo(repo)
    revised = dict(cohort.contract(), proof="synthetic changed contract")
    with monkeypatch.context() as patch:
        patch.setattr(cohort, "contract", lambda: revised)
        with pytest.raises(ValueError, match="RESEARCH_CONTRACT_CHANGED"):
            store.evaluate(restored, "US", DAY, lambda *_: pytest.fail("read prices"), LATE)
        with pytest.raises(ValueError, match="RESEARCH_CONTRACT_CHANGED"):
            store.capture(restored, repo, publication, READY)
        assert store.capture(tmp_path / "revised", repo, publication, READY) == "ready"

    assert json_snapshot(restored) == before
    assert all(row["status"] == "complete" for row in store.evaluate(restored, "US", DAY, lambda *_: prices, LATE))
    assert json_snapshot(original) == before


@pytest.mark.parametrize(("stale_file", "corrected"), [
    pytest.param("recovery-summary.json", True, id="stale-recovery-corrected"),
    pytest.param("summary.json", False, id="stale-primary-unchanged"),
    pytest.param("summary.json", True, id="stale-primary-corrected"),
])
def test_summary_rollback_preserves_price_seals(tmp_path, five_day_study, stale_file, corrected):
    source, plan, prices = five_day_study
    root = copytree(source, tmp_path / "study")
    summary = root / "summary.json"
    previous = root / "previous-summary.json"
    last_good = summary.read_bytes()
    (root / stale_file).write_bytes(previous.read_bytes())
    if corrected:
        prices = prices.copy()
        prices.loc[plan["entry_session"], "Open"] = 103
    else:
        ten = cohort.core.offset("US", plan["entry_session"], 9)
        rows = store.evaluate(root, "US", DAY, lambda *_: prices.loc[:ten], session_time("US", ten, "close"))
        assert len(rows) == 6
        assert {(row["strategy"], row["horizon"], row["status"]) for row in rows} == {
            (strategy, horizon, status)
            for strategy in ("sequential", "equal10")
            for horizon, status in ((5, "complete"), (10, "complete"), (20, "pending"))
        }
        assert previous.read_bytes() == last_good
        last_good = summary.read_bytes()

    rows = store.evaluate(root, "US", DAY, lambda *_: prices, LATE)
    assert len(rows) == 6
    assert {(row["strategy"], row["horizon"]) for row in rows} == {
        (strategy, horizon) for strategy in ("sequential", "equal10") for horizon in (5, 10, 20)
    }
    if corrected:
        assert [(row["status"], row["reasons"], row["return_pct"]) for row in rows] == [
            ("withheld", ["VALIDATED_PRICE_PATH_CHANGED"], None),
        ] * 6
    else:
        assert all(row["status"] == "complete" and row["return_pct"] is not None for row in rows)
    assert previous.read_bytes() == last_good
    assert (root / "recovery-summary.json").read_bytes() == summary.read_bytes()
    stored = json.loads(summary.read_bytes())["body"]["cohorts"][f"US/{DAY}"]["rows"]
    assert [(row["status"], row["reasons"], row["return_pct"]) for row in stored] == [
        (row["status"], row["reasons"], row["return_pct"]) for row in rows
    ]


@pytest.mark.parametrize("damage", ["missing", "invalid-json", "wrong-checksum"])
def test_stale_summary_with_unusable_recovery_does_not_write(tmp_path, five_day_study, damage):
    source, _, _ = five_day_study
    root = copytree(source, tmp_path / "study")
    recovery = root / "recovery-summary.json"
    (root / "summary.json").write_bytes((root / "previous-summary.json").read_bytes())
    if damage == "missing":
        recovery.unlink()
    elif damage == "invalid-json":
        recovery.write_bytes(b"{")
    else:
        envelope = json.loads(recovery.read_bytes())
        envelope["sha256"] = "0" * 64
        recovery.write_text(json.dumps(envelope), encoding="utf-8")

    before = json_snapshot(root)
    with pytest.raises(ValueError):
        store.evaluate(root, "US", DAY, lambda *_: pytest.fail("read prices during recovery"), LATE)
    assert json_snapshot(root) == before


def test_summary_restore_rejects_conflicting_price_seals(tmp_path, captured_study, five_day_study):
    source, plan, prices = five_day_study
    root = copytree(source, tmp_path / "study")
    alternate = copytree(captured_study, tmp_path / "alternate")
    corrected = prices.copy()
    corrected.loc[plan["entry_session"], "Open"] = 103
    rows = store.evaluate(alternate, "US", DAY, lambda *_: corrected, LATE)
    assert all(row["status"] == "complete" for row in rows)

    for path in (alternate / "evaluations").glob("*.json"):
        target = root / path.relative_to(alternate)
        if not target.exists():
            target.write_bytes(path.read_bytes())
    (root / "recovery-summary.json").write_bytes((alternate / "summary.json").read_bytes())
    before = json_snapshot(root)
    with pytest.raises(ValueError, match="RESEARCH_SUMMARY_RECOVERY_REQUIRED"):
        store.evaluate(root, "US", DAY, lambda *_: pytest.fail("read prices during recovery"), LATE)
    assert json_snapshot(root) == before


@pytest.mark.parametrize("identified", [False, True])
def test_duplicate_activity_cannot_revive_withdrawal(tmp_path, identified):
    repo = tmp_path / "git"
    evidence = pinned_repo(repo)
    publish = evidence["events"][0]
    if identified:
        publish["receipt"]["id"] = 42
    at = pd.Timestamp(publish["available_at"])
    withdrawal = dict(kind="withdraw", source_commit=publish["receipt"]["after"],
                      available_at=(at + pd.Timedelta(minutes=1)).isoformat(),
                      evidence_at=(at + pd.Timedelta(minutes=1)).isoformat())
    duplicate = dict(publish, available_at=(at + pd.Timedelta(minutes=2)).isoformat())
    hashes = set()
    for i, events in enumerate(itertools.permutations([publish, withdrawal, duplicate])):
        root = tmp_path / f"permutation-{i}"
        assert store.capture(root, repo, dict(evidence, events=list(events)), READY) == "withheld"
        captured = json.loads((root / "inputs/US" / f"{DAY}.json").read_bytes())
        assert captured["plan"]["reason"] == "CONFLICTING_EDITION_EVIDENCE"
        hashes.add(captured["sha256"])
    assert len(hashes) == 1
    late_duplicate = dict(duplicate, evidence_at=READY)
    late_root = tmp_path / "late-duplicate"
    assert store.capture(late_root, repo,
                         dict(evidence, events=[late_duplicate, withdrawal, publish]), READY) == "withheld"
    captured = json.loads((late_root / "inputs/US" / f"{DAY}.json").read_bytes())
    assert captured["plan"]["reason"] == "EDITION_WITHDRAWN"


def test_distinct_publication_can_follow_withdrawal(tmp_path):
    repo = tmp_path / "git"
    evidence = pinned_repo(repo)
    publish = evidence["events"][0]
    publish["receipt"]["id"] = 42
    at = pd.Timestamp(publish["available_at"])
    withdrawn_at = (at + pd.Timedelta(minutes=1)).isoformat()
    republished_at = (at + pd.Timedelta(minutes=2)).isoformat()
    withdrawal = dict(kind="withdraw", source_commit=publish["receipt"]["after"],
                      available_at=withdrawn_at, evidence_at=withdrawn_at)
    changed_receipt = dict(publish["receipt"], timestamp=republished_at)
    republish = dict(publish, available_at=republished_at, receipt=changed_receipt)
    assert store.capture(tmp_path / "same-id", repo,
                         dict(evidence, events=[republish, withdrawal, publish]), READY) == "withheld"
    distinct = dict(republish, receipt=dict(changed_receipt, id=43))
    assert store.capture(tmp_path / "distinct-id", repo,
                         dict(evidence, events=[distinct, withdrawal, publish]), READY) == "ready"


@pytest.mark.parametrize("offset", [0, 2, 4])
def test_halt_cannot_bypass_split_check(offset):
    plan = freeze([candidate(0)])
    prices = bars(plan).assign(_halt_verified=False, _halt_evidence="", **{"Stock Splits": 0.0})
    day = cohort.core.offset("US", plan["entry_session"], offset)
    prices.loc[day, ["IsHalt", "_halt_verified", "_halt_evidence", "Stock Splits"]] = [
        True, True, "synthetic exchange suspension", 2.0,
    ]
    if offset:
        prices.loc[cohort.core.offset("US", day, 1):, ["Open", "High", "Low", "Close"]] = [50, 55, 49, 52]
    rows = cohort.evaluate(plan, lambda *_: prices, LATE)
    assert all(row["status"] == "withheld" and row["return_pct"] is None for row in rows)
    assert all(row["reasons"] == ["HALT_PRICE_BASIS_UNVERIFIED"] for row in rows)


def test_halt_requires_known_basis_after_five_day_completion(tmp_path):
    repo = tmp_path / "git"
    evidence = pinned_repo(repo)
    root = tmp_path / "study"
    store.capture(root, repo, evidence, READY)
    plan = freeze()
    prices = bars(plan).assign(_halt_verified=False, _halt_evidence="")
    five = cohort.core.offset("US", plan["entry_session"], 4)
    store.evaluate(root, "US", DAY, lambda *_: prices, session_time("US", five, "close"))
    (root / "summary.json").write_bytes((root / "previous-summary.json").read_bytes())
    next_day = cohort.core.offset("US", five, 1)
    prices.loc[next_day, ["IsHalt", "_halt_verified", "_halt_evidence", "_base_price_basis"]] = [
        True, True, "synthetic exchange suspension", pd.NA,
    ]
    rows = store.evaluate(root, "US", DAY, lambda *_: prices, LATE)
    assert all(row["status"] == "complete" for row in rows if row["horizon"] == 5)
    assert all(row["reasons"] == ["HALT_PRICE_BASIS_UNVERIFIED"] and row["return_pct"] is None
               for row in rows if row["horizon"] > 5)


def test_price_seal_uses_same_sessions_at_creation_and_recheck(tmp_path):
    repo = tmp_path / "git"
    evidence = pinned_repo(repo)
    root = tmp_path / "study"
    store.capture(root, repo, evidence, READY)
    plan = freeze()
    prices = bars(plan)
    prices.loc[pd.Timestamp("2026-11-01")] = prices.iloc[0]  # Non-session legacy row.
    five = cohort.core.offset("US", plan["entry_session"], 4)
    at = session_time("US", five, "close")
    initial = store.evaluate(root, "US", DAY, lambda *_: prices, at)
    assert store.evaluate(root, "US", DAY, lambda *_: prices, at) == initial
    extended = store.evaluate(root, "US", DAY, lambda *_: prices, LATE)
    assert all(row["status"] == "complete" for row in extended)
    prices.loc[plan["entry_session"], "Open"] = 103
    changed = store.evaluate(root, "US", DAY, lambda *_: prices, "2026-12-09T23:00Z")
    assert all(row["reasons"] == ["VALIDATED_PRICE_PATH_CHANGED"] for row in changed)


def test_manifest_receipt_conflicts_and_mismatch_are_withheld(tmp_path):
    repo = tmp_path / "git"
    evidence = pinned_repo(repo)
    publish = evidence["events"][0]
    manifest = store.core._read_core(repo, publish["receipt"]["after"], "manifest.json")
    matching = dict(publish, manifest_hash=store.core.digest(manifest))
    mismatched = dict(publish, manifest_hash="0" * 64)

    assert store.capture(tmp_path / "single-matching", repo, dict(evidence, events=[matching]), READY) == "ready"
    assert store.capture(tmp_path / "single-mismatch", repo, dict(evidence, events=[mismatched]), READY) == "withheld"
    for i, events in enumerate(itertools.permutations([matching, mismatched])):
        root = tmp_path / f"manifest-{i}"
        assert store.capture(root, repo, dict(evidence, events=list(events)), READY) == "withheld"
        captured = json.loads((root / "inputs/US" / f"{DAY}.json").read_bytes())
        assert captured["plan"]["reason"] == "CONFLICTING_EDITION_EVIDENCE"
