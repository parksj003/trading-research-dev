"""Phase 1A classification boundaries. Synthetic records only."""

import pytest
from test_portfolio_cohorts import (
    DAY,
    LATE,
    READY,
    candidate,
    event,
    evidence,
    snapshot,
)

from watchlist import market_intelligence as core
from watchlist import portfolio_cohorts as cohort


def plan(market, rows):
    data = snapshot(rows)
    if market == "KR":
        data["rows"] = [
            dict(row, market="KR", sub_market="KOSPI", ticker=f"{i:06}")
            for i, row in enumerate(rows, 1)
        ]
        data["regimes"] = {
            track: {"regime": "CAUTION", "regime_quality": "ok", "as_of": DAY}
            for track in core.TRACKS[market]
        }
        data["ok"] = dict.fromkeys(data["regimes"], True)
        data["published_limits"] = {"exposure_cap": 50, "risk_cap": 5}
    return cohort.freeze(
        dict(evidence(), market=market), [event()], lambda *_: data, READY
    )


@pytest.mark.parametrize("market", ["KR", "US"])
@pytest.mark.parametrize("field", ["macro_theme", "sector"])
@pytest.mark.parametrize(
    "label",
    ["기타·미분류", "  기타·일반산업 ", "미분류", "일반산업", None, " Unknown "],
)
def test_placeholder_withholds_both_strategies(market, field, label):
    bad = dict(candidate(1), sector="IT 서비스")
    bad[field] = label
    frozen = plan(market, [candidate(0), bad])
    assert frozen["status"] == "withheld"
    assert frozen["reason"] == "UNVERIFIED_CLASSIFICATION"
    assert frozen["eligible"] == [] and frozen["plans"] == {}
    results = cohort.evaluate(
        frozen, lambda *_: pytest.fail("unexpected price read"), LATE
    )
    assert len(results) == len(cohort.STRATEGIES) * len(cohort.HORIZONS)
    assert all(r["status"] == "withheld" and r["return_pct"] is None for r in results)


@pytest.mark.parametrize("market", ["KR", "US"])
@pytest.mark.parametrize("gate", ["selected", "is_actionable", "in_buy_zone"])
def test_excluded_rows_do_not_block_classified_peers(market, gate):
    good = dict(candidate(0), macro_theme="기타·서비스", sector="IT 서비스")
    other = dict(candidate(1), macro_theme="기타·미분류")
    other[gate] = False
    baseline = plan(market, [good])
    combined = plan(market, [good, other])
    assert combined["status"] == baseline["status"] == "ready"
    assert combined["plans"] == baseline["plans"]
    assert combined["eligible"] == baseline["eligible"]
    assert plan(market, [other])["status"] == "no_candidate"
