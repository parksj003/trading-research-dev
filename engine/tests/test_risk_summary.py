"""Synthetic positions and local delivery doubles only."""
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

import collector_github_actions as c

NOW = datetime(2026, 12, 20, 23, 55, tzinfo=c.KST)


def row(code="SYN", price=90, cost=100, account="private-A", name="A & <B>", market="KR"):
    return dict(account=account, code=code, name=name, currency="KRW" if market == "KR" else "USD",
                market=market, qty=1, value=price, cost=cost, pnl=price-cost)


@pytest.fixture
def messages(tmp_path, monkeypatch):
    for k in ("TG_CHAT_ID", "TG_BOT_TOKEN", "NH_APP_KEY", "NH_APP_SECRET", "ACCOUNTS"):
        monkeypatch.setattr(c, k, "mock")
    monkeypatch.setattr(c, "CACHE_DIR", str(tmp_path))
    monkeypatch.setitem(c.LIMITS, "risk_alerts", True)
    monkeypatch.setitem(c.LIMITS, "max_heat_pct", 100)
    result = []
    monkeypatch.setattr(c, "send_telegram_message", lambda text: result.append(text) or True)
    return result


def check(rows, trail=True, now=NOW, errs=None):
    tech = {(r["market"], r["code"]): dict(vs50="", as_of="2026-12-17",
            trail=dict(rule="ma50", broken=True, below=3)) for r in rows} if trail else {}
    c.risk_check(None, now, dict(rows=rows, errs=errs or [], levels={}, tech=tech))


def test_combined_same_day_and_rollover(messages):
    check([row()])
    assert len(messages) == 1
    body = messages[0]
    assert "A &amp; &lt;B&gt;" in body and "계좌 합산" in body
    assert body.index("손절가 이탈") < body.index("트레일링 이탈")
    assert "2026-12-17" in body and "미확인" in body and "private-A" not in body
    assert body.count("평단") == 1 and "-10.0%" in body and "-1.2R" in body
    assert len(c._read_cache("alerts_v1")) == 2
    check([row()])
    assert len(messages) == 1
    check([row()], now=NOW+timedelta(minutes=10))
    assert len(messages) == 2


def test_aggregate_and_new_reason(messages):
    check([row(), row(cost=60, account="private-B")])
    assert "평단 80" in messages[0] and "손절가 이탈" not in messages[0]
    assert "private-" not in messages[0]
    check([row("X")], False)
    check([row("X")])
    assert "트레일링 이탈" in messages[-1] and "손절가 이탈" not in messages[-1]
    check([row("X", cost=101)], False)
    assert len(messages) == 4


def test_missing_credentials_and_partial_data(messages, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(c, "TG_BOT_TOKEN", None)
        check([row()])
    check([row()], errs=["failed"])
    assert not messages and not c._read_cache("alerts_v1")
    check([row()])
    assert len(messages) == 1


def test_markets_separate_and_rate_lookup_once(messages, monkeypatch):
    calls = []
    monkeypatch.setattr(c, "fetch_yf_history", lambda *a, **kw: (calls.append(a), [1300], [], 0))
    check([row(), row(market="US")])
    assert len(calls) == 1 and len(c._read_cache("alerts_v1")) == 4
    assert "KR/KRW" in messages[0] and "US/USD" in messages[0]


def test_invalid_price_blocks_partial_heat_not_other_rows(messages, monkeypatch):
    monkeypatch.setitem(c.LIMITS, "max_heat_pct", 0)
    check([row("ZERO", price=0), row("AVG", cost=0, price=200), row("VALID")])
    assert len(messages) == 1 and "VALID" in messages[0] and "AVG" in messages[0]
    assert "수익률 미확인" in messages[0] and "히트" not in messages[0]


def test_batch_retry_and_heat(messages, monkeypatch):
    rows = [row(f"X{i:03}") for i in range(100)] + [row("SAFE", price=110)]
    monkeypatch.setitem(c.LIMITS, "max_heat_pct", 0)
    def sender(text):
        messages.append(text)
        return len(messages) != 2
    monkeypatch.setattr(c, "send_telegram_message", sender)
    check(rows)
    assert 3 < len(messages) < 100 and "히트" in messages[-1]
    assert all(len(m.encode("utf-16-le")) <= 8000 for m in messages)
    assert all(sum(f"X{i:03}" in m for m in messages) == 1 for i in range(100))
    failed = messages[1]
    messages.clear()
    check(rows)
    assert all(("X%03d" % i in failed) == ("X%03d" % i in "".join(messages)) for i in range(100))
    assert "히트" not in "".join(messages)
    assert len(c._read_cache("alerts_v1")) == 202


def test_html_fallback_long_name(tmp_path, monkeypatch):
    messages = []
    def post(url, json, timeout):
        messages.append(json)
        return SimpleNamespace(status_code=400 if "parse_mode" in json else 200, text="parse")
    monkeypatch.setattr(c.HTTP, "post", post)
    for k in ("TG_CHAT_ID", "TG_BOT_TOKEN", "NH_APP_KEY", "NH_APP_SECRET", "ACCOUNTS"):
        monkeypatch.setattr(c, k, "mock")
    monkeypatch.setattr(c, "CACHE_DIR", str(tmp_path))
    check([row("X<&>", name="😀&"*5000)])
    assert len(messages) == 2 and "X<&>" in messages[1]["text"]
    for m in messages:
        assert len(m["text"].encode("utf-16-le")) <= 8000
        assert "평단" in m["text"] and "트레일링 이탈" in m["text"]


def test_priority_and_signal_equivalence(messages):
    rows = [row("TRAIL", 102), row("NEAR", 93), row("STOP")]
    check(rows)
    body, = messages
    assert body.index("STOP") < body.index("NEAR") < body.index("TRAIL")
    expected = []
    for item in c.aggregate_holdings(rows):
        risk = c.holding_risk(item)
        info = dict(vs50="(아래)", trail=dict(rule="ma50", broken=True, below=3))
        expected.extend(text for kind, text in c.holding_flags(item, info, risk) if kind in c.RISK_TITLE)
    assert len(expected) == len(c._read_cache("alerts_v1")) == 5
    for text in set(expected):
        assert body.count(text) == expected.count(text)


def test_bad_cache_and_write_error_preserve_previous_file(messages, tmp_path, monkeypatch, caplog):
    path = tmp_path / "alerts_v1.json"
    path.write_text("{")
    check([row()])
    saved = path.read_bytes()
    assert len(c._read_cache("alerts_v1")) == 2

    def fail(*args):
        raise OSError("write error")
    with monkeypatch.context() as m:
        m.setattr(c.os, "replace", fail)
        check([row("X")])
    assert path.read_bytes() == saved and "저장 실패" in caplog.text
    check([row(), row("X")])
    assert len(messages) == 3 and "SYN" not in messages[-1]


def test_bad_trend_does_not_suppress_stop(messages):
    ctx = dict(rows=[row()], errs=[], levels={}, tech={("KR", "SYN"): {"trail": {"broken": True}}})
    c.risk_check(None, NOW, ctx)
    assert "손절가 이탈" in messages[0] and "트레일링" not in messages[0]


def test_utc_input_uses_korean_day(messages):
    check([row()], now=NOW.astimezone(c.timezone.utc))
    check([row()], now=(NOW+timedelta(minutes=10)).astimezone(c.timezone.utc))
    assert len(messages) == 2 and "2026-12-21 00:05 KST" in messages[-1]


def test_disabled_and_card_only(messages, monkeypatch):
    monkeypatch.setitem(c.LIMITS, "risk_alerts", False)
    check([row()])
    monkeypatch.setitem(c.LIMITS, "risk_alerts", True)
    ctx = dict(rows=[row(price=102)], errs=[], levels={}, tech={("KR", "SYN"): {"vs50": "(아래)"}})
    c.risk_check(None, NOW, ctx)
    assert not messages and not c._read_cache("alerts_v1")


def test_legacy_key_only_suppresses_unambiguous_code(messages, monkeypatch):
    c._write_cache("alerts_v1", {"risk_breach_SYN_20261220_92.0": "2026-12-20"})
    check([row()])
    assert "트레일링 이탈" in messages[0] and "손절가 이탈" not in messages[0]
    monkeypatch.setattr(c, "fetch_yf_history", lambda *a, **kw: ([], [1300], [], 0))
    check([row(), row(market="US")], False)
    assert "KR/KRW" in messages[1] and "US/USD" in messages[1]


def test_oversized_source_fields_keep_reasons(messages):
    code = "SYN" + "&"*6000
    info = dict(as_of="1"*5000, trail=dict(rule="ma50", broken=True, below=3))
    ctx = dict(rows=[row(code)], errs=[], levels={}, tech={("KR", code): info})
    c.risk_check(None, NOW, ctx)
    body, = messages
    assert "SYN" in body and "손절가 이탈" in body and "트레일링 이탈" in body
    assert "일봉 미확인" in body and len(body.encode("utf-16-le")) <= 8000
    assert len(c._read_cache("alerts_v1")) == 2
