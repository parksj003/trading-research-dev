import copy
import hashlib
import json

from streamlit.testing.v1 import AppTest

from portfolio_cohorts_view import COMPLETE, METRICS, compare, decode


def fixture():
    metrics = dict.fromkeys(METRICS, 10)
    rows = [dict(strategy=strategy, horizon=horizon, status="complete",
                 return_pct=pr, planned=metrics, filled=metrics,
                 nonfills=0, costs_pct=0.15, reasons=[])
            for horizon in (5, 10, 20)
            for strategy, pr in (("sequential", 2.0), ("equal10", 3.0))]
    first = dict(market="US", session="2026-10-30", rows=rows)
    second = copy.deepcopy(first)
    second["session"] = "2026-11-02"
    second["rows"][3].update(status="withheld", return_pct=None, filled=None, reasons=["PRICE_MISSING"])
    return {"US/2026-10-30": first, "US/2026-11-02": second}


def serialize(entries):
    body = {"version": "v1", "model": "conditional_open", "cohorts": entries}
    raw = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return json.dumps({"body": body, "sha256": hashlib.sha256(raw).hexdigest()}).encode()


def test_paired_and_strategy_counts_use_distinct_denominators():
    entries = decode(serialize(fixture()))
    rows, count, delta = compare(entries, 10)
    assert count == 1 and delta == 1
    assert [row["전략별 완료"] for row in rows] == [2, 1]
    assert [row["공통 완료"] for row in rows] == [1, 1]
    assert rows[1]["보류"] == 1
    assert "no_candidate" in COMPLETE and "unfilled" in COMPLETE


def test_validation_page_is_lazy_and_off_has_no_research_controls():
    script = """
from app import Bundle, tab_validation
from unittest.mock import patch
with patch('app.render_exit_experiments'), patch('app.render_tracking'):
    tab_validation(Bundle(man={}, summ={}), read_cohorts=READER)
"""
    off = AppTest.from_string(script.replace("READER", "None")).run()
    assert not off.exception
    assert not off.checkbox
    on = AppTest.from_string(script.replace("READER", f"lambda path: {serialize(fixture())!r}")).run()
    assert not on.exception
    assert not on.metric
    on.checkbox(key="portfolio_cohort_view").check().run()
    assert not on.exception
    assert not on.metric
    assert any("선택한 시장과 기간" in info.value for info in on.info)
    on.radio[0].set_value("US").run()
    assert on.radio[1].value == 10
    assert on.metric[0].value == "+1.00%p"
    assert on.dataframe[0].value["전략별 완료"].tolist() == [2, 1]


def test_bad_summary_is_withheld_without_rendering_numbers():
    result = AppTest.from_string(
        "from portfolio_cohorts_view import render\nrender(lambda p: b'bad json')"
    ).run()
    assert not result.exception and result.warning
    assert not result.metric
