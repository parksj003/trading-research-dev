"""Synthetic observations only. The live cohort path never imports this module."""

from dataclasses import replace
from datetime import timedelta, timezone
from pathlib import Path

import pytest

from watchlist.portfolio_cohorts import session_details
from watchlist.price_revision_review import Observation, Scope, review

DAY = "2026-10-30"
KR = Scope("KR", "KRX", "SYN", DAY)
SECOND = timedelta(seconds=1)
CUT = session_details("KR", DAY)[1].to_pydatetime()
A = Observation(
    KR,
    "a",
    None,
    CUT - 5 * SECOND,
    CUT - 4 * SECOND,
    CUT - 3 * SECOND,
    "fixture",
    "adjusted",
    "regular",
    "v1",
    "a" * 64,
    "b" * 64,
    "c" * 64,
    "100",
    "110",
    "90",
    "100",
    "1000",
)
B = replace(
    A,
    event_id="b",
    parent="a",
    received=CUT - 2 * SECOND,
    verified=CUT - SECOND,
    recorded=CUT - SECOND,
)


def check(*events, **kwargs):
    return review(events, scope=KR, cutoff=CUT, as_of=CUT + 10 * SECOND, **kwargs)


@pytest.mark.parametrize("market", ["KR", "US"])
def test_boundary(market):
    cut = session_details(market, DAY)[1].to_pydatetime()
    scope = Scope(market, "KRX" if market == "KR" else "NYSE", "SYN", DAY)
    for offset in [-1, 0, 1]:
        t = cut + offset * SECOND
        e = replace(A, scope=scope, received=t, verified=t, recorded=t)
        result = review([e], scope=scope, cutoff=cut, as_of=cut + SECOND)
        assert result.status == ("consistent" if offset < 0 else "hold")


def test_replay():
    base = check(A, B)
    assert base.status == "consistent" and base.ids == ("a", "b")
    assert base.restore == "unverified"
    local = B.verified.astimezone(timezone(timedelta(hours=9)))
    assert check(replace(B, close="100.00", verified=local), A, A) == base
    assert check(A, B, A) == base
    assert check(A).history_hash != base.history_hash


def test_late_and_followup():
    base = check(A)
    late = check(A, replace(B, recorded=CUT + SECOND))
    assert late.decision_hash == base.decision_hash
    assert late.status == "hold" and "late_discovery" in late.reasons
    for offset in [0, 1]:
        post = replace(
            B, verified=CUT + offset * SECOND, recorded=CUT + SECOND, close="101"
        )
        result = check(A, post)
        assert result.decision_hash == base.decision_hash
        assert result.history_hash != base.history_hash
        assert result.status == "consistent" and "close" in result.followup
        assert check(A, replace(post, recorded=CUT + 11 * SECOND)) == base
        conflict = check(A, replace(post, event_id="a"))
        assert "conflict" in conflict.followup
        assert conflict.decision_hash == base.decision_hash


@pytest.mark.parametrize(
    "changes,reason",
    [
        (dict(close="100.001"), "close"),
        (dict(volume=1001), "volume"),
        (dict(open="99"), "open"),
        (dict(raw_hash="e" * 64), "raw_hash"),
        (dict(split_hash="e" * 64), "split_hash"),
        (dict(halt_hash="e" * 64), "halt_hash"),
        (dict(normalizer="v2"), "normalizer"),
        (dict(provider="other", parent=None), "separate_sources"),
        (dict(basis="raw", parent=None), "separate_sources"),
        (dict(session_type="extended", parent=None), "separate_sources"),
        (dict(parent="missing"), "lineage"),
        (dict(parent="b"), "lineage"),
        (dict(event_id="a"), "conflict"),
        (dict(received=A.received, verified=A.verified), "tie"),
    ],
)
def test_hold(changes, reason):
    r = check(A, replace(B, **changes))
    assert r.status == "hold" and reason in r.reasons


def test_chain():
    middle = replace(
        B,
        close="101",
        volume="999",
        received=A.received,
        verified=A.verified + SECOND,
        recorded=A.recorded,
    )
    end = replace(B, event_id="c", parent="b")
    r = check(end, A, middle)
    assert {"close", "volume"} <= set(r.reasons)
    assert r.ids == ("a", "b", "c")
    assert "lineage" in check(A, middle, replace(end, parent="a")).reasons
    assert "lineage" in check(replace(A, parent="b"), B).reasons


@pytest.mark.parametrize(
    "changes",
    [
        dict(received=CUT),
        dict(verified=CUT),
        dict(recorded=CUT.replace(tzinfo=None)),
        dict(scope=replace(KR, market="US")),
        dict(scope=replace(KR, session="2026-10-29")),
        dict(close="NaN"),
        dict(high="Inf"),
        dict(low="-1"),
        dict(high="99"),
        dict(volume=0),
        dict(volume=True),
        dict(split_hash=""),
        dict(halt_hash=None),
        dict(raw_hash="x" * 64),
        dict(close=100.01),
    ],
)
def test_invalid(changes):
    with pytest.raises(ValueError):
        check(replace(A, **changes))


def test_checkpoint():
    root = check(A, B).history_hash
    assert check(A, B, checkpoint=root).restore == "matched"
    for events in [(), (A,), (A, replace(B, volume=2))]:
        result = check(*events, checkpoint=root)
        assert result.restore == "mismatch" and result.status == "hold"
    assert (
        review([A, B], scope=KR, cutoff=CUT, as_of=CUT, checkpoint=root).restore
        == "mismatch"
    )


def test_bar_and_isolation():
    with pytest.raises(ValueError):
        check(A, closed_at=CUT)
    assert check(A, closed_at=CUT - timedelta(days=2, hours=18)).status == "consistent"
    folder = Path(__file__).parents[1] / "watchlist"
    for path in folder.glob("*.py"):
        if path.stem != "price_revision_review":
            assert "price_revision_review" not in path.read_text(encoding="utf-8")


def test_same_field_changed_again_after_cutoff():
    pre = replace(B, close=101)
    post = replace(B, event_id="c", parent="b", verified=CUT, recorded=CUT)
    r = check(A, pre, post)
    assert "close" in r.reasons and "close" in r.followup


def test_checkpoint_binds_decision_time():
    late = replace(B, recorded=CUT + SECOND)
    frozen = check(A, late)
    moved = check(A, late, decided_at=CUT + SECOND, checkpoint=frozen.history_hash)
    assert moved.restore == "mismatch"


def test_post_cutoff_invalid_record_preserves_decision():
    bad = replace(B, verified=CUT, recorded=CUT, raw_hash="")
    result = check(A, bad)
    assert result.decision_hash == check(A).decision_hash
    assert "invalid_record" in result.followup


def test_submicrosecond_input_cannot_match_another_checkpoint():
    import pandas as pd

    root = check(A).history_hash
    fine = pd.Timestamp(A.verified) + pd.Timedelta(1, unit="ns")
    with pytest.raises(ValueError):
        check(replace(A, verified=fine), checkpoint=root)
    with pytest.raises(ValueError):
        check(A, decided_at=pd.Timestamp(CUT) + pd.Timedelta(1, unit="ns"))
    assert check(replace(A, verified=pd.Timestamp(A.verified))) == check(A)


def test_unpaired_surrogates_cannot_alias_unicode_identifier():
    pair = chr(0xD83D) + chr(0xDCA1)
    root = check(replace(A, event_id=chr(0x1F4A1))).history_hash
    with pytest.raises(ValueError):
        check(replace(A, event_id=pair), checkpoint=root)


def test_checkpoint_detects_timestamp_change():
    root = check(A).history_hash
    changed = replace(A, verified=A.verified + timedelta(microseconds=1))
    assert check(changed, checkpoint=root).restore == "mismatch"


@pytest.mark.parametrize("session", ["2030-01-02", "2026-11-03"])
def test_future_session(session):
    future = replace(KR, session=session)
    with pytest.raises(ValueError):
        review([replace(A, scope=future)], scope=future, cutoff=CUT, as_of=CUT)


def test_wrong_session_close_and_early_observation():
    with pytest.raises(ValueError):
        check(A, closed_at=A.received - SECOND)
    with pytest.raises(ValueError):
        check(replace(A, received=CUT - timedelta(days=5)))


def test_session_date_uses_market_local_time():
    from datetime import datetime

    us = Scope("US", "NYSE", "SYN", DAY)
    # Early UTC Saturday is still the Friday trading date in New York.
    close = datetime.fromisoformat("2026-10-31T00:01:00+00:00")
    e = replace(A, scope=us)
    assert (
        review([e], scope=us, cutoff=CUT, as_of=CUT, closed_at=close).status
        == "consistent"
    )
    with pytest.raises(ValueError):
        check(A, closed_at=close)


@pytest.mark.parametrize(
    "changes",
    [
        dict(raw_hash=""),
        dict(scope=replace(KR, symbol="OTHER")),
        dict(received=CUT + SECOND),
    ],
)
def test_invalid_followup_quarantined(changes):
    bad = replace(B, verified=CUT, recorded=CUT + SECOND, **changes)
    r = check(A, bad)
    assert r.status == "hold" and "invalid_record" in r.reasons
    assert r.history_hash is None and r.decision_hash == check(A).decision_hash


def test_incomplete_late_discovery():
    bad = replace(B, recorded=CUT + SECOND, halt_hash="")
    r = check(A, bad)
    assert r.status == "hold" and "late_discovery" in r.reasons
    assert r.history_hash is None and r.decision_hash == check(A).decision_hash


def test_trace_late_and_reverted_value():
    late = replace(B, recorded=CUT + SECOND, volume=1001)
    post = replace(B, event_id="c", parent="b", verified=CUT, recorded=CUT + 2 * SECOND)
    r = check(post, late, A)
    assert r.ids == ("a",)
    assert r.late_ids == ("b",) and r.followup_ids == ("c",)
    assert r.changes == (("a", "b", ("volume",)), ("b", "c", ("volume",)))


def test_post_cutoff_conflict_holds_review():
    conflict = replace(B, event_id="a", verified=CUT, recorded=CUT)
    r = check(A, conflict)
    assert "conflict" in r.followup and r.status == "hold"
    assert r.decision_hash == check(A).decision_hash
