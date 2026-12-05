import gzip
import hashlib
import json

import pytest
from streamlit.testing.v1 import AppTest

from market_intelligence_view import load_run


def test_verified_reader_and_cached_reads():
    sha = lambda b: hashlib.sha256(b).hexdigest()
    run = "a" * 32
    source = {"source_commit": "b" * 40}
    payload = {"inputs": [source]}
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
