"""Pure review of synthetic observations for one listing and session.

A consistent result says nothing about authenticity or trading eligibility.
Callers supply the signal cutoff from session_details. For entry/holding bars
supply a separate evaluation cutoff and the actual session close (closed_at).
"""

from collections import defaultdict
from dataclasses import dataclass, fields, replace
from datetime import date, datetime, timezone
from decimal import Decimal
from hashlib import sha256
import json
import re
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class Scope:
    market: str
    exchange: str
    symbol: str
    session: str


@dataclass(frozen=True)
class Observation:
    scope: Scope
    event_id: str
    parent: str | None
    received: datetime
    verified: datetime
    recorded: datetime
    provider: str
    basis: str
    session_type: str
    normalizer: str
    raw_hash: str
    split_hash: str
    halt_hash: str
    open: str | int
    high: str | int
    low: str | int
    close: str | int
    volume: str | int


@dataclass(frozen=True)
class Review:
    status: str
    reasons: tuple[str, ...]
    ids: tuple[str, ...]
    decision_hash: str
    history_hash: str | None
    restore: str
    followup: tuple[str, ...]
    late_ids: tuple[str, ...]
    followup_ids: tuple[str, ...]
    changes: tuple[tuple[str, str, tuple[str, ...]], ...]


_PRICES = ("open", "high", "low", "close", "volume")
_PROOFS = ("raw_hash", "split_hash", "halt_hash")


def _utc(value):
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("aware timestamp required")
    # Hash and compare at exactly the same precision, including Timestamp inputs.
    if getattr(value, "nanosecond", 0):
        raise ValueError("sub-microsecond precision is unsupported")
    return datetime.fromisoformat(value.astimezone(timezone.utc).isoformat())


def _text(value):
    if not isinstance(value, str) or not value or value.strip() != value:
        raise ValueError("missing or ambiguous identifier")
    value.encode("utf-8", errors="strict")


def _number(value):
    # Avoid binary floats, context-dependent rounding and unbounded exponents.
    if type(value) not in (str, int) or not re.fullmatch(
        r"[0-9]{1,40}(?:\.[0-9]{1,40})?", str(value)
    ):
        raise ValueError("invalid decimal")
    whole, _, fraction = str(value).partition(".")
    canonical = (whole.lstrip("0") or "0") + "." + fraction.rstrip("0")
    return canonical.rstrip(".")


def _normalize(event, scope, closed_at, zone):
    if event.scope != scope:
        raise ValueError("mixed scopes")
    for name in ("event_id", "provider", "basis", "session_type", "normalizer"):
        _text(getattr(event, name))
    if event.parent is not None:
        _text(event.parent)
    for name in _PROOFS:
        proof = getattr(event, name)
        if not isinstance(proof, str) or not re.fullmatch("[0-9a-f]{64}", proof):
            raise ValueError("missing or invalid evidence")
    received, verified, recorded = map(
        _utc, (event.received, event.verified, event.recorded)
    )
    if received.astimezone(zone).date().isoformat() < scope.session:
        raise ValueError("observation precedes session")
    if not received <= verified <= recorded or (closed_at and received <= closed_at):
        raise ValueError("inconsistent observation times")
    values = {name: _number(getattr(event, name)) for name in _PRICES}
    o, h, l, c, v = map(Decimal, values.values())
    if not (0 < l <= min(o, c) <= max(o, c) <= h and v > 0):
        raise ValueError("invalid or unverified OHLCV")
    return replace(
        event, received=received, verified=verified, recorded=recorded, **values
    )


def _snapshot(scope, cutoff, closed_at, decided_at, through, events):
    # Scope and temporal bounds are part of the external checkpoint contract.
    rows = [
        {f.name: getattr(e, f.name) for f in fields(e) if f.name != "scope"}
        for e in events
    ]
    payload = dict(
        version=1,
        scope=vars(scope),
        cutoff=cutoff,
        closed_at=closed_at,
        decided_at=decided_at,
        through=through,
        observations=rows,
    )
    data = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), default=datetime.isoformat
    )
    return sha256(data.encode()).hexdigest()


def _inspect(events, cutoff):
    timely, followup, changes = set(), set(), []
    streams = defaultdict(list)
    seen = set()
    for event in events:
        reasons = timely if event.verified < cutoff else followup
        if event.event_id in seen:
            reasons.add("conflict")
        seen.add(event.event_id)
        key = event.provider, event.basis, event.session_type
        if streams and key not in streams:
            reasons.add("separate_sources")
        streams[key].append(event)
    for chain in streams.values():
        if chain[0].parent is not None:
            reasons = timely if chain[0].verified < cutoff else followup
            reasons.add("lineage")
        for old, new in zip(chain, chain[1:]):
            reasons = timely if new.verified < cutoff else followup
            if new.verified == old.verified:
                reasons.add("tie")
            if new.parent != old.event_id:
                reasons.add("lineage")
            changed = tuple(
                name
                for name in (*_PRICES, *_PROOFS, "normalizer")
                if getattr(old, name) != getattr(new, name)
            )
            if changed:
                changes.append((old.event_id, new.event_id, changed))
                reasons.update(changed)
    return timely, followup, tuple(changes)


def review(
    events, *, scope, cutoff, as_of, decided_at=None, checkpoint=None, closed_at=None
):
    """Review a frozen decision and separately diagnose later observations.

    The checkpoint must come from an independently retained history_hash for
    exactly this review window. Missing checkpoints leave recovery unverified.
    Invalid input raises ValueError. Zero volume cannot establish a halt.
    """
    if (
        scope.market not in ("KR", "US")
        or date.fromisoformat(scope.session).isoformat() != scope.session
    ):
        raise ValueError("invalid scope")
    _text(scope.exchange)
    _text(scope.symbol)
    cutoff, as_of = map(_utc, (cutoff, as_of))
    decided_at = cutoff if decided_at is None else _utc(decided_at)
    closed_at = None if closed_at is None else _utc(closed_at)
    if not cutoff <= decided_at <= as_of or (closed_at and closed_at >= cutoff):
        raise ValueError("invalid review window")

    zone = ZoneInfo("Asia/Seoul" if scope.market == "KR" else "America/New_York")
    if cutoff.astimezone(zone).date().isoformat() < scope.session:
        raise ValueError("future session")
    if closed_at and closed_at.astimezone(zone).date().isoformat() != scope.session:
        raise ValueError("wrong session close date")

    visible = set()
    invalid_late = False
    invalid_followup = False
    for event in events:
        if _utc(event.recorded) > as_of:
            continue
        try:
            visible.add(_normalize(event, scope, closed_at, zone))
        except ValueError:
            # Never certify a backup that omitted malformed follow-up evidence.
            if _utc(event.verified) < cutoff:
                if _utc(event.recorded) <= decided_at:
                    raise
                invalid_late = True
            else:
                if _utc(event.recorded) < cutoff:
                    raise
                invalid_followup = True
    # Deterministic order even for quarantined, conflicting copies of an ID.
    ordered = sorted(visible, key=lambda e: (e.verified, e.event_id, repr(e)))
    timely = [e for e in ordered if e.verified < cutoff]
    frozen = [e for e in timely if e.recorded <= decided_at]
    decision = _snapshot(scope, cutoff, closed_at, decided_at, decided_at, frozen)
    history = (
        None
        if invalid_followup or invalid_late
        else _snapshot(scope, cutoff, closed_at, decided_at, as_of, ordered)
    )
    reasons, followup, changes = _inspect(ordered, cutoff)
    if invalid_late or invalid_followup:
        reasons.add("invalid_record")
    reasons.update(followup & {"lineage", "conflict", "tie", "separate_sources"})
    if not frozen:
        reasons.add("no_timely_input")
    if invalid_late or len(timely) != len(frozen):
        reasons.add("late_discovery")
    restore = "unverified"
    if checkpoint is not None:
        restore = "matched" if checkpoint == history else "mismatch"
        if restore == "mismatch":
            reasons.add("checkpoint_mismatch")
    if invalid_followup:
        followup.add("invalid_record")
    return Review(
        "hold" if reasons else "consistent",
        tuple(sorted(reasons)),
        tuple(e.event_id for e in frozen),
        decision,
        history,
        restore,
        tuple(sorted(followup)),
        tuple(e.event_id for e in timely if e.recorded > decided_at),
        tuple(e.event_id for e in ordered if e.verified >= cutoff),
        changes,
    )
