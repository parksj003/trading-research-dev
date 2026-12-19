import gzip
import hashlib
import json

import pytest
import blue_dot_view as view


def sample():
    tracks = {k: dict(day="2026-11-02", rows=[], signals=[], coverage={}) for k in view.TRACKS}
    manifest = json.dumps(dict(as_of={k:v["day"] for k,v in tracks.items()})).encode()
    body = dict(manifest_sha256=hashlib.sha256(manifest).hexdigest(), tracks=tracks)
    raw = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    doc = dict(schema=1, body=body, sha256=hashlib.sha256(raw).hexdigest())
    return manifest, doc


def test_revision_and_integrity():
    manifest, doc = sample()
    packed = gzip.compress(json.dumps(doc).encode())
    assert view.decode(manifest, packed) == doc["body"]["tracks"]
    with pytest.raises(ValueError):
        view.decode(manifest+b" ", packed)
    doc["body"]["tracks"]["SP500"]["day"] = "2020-01-01"
    with pytest.raises(ValueError):
        view.decode(manifest, gzip.compress(json.dumps(doc).encode()))


def test_summary_excludes_partial_windows_and_missing_observations():
    result = {"5": dict(return_pct=1, mae=-2, mfe=4)}
    rows = [dict(lead=n, results=result, gap_at=None) for n in (0, 3, 8, None)]
    rows += [dict(lead=None, results={}, gap_at=None), dict(lead=2, results=result, gap_at=1)]
    s = view.summary(rows, 5)
    assert s["추가 관찰"] == 5 and s["전환"] == 1 and s["미전환"] == 2
    assert s["전환율(%)"] == 33.33 and s["선행일 중앙값"] == 3


def test_existing_panel_shows_records_and_handles_read_failure():
    from streamlit.testing.v1 import AppTest
    manifest, doc = sample()
    doc["body"]["tracks"]["KOSPI"]["rows"] = [dict(
        state="new", ticker="000001", name="합성", first="2026-11-02",
        passed=False, selected=False, actionable=False, reason="RS")]
    doc["body"]["tracks"]["KOSPI"]["signals"] = [
        dict(ticker="000001", first="2026-11-02", converted=None, lead=None, results={"5": {"return":1, "mae":-2, "mfe":4}}, gap_at=None)]
    doc["sha256"] = hashlib.sha256(json.dumps(
        doc["body"], sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    packed = gzip.compress(json.dumps(doc).encode())
    app = AppTest.from_string("""
import blue_dot_view as view
import streamlit as st
view.render(lambda path: st.session_state[path])
""")
    app.session_state["latest/manifest.json"] = manifest
    app.session_state["blue_dot/latest.json.gz"] = packed
    app.run(timeout=15)
    assert not app.exception and len(app.dataframe) == 4
    assert app.dataframe[0].value.iloc[0]["상태"] == "신규"
    app.session_state["blue_dot/latest.json.gz"] = b"bad"
    app.run(timeout=15)
    assert not app.exception and app.info and not app.dataframe


def test_incomplete_horizon_and_observation_gap_are_distinct():
    signals = [dict(lead=None, results={}, gap_at=None),
               dict(lead=None, results={"5": None}, gap_at=1)]
    s = view.summary(signals, 5)
    assert s["기간 미도래"] == s["관찰 공백"] == 1
    p = view.performance(signals, 5, False)
    assert p["기간 미도래"] == p["가격 검증 보류"] == 1


def test_optional_panel_failure_is_contained(monkeypatch):
    import app
    calls = []
    monkeypatch.setattr(app, "_secret", lambda *_: "true")
    monkeypatch.setattr(app.st, "info", calls.append)
    def fail(_):
        raise RuntimeError("panel failure")
    monkeypatch.setattr(view, "render", fail)
    app._render_optional_blue_dot({})
    assert len(calls) == 1
    monkeypatch.setattr(app, "_secret", lambda *_: "false")
    app._render_optional_blue_dot({})
    assert len(calls) == 1
