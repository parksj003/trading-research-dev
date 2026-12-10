import gzip
import hashlib
import json

import pytest
from streamlit.testing.v1 import AppTest

from market_intelligence_view import load_run


def test_verified_reader_and_cached_reads():
    sha = lambda b: hashlib.sha256(b).hexdigest()
    run = "a" * 32
    source = {"source_commit": "b" * 40, "source_run_id": "synthetic", "source_manifest_hash": "c" * 64,
              "available_at": "2026-11-27T22:00:00Z"}
    payload = {"inputs": [source], "coverage": [dict(market="US", session_date=None, input=0,
                                                    quality="미확인", evaluated=0)], "events": []}
    body = gzip.compress(json.dumps(payload).encode())
    manifest = json.dumps(
        dict(
            schema=1,
            rule="connections-v1",
            run_id=run,
            source=source,
            events_bytes=len(body),
            events_sha256=sha(body),
        )
    ).encode()
    reads = []

    def read(path):
        reads.append(path)
        return manifest if path.endswith("manifest.json") else body

    args = ("synthetic", source["source_commit"], "connections-v1", run, sha(manifest))
    assert load_run(*args, read) == payload
    assert load_run(*args, read) == payload and len(reads) == 2
    with pytest.raises(ValueError):
        load_run(*args[:-1], "0" * 64, read)


@pytest.mark.parametrize("missing", [True, False])
def test_absent_and_mixed_sources(missing):
    script = """
import json
import streamlit as st
import market_intelligence_view as v
from unittest.mock import patch
data=dict(inputs=[dict(source_commit="a"*40,source_run_id="old",available_at="test")],
          events=[],coverage=[dict(market="US",session_date="2026-11-30",quality="정상",input=0,evaluated=2)])
with patch.object(v,"core_source",return_value="b"*40),patch.object(v,"load_run",return_value=data):
    v.panel({"mode":"local","dir":"."},{"run_id":"new"},"US",None,lambda *a: POINTER,[])
""".replace(
        "POINTER",
        "None"
        if missing
        else """json.dumps(dict(rule="connections-v1",run_id="a"*32,manifest_sha256="0"*64))""",
    )
    app = AppTest.from_string(script).run()
    assert not app.exception
    if missing:
        assert "게시물 없음" in app.caption[0].value
    else:
        assert "이전 정상" in app.warning[0].value and app.radio[0].value == 4


def test_latest_unaligned_publication_is_shown_beside_the_last_valid_session():
    app = AppTest.from_string("""
from market_intelligence_view import render
render(dict(
    inputs=[dict(available_at="2026-11-27T22:05:00Z"), dict(available_at="2026-11-30T22:05:00Z")],
    events=[],
    coverage=[
        dict(market="US", session_date="2026-11-27", input=0, quality="정상", evaluated=2),
        dict(market="US", session_date=None, input=1, quality="미확인", evaluated=0,
             last_evaluated_session="2026-11-27", reason="트랙 거래일 불일치"),
    ],
), "US")
""").run()
    assert not app.exception
    assert any("2026-11-27" in c.value for c in app.caption)
    assert any("평가 보류" in w.value and "트랙 거래일 불일치" in w.value for w in app.warning)
    assert not any("이벤트 없음" in i.value for i in app.info)


def test_loaded_timestamp_label_describes_the_displayed_run_load():
    app = AppTest.from_string("""
from market_intelligence_view import render
render(dict(coverage=[], inputs=[], events=[]), 'US', received_at='2026-11-27T22:00:00Z')
""").run()
    assert not app.exception
    assert any("이 판본 화면 로드 2026-11-27T22:00:00Z" in c.value for c in app.caption)


def test_withdrawn_and_original_observations_show_their_own_evidence():
    app = AppTest.from_string("""
from market_intelligence_view import render

day = '2026-11-27'
base = dict(market='US', session_date=day, theme='Synthetic', label='Widgets', kind='B',
            quality='부분 확인', persistence='초기')
first = dict(base, evidence=dict(candidates=[dict(track='SP500', ticker='BEFORE')], risk_flags=[]),
             input=0, revision=1, transition='신규', condition=True, state='진행', summary=['먼저 확인', '', '', ''])
last = dict(base, evidence=dict(candidates=[dict(track='NASDAQ100', ticker='AFTER')], risk_flags=[], withdraws_input=0),
            input=1, revision=2, transition='철회', condition=False, state='철회', summary=['조건 철회', '', '', ''])
render(dict(inputs=[dict(available_at='2026-11-27T22:00:00Z'), dict(available_at='2026-11-27T23:00:00Z')],
            coverage=[dict(market='US', session_date=day, input=1, quality='정상', evaluated=2)],
            events=[first, last]), 'US')
""").run()
    assert not app.exception
    assert "같은 거래일의 앞선 관찰을 철회" in " ".join(c.value for c in app.caption)
    assert app.selectbox[2].options == ["선택", "AFTER · NASDAQ100"]
    app.selectbox[1].select_index(1).run()
    assert not app.exception
    assert any("먼저 확인" in markdown.value for markdown in app.markdown)
    assert all(box.label != "현재 게시 종목 상세" for box in app.selectbox)


@pytest.mark.parametrize("bad_payload", ["missing", "invalid-reference", "partial-A"])
def test_invalid_verified_bytes_cannot_displace_last_valid_observations(bad_payload):
    script = """
import gzip
import hashlib
import json
import streamlit as st
import market_intelligence_view as v
from unittest.mock import patch

def encode(value): return json.dumps(value).encode()
def sha(value): return hashlib.sha256(value).hexdigest()
commit = 'a' * 40
core = dict(run_id='sample')
source = dict(source_commit=commit, source_run_id='sample', source_manifest_hash=sha(encode(core)),
              available_at='2026-11-27T22:00:00Z')
stage = st.radio('Fixture', ['normal', 'invalid', 'unavailable', 'recovered'])
run = {'normal': 'b', 'invalid': 'c', 'unavailable': 'c', 'recovered': 'd'}[stage] * 32
day = '2026-11-30' if stage == 'recovered' else '2026-11-27'
coverage = [dict(market='US', session_date=day, input=0, quality='정상', evaluated=2)]
payload = dict(inputs=[source], coverage=coverage, events=[])
if stage == 'invalid':
    if BAD_PAYLOAD == 'missing':
        del payload['coverage']
    elif BAD_PAYLOAD == 'invalid-reference':
        coverage[0]['input'] = 1
    else:
        payload['events'] = [dict(market='US', session_date='2026-11-27', input=0, kind='A', theme='Theme', label='Sector',
            quality='정상', persistence='초기', transition='신규', state='진행', revision=1, condition=True,
            evidence=dict(risk_flags=[], now={}, one_session_change=dict(median_rs=3)), summary=['a', 'b', 'c', 'd'])]
raw = gzip.compress(encode(payload), mtime=0)
manifest = encode(dict(schema=1, rule='connections-v1', source=source, run_id=run,
                       events_bytes=len(raw), events_sha256=sha(raw)))
pointer = encode(dict(rule='connections-v1', run_id=run, manifest_sha256=sha(manifest)))
def cached(key, run, path, src):
    if path == 'latest/manifest.json': return encode(core)
    return None if stage == 'unavailable' else pointer
with patch.object(v, 'core_source', return_value=commit):
    v.panel(dict(mode='github', repo='fixture/' + BAD_PAYLOAD), core, 'US',
            lambda src, path: manifest if path.endswith('manifest.json') else raw, cached, [])
""".replace("BAD_PAYLOAD", repr(bad_payload))
    app = AppTest.from_string(script).run()
    assert not app.exception
    for stage in ("invalid", "unavailable"):
        app.radio[0].set_value(stage).run()
        assert not app.exception
        assert any("이전 정상 자료" in w.value for w in app.warning)
        assert any("거래일 2026-11-27" in c.value for c in app.caption)
    app.radio[0].set_value("recovered").run()
    assert not app.exception
    assert any("거래일 2026-11-30" in c.value for c in app.caption)


def test_empty_sectors_can_open_an_independent_market_observation(monkeypatch):
    monkeypatch.setenv("MARKET_INTELLIGENCE_ENABLED", "true")
    app = AppTest.from_string("""
import app
import market_intelligence_view as v
from unittest.mock import patch

def fixture_panel(src, core, market, *args, **kwargs):
    return v.render(dict(inputs=[dict(available_at='2026-11-27T22:00:00Z')], events=[], coverage=[
        dict(market='US', input=0, session_date=None, quality='미확인', evaluated=0, reason='트랙 거래일 불일치'),
    ]), market, current=False)

with patch.object(v, 'panel', side_effect=fixture_panel):
    app.tab_sectors(app.Bundle(man={}, summ={}))
""").run()
    assert not app.exception
    app.radio(key="sec_mk").set_value("US").run()
    assert any("트랙 거래일 불일치" in w.value for w in app.warning)
    assert any("섹터 데이터가 없습니다" in i.value for i in app.info)


def test_restored_manifest_does_not_reconnect_an_old_activity(monkeypatch):
    import market_intelligence_view as view

    core = dict(run_id="old")
    raw = json.dumps(core).encode()
    a, b, memo = (c * 40 for c in "abc")
    records = [dict(id=5, before="0" * 40, after=a, activity_type="push", timestamp="2026-11-27T22:00:00Z")]
    monkeypatch.setattr(view, "core_source", lambda *args: a)
    monkeypatch.setattr(view, "core_activity", lambda *args: records, raising=False)
    meta = dict(source_run_id="old", source_commit=a, source_manifest_commit=a, source_activity_id=5,
                available_at="2026-11-27T22:00:00Z", source_manifest_hash=hashlib.sha256(raw).hexdigest())
    src = dict(mode="github", branch="main")
    args = ("fixture", src, core, [], meta, lambda *_: raw)
    assert view._matches_core(*args)
    records.insert(0, dict(id=9, before=a, after=memo, activity_type="push", timestamp="2026-11-27T22:01:00Z"))
    assert view._matches_core(*args)
    records[:0] = [dict(id=11, before=b, after=a, activity_type="force_push", timestamp="2026-11-27T22:03:00Z"),
                   dict(id=10, before=memo, after=b, activity_type="push", timestamp="2026-11-27T22:02:00Z")]
    assert not view._matches_core(*args)
    restored = dict(meta, source_activity_id=11, available_at=records[0]["timestamp"])
    assert view._matches_core("fixture", src, core, [], restored, lambda *_: raw)


def test_feature_flag_preserves_sector_output_and_cache_avoids_repeat_reads(monkeypatch):
    monkeypatch.delenv("MARKET_INTELLIGENCE_ENABLED", raising=False)
    app = AppTest.from_string("""
import gzip
import hashlib
import json
from unittest.mock import patch

import pandas as pd
import streamlit as st
import app
from test_rotation_trails import fixture

def encode(data):
    return json.dumps(data).encode()

def sha(raw):
    return hashlib.sha256(raw).hexdigest()

sectors, history = fixture(5, 5)
core = dict(run_id='synthetic-off-on', d_str='2026-09-09')
commit, run = 'a' * 40, 'b' * 32
source = dict(source_commit='d' * 40, source_manifest_commit=commit, source_activity_id=8,
              source_run_id=core['run_id'], source_manifest_hash=sha(encode(core)),
              available_at='2026-09-09T08:00:00Z')
result = dict(inputs=[source], events=[], coverage=[dict(market='KR', session_date='2026-09-09', input=0,
                                                       quality='정상', evaluated=2)])
body = gzip.compress(encode(result), mtime=0)
manifest = encode(dict(schema=1, rule='connections-v1', run_id=run, source=source,
                       events_bytes=len(body), events_sha256=sha(body)))
root = f'market_intelligence/runs/{run}/'
files = {root+'manifest.json': manifest, root+'events.json.gz': body, 'latest/manifest.json': encode(core),
         'market_intelligence/latest.json': encode(dict(rule='connections-v1', run_id=run, manifest_sha256=sha(manifest)))}
src = dict(mode='github', repo='synthetic/off-on', root='synthetic', branch='main', token='fixture')

class Response:
    status_code = 200
    def __init__(self, content): self.content = content
    def json(self): return json.loads(self.content)
    def raise_for_status(self): pass

reads = []
def download(url, **kwargs):
    if url.endswith('/activity'):
        raw = encode([dict(id=8, after=source['source_commit'], before='0'*40,
                           activity_type='push', timestamp=source['available_at'])])
    elif url.endswith('/commits'):
        raw = encode([dict(sha=commit)])
    else:
        path = url.split('/contents/synthetic/', 1)[1]
        if path == 'latest/manifest.json':
            assert kwargs['params']['ref'] == commit
        raw = files[path]
    reads.append(len(raw))
    return Response(raw)

candidate = pd.DataFrame([dict(ticker='SYN', raw_stop_dist_pct=-.1, portfolio_alloc_pct=3., is_actionable=True)])
ledger = pd.DataFrame([dict(ticker='SYN', first_seen='2026-09-09')])
outcomes = pd.DataFrame([dict(ticker='SYN', ret_5d=1., ret_10d=2., ret_20d=3.)])
registry = dict(version='synthetic-fixed')
bundle = app.Bundle(man=core, summ={}, sectors=sectors, cand=candidate.copy(), ledger=ledger.copy(),
                    outcomes=outcomes.copy(), exit_experiments=registry.copy(),
                    h_sector=history.drop(columns='_key').assign(market='KR', level='sector'))
with patch.object(app, 'get_source', return_value=src), patch.object(app.requests, 'get', side_effect=download):
    app.tab_sectors(bundle)
pd.testing.assert_frame_equal(bundle.cand, candidate)
pd.testing.assert_frame_equal(bundle.ledger, ledger)
pd.testing.assert_frame_equal(bundle.outcomes, outcomes)
assert bundle.exit_experiments == registry
st.text(json.dumps(dict(requests=len(reads), response_body_bytes=sum(reads))))
""", default_timeout=60).run()
    assert not app.exception
    assert not any("시장 신호 연결" in caption.value for caption in app.caption)
    assert json.loads(app.text[-1].value)["requests"] == 0
    before = [json.loads(chart.proto.spec) for chart in app.get("plotly_chart")]

    monkeypatch.setenv("MARKET_INTELLIGENCE_ENABLED", "true")
    app.run()
    assert not app.exception
    assert any("시장 신호 연결" in markdown.value for markdown in app.markdown)
    assert not any("이전 정상 자료" in warning.value for warning in app.warning)
    assert any("이 판본 화면 로드" in caption.value for caption in app.caption)
    cold = json.loads(app.text[-1].value)
    assert cold["requests"] == 6 and cold["response_body_bytes"] > 0
    assert [json.loads(chart.proto.spec) for chart in app.get("plotly_chart")] == before
    app.run()
    assert not app.exception
    warm = json.loads(app.text[-1].value)
    assert warm["requests"] == 1 and 0 < warm["response_body_bytes"] < cold["response_body_bytes"]
