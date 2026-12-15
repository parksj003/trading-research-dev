"""Regression tests for cohort commit information and write preflight."""
from concurrent.futures import ThreadPoolExecutor
import json
from shutil import copytree

import pytest

from test_portfolio_cohort_fixes import captured_study, five_day_study, json_snapshot
from test_portfolio_cohorts import DAY, LATE, READY, bars, freeze, pinned_repo
from watchlist import portfolio_cohort_store as store
from watchlist import portfolio_cohorts as cohort
from watchlist.exit_policy_experiments import session_time


@pytest.fixture(scope="module")
def study_history(tmp_path_factory):
    directory = tmp_path_factory.mktemp("cohort-transactions")
    repo = directory / "git"
    evidence = pinned_repo(repo)
    root = directory / "study"
    assert store.capture(root, repo, evidence, READY) == "ready"
    states = {0: (root / "summary.json").read_bytes()}
    plan = freeze()
    prices = bars(plan)
    for horizon in (5, 10, 20):
        day = cohort.core.offset("US", plan["entry_session"], horizon - 1)
        rows = store.evaluate(root, "US", DAY, lambda *_: prices.loc[:day], session_time("US", day, "close"))
        assert sum(row["status"] == "complete" for row in rows) == 2 * (5, 10, 20).index(horizon) + 2
        states[horizon] = (root / "summary.json").read_bytes()
    return root, repo, evidence, plan, prices, states


@pytest.mark.parametrize(("primary", "recovery"), [(0, 0), (5, 0), (0, 5), (5, 5), (10, 5), (5, 10)])
def test_two_stale_summaries_preserve_all_sealed_prices(tmp_path, study_history, primary, recovery):
    source, _, _, plan, prices, states = study_history
    root = copytree(source, tmp_path / "study")
    (root / "summary.json").write_bytes(states[primary])
    (root / "recovery-summary.json").write_bytes(states[recovery])
    assert (root / "previous-summary.json").read_bytes() == states[10]
    before = json_snapshot(root)
    prices = prices.copy()
    sealed_day = cohort.core.offset("US", plan["entry_session"], 11)
    prices.loc[sealed_day, "_split_evidence"] = cohort.identity({"corrected": True})

    rows = store.evaluate(root, "US", DAY, lambda *_: prices, LATE)
    assert len(rows) == 6
    assert all(
        (row["status"], row["return_pct"], row["reasons"]) == (
            "withheld", None, ["VALIDATED_PRICE_PATH_CHANGED"],
        )
        for row in rows
    )
    assert (root / "previous-summary.json").read_bytes() == states[20]
    for path, data in before.items():
        if path.parts[0] in {"inputs", "evaluations"}:
            assert (root / path).read_bytes() == data
    revisions = {path: json.loads(data) for path, data in json_snapshot(root).items()
                 if path.parts[0] == "evaluations"}
    assert len(revisions) == 5
    current = json.loads((root / "summary.json").read_bytes())["body"]["cohorts"][f"US/{DAY}"]
    previous = json.loads(states[20])["body"]["cohorts"][f"US/{DAY}"]
    for entry in (current, previous):
        assert store.previous_revision(root, entry)["price_seals"]
    assert store.previous_revision(root, current)["price_seals"] == store.previous_revision(root, previous)["price_seals"]


def exact_proposed_size(monkeypatch, size):
    prepare = store.prepare_evaluation

    def padded(root, summary, plan, rows, evaluated_at):
        adjust = [dict(row) for row in rows]
        adjust[0]["reasons"] = [""]
        _, _, initial = prepare(root, summary, plan, adjust, evaluated_at)
        adjust[0]["reasons"] = ["x" * (size - len(initial))]
        return prepare(root, summary, plan, adjust, evaluated_at)

    monkeypatch.setattr(store, "prepare_evaluation", padded)


@pytest.mark.parametrize("command", ["capture", "evaluate"])
@pytest.mark.parametrize("size", [4_000_000, 4_000_001])
@pytest.mark.parametrize("store_state", ["normal", "primary-stale", "recovery-stale",
                                         "ambiguous", "damaged", "wrong-contract"])
def test_exact_size_boundary_and_recovery_preflight(tmp_path, study_history, monkeypatch, command, size, store_state):
    source, repo, evidence, plan, prices, states = study_history
    root = copytree(source, tmp_path / "study")
    if store_state == "primary-stale":
        (root / "summary.json").write_bytes(states[10])
    elif store_state == "recovery-stale":
        (root / "recovery-summary.json").write_bytes(states[10])
    elif store_state == "ambiguous":
        original = tmp_path / "alternate"
        store.capture(original, repo, evidence, READY)
        corrected = prices.copy()
        corrected.loc[plan["entry_session"], "_split_evidence"] = cohort.identity({"alternate": True})
        store.evaluate(original, "US", DAY, lambda *_: corrected, LATE)
        for path in (original / "evaluations").glob("*.json"):
            (root / "evaluations" / path.name).write_bytes(path.read_bytes())
        (root / "recovery-summary.json").write_bytes((original / "summary.json").read_bytes())
    elif store_state == "damaged":
        (root / "recovery-summary.json").write_bytes(b"{")
    elif store_state == "wrong-contract":
        monkeypatch.setattr(cohort, "contract", lambda: {"other": "synthetic"})
    before = json_snapshot(root)
    exact_proposed_size(monkeypatch, size)

    def run():
        if command == "capture":
            # A distinct cohort with a valid existing store and frozen original input.
            return store.capture(root, repo, dict(evidence, market="KR", complete=False, events=[]), READY)
        return store.evaluate(root, "US", DAY, lambda *_: prices, LATE)

    if store_state in {"ambiguous", "damaged", "wrong-contract"}:
        with pytest.raises(ValueError):
            run()
    elif size > store.MAX_SUMMARY_BYTES:
        with pytest.raises(ValueError, match="RESEARCH_SUMMARY_LIMIT"):
            run()
    else:
        run()
        assert len((root / "summary.json").read_bytes()) == size
        assert (root / "summary.json").read_bytes() == (root / "recovery-summary.json").read_bytes()
        assert (root / "previous-summary.json").read_bytes() == states[20]
        return
    assert json_snapshot(root) == before


@pytest.mark.parametrize("command", ["capture", "evaluate"])
@pytest.mark.parametrize("input_state", ["missing", "different"])
def test_invalid_committed_input_stops_before_any_repair(tmp_path, study_history, command, input_state):
    source, repo, evidence, _, prices, states = study_history
    root = copytree(source, tmp_path / "study")
    (root / "summary.json").write_bytes(states[10])
    path = root / "inputs" / "US" / f"{DAY}.json"
    if input_state == "missing":
        path.unlink()
    else:
        original = json.loads(path.read_bytes())
        original["plan"]["observed_through"] = LATE
        original["sha256"] = cohort.identity(original["plan"])
        path.write_bytes(store.core.encode(original))
    before = json_snapshot(root)
    with pytest.raises(ValueError, match="RESEARCH_INPUT_INTEGRITY"):
        if command == "capture":
            store.capture(root, repo, evidence, READY)
        else:
            store.evaluate(root, "US", DAY, lambda *_: pytest.fail("read invalid input"), LATE)
    assert json_snapshot(root) == before


@pytest.mark.parametrize("file_state", ["missing-witness", "unreadable-witness", "ahead-previous"])
def test_unproven_latest_state_writes_nothing(tmp_path, study_history, file_state):
    source, _, _, _, _, states = study_history
    root = copytree(source, tmp_path / "study")
    witness = root / store.COMMITTED_SUMMARY
    if file_state == "missing-witness":
        witness.unlink()
    elif file_state == "unreadable-witness":
        witness.write_bytes(b"{")
    else:
        for name in ("summary.json", store.RECOVERY_SUMMARY, store.COMMITTED_SUMMARY):
            (root / name).write_bytes(states[10])
        (root / store.PREVIOUS_SUMMARY).write_bytes(states[20])
    before = json_snapshot(root)
    with pytest.raises(ValueError):
        store.evaluate(root, "US", DAY, lambda *_: pytest.fail("read prices before commit check"), LATE)
    assert json_snapshot(root) == before


@pytest.mark.parametrize("stage", ["inputs", "evaluations", "previous-summary.json",
                                  "committed-summary.json", "recovery-summary.json", "summary.json"])
@pytest.mark.parametrize("timing", ["before", "after"])
def test_capture_retries_after_interrupted_write(tmp_path, study_history, monkeypatch, stage, timing):
    source, repo, evidence, _, _, states = study_history
    root = copytree(source, tmp_path / "interrupted")
    baseline = copytree(source, tmp_path / "uninterrupted")
    info = dict(evidence, market="KR", complete=False, events=[])
    before = json_snapshot(root)
    assert store.capture(baseline, repo, info, READY) == "withheld"
    expected = json_snapshot(baseline)
    atomic = store.core._atomic_write

    def interrupted(path, raw):
        target = stage in (path.relative_to(root).parts[0], path.name)
        if target and timing == "before":
            raise OSError("synthetic interruption")
        atomic(path, raw)
        if target and timing == "after":
            raise OSError("synthetic interruption")

    with monkeypatch.context() as patch:
        patch.setattr(store.core, "_atomic_write", interrupted)
        with pytest.raises(OSError, match="synthetic interruption"):
            store.capture(root, repo, info, READY)
    interrupted_files = json_snapshot(root)
    for path, raw in before.items():
        if path.parts[0] in {"inputs", "evaluations"}:
            assert interrupted_files[path] == raw
    was_committed = stage in {"recovery-summary.json", "summary.json"} or (
        stage == "committed-summary.json" and timing == "after"
    )
    assert (root / store.COMMITTED_SUMMARY).read_bytes() == (
        (baseline / "summary.json").read_bytes() if was_committed else states[20]
    )
    assert store.capture(root, repo, info, READY) == "withheld"
    assert json_snapshot(root) == expected
    assert store.capture(root, repo, info, READY) == "withheld"
    assert json_snapshot(root) == expected


@pytest.mark.parametrize("stage", ["contract.json", "committed-summary.json", "recovery-summary.json", "summary.json"])
@pytest.mark.parametrize("timing", ["before", "after"])
def test_first_capture_retries_after_interrupted_initialization(tmp_path, study_history, monkeypatch, stage, timing):
    _, repo, evidence, _, _, _ = study_history
    baseline = tmp_path / "uninterrupted"
    root = tmp_path / "interrupted"
    assert store.capture(baseline, repo, evidence, READY) == "ready"
    atomic = store.core._atomic_write

    def interrupted(path, raw):
        if path.name == stage and timing == "before":
            raise OSError("synthetic initialization interruption")
        atomic(path, raw)
        if path.name == stage and timing == "after":
            raise OSError("synthetic initialization interruption")

    with monkeypatch.context() as patch:
        patch.setattr(store.core, "_atomic_write", interrupted)
        with pytest.raises(OSError, match="initialization interruption"):
            store.capture(root, repo, evidence, READY)
    assert store.capture(root, repo, evidence, READY) == "ready"
    assert json_snapshot(root) == json_snapshot(baseline)


def test_uncommitted_evaluation_never_supplies_price_seals(tmp_path, five_day_study, monkeypatch):
    source, plan, prices = five_day_study
    root = copytree(source, tmp_path / "study")
    before = json_snapshot(root)
    atomic = store.core._atomic_write
    ten = cohort.core.offset("US", plan["entry_session"], 9)
    cutoff = session_time("US", ten, "close")

    def interrupted(path, raw):
        if path.name == store.COMMITTED_SUMMARY:
            raise OSError("stop before commit")
        atomic(path, raw)

    with monkeypatch.context() as patch:
        patch.setattr(store.core, "_atomic_write", interrupted)
        with pytest.raises(OSError, match="stop before commit"):
            store.evaluate(root, "US", DAY, lambda *_: prices.loc[:ten], cutoff)
    staged = json_snapshot(root)
    orphan, = (p for p in staged.keys() - before.keys() if p.parts[0] == "evaluations")
    witness = next(p for p in before if p.name == store.COMMITTED_SUMMARY)
    assert staged[witness] == before[witness]

    updated_prices = prices.copy()
    uncommitted_day = cohort.core.offset("US", plan["entry_session"], 7)
    updated_prices.loc[uncommitted_day, "_split_evidence"] = cohort.identity({"updated after interruption": True})
    rows = store.evaluate(root, "US", DAY, lambda *_: updated_prices.loc[:ten], cutoff)
    assert all(row["status"] == "complete" for row in rows if row["horizon"] in {5, 10})
    assert (root / orphan).read_bytes() == staged[orphan]
    current = json.loads((root / "summary.json").read_bytes())["body"]["cohorts"][f"US/{DAY}"]
    assert orphan.stem != current["evaluation_hash"]
    after = json_snapshot(root)
    assert store.evaluate(root, "US", DAY, lambda *_: updated_prices.loc[:ten], cutoff) == rows
    assert json_snapshot(root) == after
    with pytest.raises(ValueError, match="OLDER_EVALUATION"):
        store.evaluate(root, "US", DAY, lambda *_: updated_prices, READY)
    assert json_snapshot(root) == after


def test_concurrent_evaluation_recovers_when_first_write_is_interrupted(tmp_path, study_history, monkeypatch):
    source, _, _, _, prices, _ = study_history
    root = copytree(source, tmp_path / "study")
    before = json_snapshot(root)
    atomic = store.core._atomic_write
    failed = False

    def interrupted(path, raw):
        nonlocal failed
        if path.name == store.COMMITTED_SUMMARY and not failed:
            failed = True
            raise OSError("synthetic concurrent interruption")
        atomic(path, raw)

    def run(_):
        try:
            return store.evaluate(root, "US", DAY, lambda *_: prices, LATE)
        except OSError:
            return None

    with monkeypatch.context() as patch:
        patch.setattr(store.core, "_atomic_write", interrupted)
        with ThreadPoolExecutor(2) as pool:
            result = list(pool.map(run, range(2)))
    assert sum(rows is None for rows in result) == 1
    rows, = [rows for rows in result if rows is not None]
    assert all(row["status"] == "complete" for row in rows)
    assert (root / store.COMMITTED_SUMMARY).read_bytes() == (root / "summary.json").read_bytes()
    after = json_snapshot(root)
    assert sum(p.parts[0] == "evaluations" for p in after.keys() - before.keys()) == 0
    assert store.evaluate(root, "US", DAY, lambda *_: prices, LATE) == rows
    assert json_snapshot(root) == after


@pytest.mark.parametrize("signal,session", [("2025-12-30", "2026-01-02"), ("2026-11-18", "2026-11-19")])
def test_reviewed_kr_special_open_keeps_one_minute_deadline(signal, session):
    next_session, cutoff = cohort.session_details("KR", signal)
    assert next_session == session
    assert cutoff.isoformat() == f"{session}T00:59:00+00:00"
