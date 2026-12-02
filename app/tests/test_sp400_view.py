import json
from pathlib import Path
from streamlit.testing.v1 import AppTest
import pytest
import sp400_view as view


def render(doc):
    raw = None if doc is None else json.dumps(doc).encode()
    return AppTest.from_string(
        "import sp400_view as v\n"
        f"v.render(lambda p: {raw!r}, now='2025-11-26T22:00:00Z')").run()


HEAD = dict(schema="sp400-observation-v1", observation_only=True, track="SP400")


@pytest.mark.parametrize("doc,kind,text", [
    (None, "info", "데이터 없음"),
    (dict(HEAD, status="off"), "info", "기능 OFF"),
    (dict(HEAD, status="failed", session="2025-11-24", scan={}, candidates=[], membership={}), "error", "수집 실패"),
    (dict(HEAD, track="SP500", status="ok"), "error", "게시 형식"),
])
def test_states(doc, kind, text):
    at = render(doc)
    assert not at.exception and text in getattr(at,kind)[0].value


def test_navigation_reads_only_observation_without_core_manifest(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    f = tmp_path / view.PATH
    f.parent.mkdir()
    f.write_text(json.dumps(dict(HEAD, status="off")))
    at = AppTest.from_file(str(Path(view.__file__).with_name("app.py")), default_timeout=30)
    at.session_state["main_page"] = view.PAGE
    at.run()
    assert not at.exception and not at.error and "기능 OFF" in at.info[0].value
    assert not any("포트폴리오" in p for p in at.radio(key="main_page").options)


def test_old_scan_current_price_and_stale_candidate():
    doc = dict(HEAD, mode="tracked", status="stale", session="2025-11-26", price_as_of="2025-11-25",
               membership=dict(stale=True, effective_date="2025-11-20", retrieved_at="2025-11-24T22:00:00Z"),
               candidates=[dict(ticker="SYN", name="가상", sector="기계", rs_score=90, last_close=123.45,
                                as_of="2025-11-25")],
               scan=dict(full_scan_date="2025-11-24", benchmark="IJH",
                         regime=dict(signal_light="CAUTION", regime_quality="ok"),
                         breadth=dict(breadth_valid_count=30,breadth_total=40,breadth_coverage_pct=75,
                                      breadth_status="정상"), sectors=[], stages=dict.fromkeys(view.STAGES,1),
                         rejection_reasons={"시총 미확인":1}, cap_distribution_usd={"median":2e9},
                         with_sp500_floor=dict(floor_usd=1e10,valid_cap=0,features=0,technical_pass=0)))
    at = render(doc)
    assert not at.exception and not at.error
    assert "오래된 구성종목" in at.warning[0].value
    at.radio(key="sp400_panel").set_value("후보 멀티차트").run()
    assert any("분석 2025-11-24" in v.value and "가격 2025-11-25 · 가격 지연" in v.value for v in at.text)
    assert any("섹터 분석 기준일 2025-11-24" in v.value for v in at.caption)
    assert any("2025-11-24" in v.value and "2025-11-25" in v.value for v in at.markdown)


def test_sector_charts_and_paged_grid_use_independent_payload(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    path = tmp_path / view.PATH
    path.parent.mkdir()
    dates = ["2025-11-24", "2025-11-25"]
    chart = dict(d=dates, o=[21, 22], h=[23, 24], l=[20, 21], c=[22, 23], v=[1200, 1300])
    rows = [dict(ticker=f"T{i}", name=f"Test {i}", sector="기계" if i < 5 else "금속",
                 rs_score=90-i, as_of=dates[-1], last_close=23) for i in range(6)]
    doc = dict(HEAD, mode="tracked", status="ok", session=dates[-1], price_as_of=dates[-1],
               membership={}, candidates=rows, charts={r["ticker"]:chart for r in rows},
               scan=dict(full_scan_date=dates[0], benchmark="IJH", regime=dict(signal_light="CAUTION",
                   regime_quality="ok"), breadth=dict(breadth_valid_count=30, breadth_total=40,
                   breadth_coverage_pct=75, breadth_status="정상"), rejection_reasons={}, stages={},
                   with_sp500_floor={}, cap_distribution_usd={}, sectors=[
                       dict(sector="기계",sub_rank=1,sector_power=80,univ_total=20,passed_cnt=8),
                       dict(sector="금속",sub_rank=2,sector_power=60,univ_total=10,passed_cnt=2)]))
    path.write_text(json.dumps(doc))
    at = AppTest.from_file(str(Path(view.__file__).with_name("app.py")), default_timeout=30)
    at.session_state["main_page"] = view.PAGE
    at.run()
    def traces(index=0):
        assert not at.exception and not at.error
        return json.loads(at.get("plotly_chart")[index].proto.spec)["data"]
    assert traces()[0]["type"] == "bar"
    at.radio(key="sp400_sector_mode").set_value("트리맵").run()
    assert traces()[0]["type"] == "treemap"
    at.radio(key="sp400_panel").set_value("후보 멀티차트").run()
    assert len(at.get("plotly_chart")) == 4
    assert [t["type"] for t in traces()] == ["candlestick", "bar"]
    at.selectbox(key="sp400_grid_page").set_value(1).run()
    assert len(at.get("plotly_chart")) == 2
    at.selectbox(key="sp400_candidate_sector").set_value("금속").run()
    assert len(at.get("plotly_chart")) == 1 and traces()[0]["x"] == dates
