"""Synthetic evidence only. No published data or network access required."""
from datetime import datetime, timedelta, timezone
import gzip
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest
import pandas as pd
from streamlit.testing.v1 import AppTest

import app
import sector_source as source
from gpt_export import build_analysis_export
from test_bundle_recovery import fixture as core_files
from test_chart_views import stock_record
from sector_review_view import load_sector_review
from test_chart_coverage import grid_script


NOW = datetime(2026, 1, 12, 12, tzinfo=timezone.utc)
URL = "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies"
LOCAL = {"mode": "local", "dir": "example"}


def fixture(market="US", ticker="BRK.B", now=NOW, observation=None, **changes):
    kr = market == "KR"
    checked = now - timedelta(hours=3)
    policy = "a" * 64
    row = dict(market=market, ticker=ticker, sub_market="KOSPI" if kr else "SP500",
               name="Company 0", macro_theme="Theme", sector="Tech")
    obs = dict(market=market, ticker=ticker, name=row["name"], current_macro_theme="Theme",
               current_sector="Tech", policy_hash=policy, source_valid=True,
               retrieved_at=(checked - timedelta(hours=1)).isoformat(),
               source_as_of=(checked - timedelta(days=1)).date().isoformat(),
               provider="KRX" if kr else URL, source_urls=["https://data.krx.co.kr/" if kr else URL],
               raw_sector="전기·전자" if kr else "Health Care",
               raw_sub_industry="" if kr else "Life Sciences Tools & Services")
    obs.update(changes)
    obs.update(observation or {})
    info = dict(status="CHECKED", checked_at=checked.isoformat(), policy_hash=policy,
                observed=1, blocked=0)
    state = dict(schema="sector-review-state-1", markets={market: info},
                 observations={market + ":" + ticker: obs})
    raw = json.dumps(state).encode()
    stamp = (now - timedelta(hours=1)).isoformat()
    doc = dict(schema="sector-review-1", run_id=f"synthetic-{market}-{ticker}", status="ready", generated_at=stamp,
               state_ref=hashlib.sha256(raw).hexdigest(), automatic_application=False,
               markets={market: dict(info, status="NOT_DUE")}, candidates=[])
    payload = json.dumps(doc).encode()
    man = dict(run_id=doc["run_id"], generated_at=stamp, files={"sector_review.json": {
        "bytes": len(payload), "sha256": hashlib.sha256(payload).hexdigest()}})
    doc, status = load_sector_review(payload, man)
    assert status["status"] == "ready"
    bundle = SimpleNamespace(man=man, sector_review=doc, sector_review_source=status,
                             cand=pd.DataFrame([row]))
    return bundle, row, gzip.compress(raw)


def lookup(monkeypatch, **changes):
    b, row, data = fixture(**changes)
    read = Mock(return_value=data)
    monkeypatch.setattr(source, "_read", read)
    return b, row, read


@pytest.mark.parametrize("market,ticker,observed,valid", [
    ("US", "BRK.B", " brk.b ", True),
    ("KR", "000123", "123", True),
    ("US", "BRK.B", "BRK-B", False),
    ("KR", "000123", "124", False),
    ("US", "NONE", None, False),
])
def test_observation_ticker_identity(monkeypatch, market, ticker, observed, valid):
    b, row, read = lookup(monkeypatch, market=market, ticker=ticker, observation={"ticker": observed})
    cache = {}
    assert bool(source.lookup(b, row, LOCAL, cache, NOW).sector) == valid
    if valid:
        assert source.lookup(b, row, LOCAL, cache, NOW).sector
        read.assert_called_once()


def test_verified_cache_rechecks_identity_expiry_and_corrected_publication(monkeypatch):
    b, row, read = lookup(monkeypatch)
    cache = {}
    before = row.copy()
    result = source.lookup(b, dict(row, ticker="brk.b"), LOCAL, cache, NOW)
    assert result.sector == "Health Care" and result.industry == "Life Sciences Tools & Services"
    assert "수집일" in result.note
    assert not source.lookup(b, dict(row, name="Other"), LOCAL, cache, NOW).sector
    assert not source.lookup(b, dict(row, sector="Other"), LOCAL, cache, NOW).sector
    expired = source.lookup(b, row, LOCAL, cache, NOW + timedelta(days=7, hours=-4))
    assert not expired.sector and "2026-01-12" in expired.note
    assert read.call_count == 1 and row == before
    other = dict(LOCAL, dir="other")
    source.lookup(b, row, other, cache, NOW)
    assert read.call_count == 2
    corrected, row, data = fixture(raw_sector="Revised")
    read.return_value = data
    assert source.lookup(corrected, row, other, cache, NOW).sector == "Revised"
    assert read.call_count == 3


def test_kr_zero_prefix_and_no_inferred_industry(monkeypatch):
    b, row, read = lookup(monkeypatch, market="KR", ticker="000123")
    row["ticker"] = "123"
    result = source.lookup(b, row, LOCAL, {}, NOW)
    assert result.sector == "전기·전자" and not result.industry
    assert "기준일" in result.note
    assert not source.lookup(b, dict(row, market="US", sub_market="SP500"), LOCAL, {}, NOW).sector


@pytest.mark.parametrize("changes", [
    {"source_valid": False}, {"policy_hash": "b"*64}, {"provider": "other"},
    {"retrieved_at": NOW.isoformat()}, {"retrieved_at": "2025-01-01T00:00:00Z"},
    {"source_as_of": "2099-01-01"}, {"raw_sector": "", "raw_sub_industry": ""},
    {"source_urls": ["https://other.invalid/path"]}, {"current_macro_theme": "other"},
    {"raw_sector": "A https://example.invalid/path"}, {"raw_sub_industry": "<b>Example</b>"},
    {"raw_sector": "ref " + "e"*64}, {"raw_sector": "www.example.invalid"},
])
def test_unconfirmed_source_hidden(monkeypatch, changes):
    b, row, _ = lookup(monkeypatch, **changes)
    result = source.lookup(b, row, LOCAL, {}, NOW)
    assert not result.sector and not result.industry and result.note


@pytest.mark.parametrize("market,ticker,other", [("US", "BRK.B", "brk.b"), ("KR", "000123", "123")])
def test_duplicate_outside_visible_filter_blocks_lookup(monkeypatch, market, ticker, other):
    b, row, read = lookup(monkeypatch, market=market, ticker=ticker)
    b.cand.loc[1] = dict(row, ticker=other, name="Other",
                         sub_market="NASDAQ100" if market == "US" else "KOSDAQ")
    assert not source.lookup(b, row, LOCAL, {}, NOW).sector
    read.assert_not_called()


@pytest.mark.parametrize("kind", ["absent", "waiting", "wrong_run", "unsafe_ref", "future"])
def test_invalid_bundle_does_not_read(monkeypatch, kind):
    b, row, read = lookup(monkeypatch)
    if kind == "absent":
        b.sector_review_source = {"status": "absent"}
    elif kind == "waiting":
        b.sector_review["markets"]["US"]["status"] = "WAITING_FOR_FRESH_SOURCE"
    elif kind == "wrong_run":
        b.man["run_id"] = "other"
    elif kind == "future":
        b.sector_review["generated_at"] = (NOW + timedelta(days=1)).isoformat()
    else:
        b.sector_review["state_ref"] = "../other"
    assert not source.lookup(b, row, LOCAL, {}, NOW).sector
    read.assert_not_called()


@pytest.mark.parametrize("raw", [b'{"schema":1,"schema":2}', b'{}', b'x'*8_000_001])
def test_reject_invalid_object(raw):
    with pytest.raises(ValueError):
        source._decode(gzip.compress(raw), hashlib.sha256(raw).hexdigest())


def test_bad_hash_and_network_failure_do_not_poison_cache(monkeypatch):
    b, row, read = lookup(monkeypatch)
    read.side_effect = [OSError("private"), gzip.compress(b"{}"), read.return_value]
    cache = {}
    for _ in range(2):
        result = source.lookup(b, row, LOCAL, cache, NOW)
        assert not cache and not result.sector and "private" not in result.note
    assert source.lookup(b, row, LOCAL, cache, NOW).sector


def test_local_and_github_limit_reads_and_hide_tokens(tmp_path, monkeypatch):
    b, row, data = fixture()
    ref = b.sector_review["state_ref"]
    rel = f"history/sector_review/objects/{ref}.json.gz"
    path = tmp_path / rel
    path.parent.mkdir(parents=True)
    path.write_bytes(data)
    local = dict(LOCAL, dir=str(tmp_path))
    remote = dict(mode="github", repo="example-owner/example", root="published",
                  token="synthetic-test-value", branch="main")
    response = MagicMock()
    response.raw.read.return_value = data
    get = Mock(return_value=MagicMock(__enter__=Mock(return_value=response)))
    monkeypatch.setattr(source.requests, "get", get)
    cache = {}
    labels = source.lookup(b, row, local, cache, NOW)
    assert labels.sector == "Health Care"
    get.assert_not_called()
    assert source.lookup(b, row, remote, cache, NOW) == labels
    assert get.call_args.args[0].endswith("/published/" + rel)
    assert get.call_args.kwargs["stream"] is True
    response.raw.read.assert_called_once_with(source.PACKED_LIMIT + 1)
    assert remote["token"] not in repr(cache)
    monkeypatch.setattr(source, "PACKED_LIMIT", len(data) - 1)
    for src in (local, remote):
        assert not source.lookup(b, row, src, {}, NOW).sector


def test_corrected_manifest_refreshes_bundle_and_candidates(tmp_path, monkeypatch):
    _, man = core_files(tmp_path)
    src = dict(LOCAL, dir=str(tmp_path))
    for enabled, ticker in [("false", "OLD"), ("true", "NEW"), ("false", "NEW")]:
        monkeypatch.setenv("SECTOR_SOURCE_DISPLAY_ENABLED", enabled)
        raw = pd.DataFrame([dict(stock_record(), ticker=ticker)]).to_csv(index=False).encode()
        (tmp_path / "latest/candidates.csv").write_bytes(raw)
        man["files"]["candidates.csv"]["sha256"] = hashlib.sha256(raw).hexdigest()
        b, errors = app.load_bundle_cached(str(tmp_path), man["run_id"], src, man)
        assert not errors and not b.core_errors
        assert app.prepare_candidates(b).ticker.tolist() == [ticker]


def test_grid_chart_cache_tracks_corrections_with_same_run():
    script = grid_script(1, 1).replace("f=app.filter", """
import streamlit as st
revision = st.session_state.get("revision", "before")
b.man["files"] = {"charts.json.gz": {"sha256": revision}}
b.charts["US:T000"]["c"][-1] = 201. if revision == "after" else 101.
f=app.filter""")
    at = AppTest.from_string(script, default_timeout=30).run()
    assert not at.exception
    first = at.get("plotly_chart")[0].proto.spec
    at.session_state["revision"] = "after"
    at.run()
    assert not at.exception and at.get("plotly_chart")[0].proto.spec != first


def test_source_does_not_modify_candidate_values_order_or_exports(monkeypatch):
    b, row, read = lookup(monkeypatch)
    records = [dict(stock_record(), **row, sector_power=65., is_actionable=True, selected=True,
                    in_buy_zone=True, is_true_vcp=True, portfolio_alloc_pct=4.),
               dict(stock_record(), ticker="NEXT", selected=False, sector_power=52.,
                    in_buy_zone=False, is_true_vcp=False, is_actionable=False)]
    candidates = pd.DataFrame(records)
    b = app.Bundle(man=b.man, summ={}, cand=candidates, watch=candidates.iloc[:1].copy(),
                   sector_review=b.sector_review, sector_review_source=b.sector_review_source)
    original = b.cand.to_csv(index=False)

    def snapshot():
        prepared = app.prepare_candidates(b)
        frames = [prepared]
        for mode in ("CAUTION", "ATTACK", "RISK_OFF"):
            filtered = app.filter_by_tactical_mode(prepared, mode, False, False, False, 0, ["Tech"], "")
            allocated = app.allocation_view(filtered, dict(scale_kr=1., scale_us=.5))
            assert allocated.ticker.tolist() == ["BRK.B"]
            assert allocated.portfolio_alloc_pct.tolist() == [2.]
            frames.extend([filtered, allocated])
        with patch("gpt_export.datetime", wraps=datetime) as clock:
            clock.now.return_value = NOW
            export = build_analysis_export(b.man, b.summ, b.watch, b.cand, b.sectors)
        assert "BRK.B" in export.text and "Health Care" not in export.text
        return frames, export.text

    monkeypatch.setenv("SECTOR_SOURCE_DISPLAY_ENABLED", "false")
    before, baseline = snapshot()
    monkeypatch.setenv("SECTOR_SOURCE_DISPLAY_ENABLED", "true")
    read.assert_not_called()
    assert source.lookup(b, app.prepare_candidates(b).iloc[0], LOCAL, {}, NOW).sector == "Health Care"
    for enabled in ("true", "false"):
        monkeypatch.setenv("SECTOR_SOURCE_DISPLAY_ENABLED", enabled)
        after, exported = snapshot()
        for expected, actual in zip(before, after, strict=True):
            pd.testing.assert_frame_equal(expected, actual)
        assert exported == baseline
        assert b.cand.to_csv(index=False) == original


def test_subindustry_without_sector_and_mixed_providers(monkeypatch):
    urls = sorted([URL, "https://en.wikipedia.org/wiki/Nasdaq-100"])
    b, row, _ = lookup(monkeypatch, source_urls=urls, provider="|".join(urls), raw_sector="")
    labels = source.lookup(b, row, LOCAL, {}, NOW)
    assert not labels.sector and labels.industry and "복수 원천" in labels.note


@pytest.mark.parametrize("available", [0, 1])
def test_grid_only_reads_on_selection(monkeypatch, available):
    now = datetime.now(timezone.utc)
    b, row, data = fixture(ticker="T000", now=now)
    read = Mock(return_value=data)
    monkeypatch.setattr(source, "_read", read)
    monkeypatch.setenv("DATA_DIR", "synthetic")
    monkeypatch.delenv("SECTOR_SOURCE_DISPLAY_ENABLED", raising=False)
    script = grid_script(1, available).replace("f=app.filter", f"""
b.man={b.man!r}
b.sector_review={b.sector_review!r}
b.sector_review_source={b.sector_review_source!r}
b.cand['macro_theme']='Theme'
f=app.filter""")
    at = AppTest.from_string(script, default_timeout=30).run()
    if available:
        at.button(key="grid_detail_btn_US_T000_0").click().run()
    else:
        at.selectbox(key="grid_missing_pick").set_value("US:T000").run()
    key = "grid_detail_mode_US:T000"
    assert not at.exception and "업종 근거" not in at.radio(key=key).options
    monkeypatch.setenv("SECTOR_SOURCE_DISPLAY_ENABLED", "true")
    at.run()
    assert at.radio(key=key).value == "7대 추세·배분"
    read.assert_not_called()
    at.radio(key=key).set_value("업종 근거").run()
    assert not at.exception and any("Life Sciences" in v.value for v in at.text)
    at.run()
    assert read.call_count == 1
    monkeypatch.setenv("SECTOR_SOURCE_DISPLAY_ENABLED", "false")
    at.run()
    assert not at.exception and "업종 근거" not in at.radio(key=key).options
    assert not any("Life Sciences" in v.value for v in at.text)
