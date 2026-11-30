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
    assert any("분석 2025-11-24" in v.value and "가격 2025-11-25 · 가격 지연" in v.value for v in at.text)
    assert any("섹터 분석 기준일 2025-11-24" in v.value for v in at.caption)
    assert any("2025-11-24" in v.value and "2025-11-25" in v.value for v in at.markdown)
