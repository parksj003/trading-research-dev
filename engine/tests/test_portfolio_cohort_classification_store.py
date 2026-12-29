"""Synthetic integration checks for the proposed Phase 1A research patch."""

import json

import pytest
from test_portfolio_cohorts import DAY, READY, candidate, pinned_repo

from watchlist import portfolio_cohort_store as store
from watchlist import portfolio_cohorts as cohort


@pytest.mark.parametrize("field", ["sector", "macro_theme"])
@pytest.mark.parametrize("label", ["기타·미분류", "기타·일반산업"])
@pytest.mark.parametrize("first", [True, False])
def test_csv_to_commit(tmp_path, field, label, first):
    repo, root = tmp_path / "repo", tmp_path / "result"
    bad = dict(candidate(1), sub_market="NASDAQ100")
    bad[field] = label
    rows = [bad, candidate(0)]
    receipt = pinned_repo(repo, candidates=rows if first else rows[::-1])
    assert store.capture(root, repo, receipt, READY) == "withheld"
    path = root / "inputs/US" / (DAY + ".json")
    saved = path.read_bytes()
    plan = json.loads(saved)["plan"]
    assert plan["reason"] == "UNVERIFIED_CLASSIFICATION"
    assert not plan["eligible"] and not plan["plans"]
    final = json.loads((root / "summary.json").read_bytes())
    rows = next(iter(final["body"]["cohorts"].values()))["rows"]
    assert len(rows) == 6
    assert all(r["status"] == "withheld" and r["return_pct"] is None for r in rows)
    assert store.capture(root, repo, receipt, READY) == "withheld"
    assert path.read_bytes() == saved


def test_old_contract_remains_protected(tmp_path, monkeypatch):
    repo, root = tmp_path / "repo", tmp_path / "result"
    receipt = pinned_repo(repo)
    original = cohort.contract()
    with monkeypatch.context() as patch:
        previous = dict(
            original,
            source_hashes={
                **original["source_hashes"],
                "portfolio_cohorts.py": "0" * 64,
            },
        )
        patch.setattr(cohort, "contract", lambda: previous)
        assert store.capture(root, repo, receipt, READY) == "ready"
    before = (root / "summary.json").read_bytes()
    with pytest.raises(ValueError, match="RESEARCH_CONTRACT_CHANGED"):
        store.capture(root, repo, receipt, READY)
    assert (root / "summary.json").read_bytes() == before
