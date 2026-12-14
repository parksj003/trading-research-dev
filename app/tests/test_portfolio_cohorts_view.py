import copy
import hashlib
import json
from pathlib import Path

import pytest

from portfolio_cohorts_view import COMPLETE, compare, decode

FIXTURE = Path(__file__).parent / "fixtures" / "portfolio_cohorts_synthetic.json"
EMPTY_METRICS = {"positions": 0, "exposure_pct": 0, "cash_pct": 100,
                 "risk_pct": 0, "risk_use_pct": None, "sector_max_pct": 0,
                 "theme_max_pct": 0, "top3_pct_invested": None}


def decode_body(body):
    canonical = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    envelope = {"body": body, "sha256": hashlib.sha256(canonical).hexdigest()}
    return decode(json.dumps(envelope).encode(), body["contract_hash"])


def test_paired_and_strategy_counts_use_distinct_denominators():
    fixture = Path(__file__).parent / "fixtures" / "portfolio_cohorts_synthetic.json"
    envelope = json.loads(fixture.read_bytes())
    body = envelope["body"]
    first = body["cohorts"]["US/2026-10-30"]
    second = copy.deepcopy(first)
    second["session"] = "2026-11-02"
    for row in first["rows"]:
        if row["strategy"] == "equal10":
            row["return_pct"] = first["rows"][0]["return_pct"] + 1
    second["rows"][3].update(status="withheld", return_pct=None, costs_pct=None, filled=None,
                              reasons=["PRICE_MISSING"])
    body["cohorts"]["US/2026-11-02"] = second
    canonical = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    envelope["sha256"] = hashlib.sha256(canonical).hexdigest()

    entries = decode(json.dumps(envelope).encode(), body["contract_hash"])
    rows, count, delta = compare(entries, 10)
    assert count == 1 and delta == 1
    assert [row["전략별 완료"] for row in rows] == [2, 1]
    assert [row["공통 완료"] for row in rows] == [1, 1]
    assert rows[1]["보류"] == 1
    assert "no_candidate" in COMPLETE and "unfilled" in COMPLETE


@pytest.mark.parametrize(("field", "value"), (
    ("positions", -1), ("positions", -0.25), ("positions", 0.25), ("positions", True),
    ("positions", None), ("positions", 2.0), ("positions", 50),
    pytest.param("positions", 10**500, id="position-overflow"),
    ("exposure_pct", -1), ("exposure_pct", 100), ("exposure_pct", None),
    ("risk_pct", -1), ("risk_pct", None), ("risk_use_pct", -1), ("risk_use_pct", 101),
    ("cash_pct", -1), ("cash_pct", 101), ("cash_pct", "80"),
    ("top3_pct_invested", 101), ("top3_pct_invested", None),
    ("sector_max_pct", 25), ("theme_max_pct", -1),
    ("risk_pct", float("nan")), ("risk_pct", float("inf")),
    pytest.param("risk_pct", 10**500, id="risk-overflow"),
))
def test_invalid_metrics_are_rejected_with_a_matching_checksum(field, value):
    body = json.loads(FIXTURE.read_bytes())["body"]
    body["cohorts"]["US/2026-10-30"]["rows"][2]["filled"][field] = value
    with pytest.raises(ValueError):
        decode_body(body)


@pytest.mark.parametrize(("change", "value"), (
    ("costs_pct", -0.001), ("costs_pct", None), ("return_pct", True),
    pytest.param("return_pct", 10**500, id="return-overflow"), ("return_pct", None), ("status", "withheld"),
    ("status", "pending"), ("nonfills", -1), ("nonfills", False), ("nonfills", 50),
))
def test_invalid_scores_are_rejected_before_pairing(change, value):
    body = json.loads(FIXTURE.read_bytes())["body"]
    body["cohorts"]["US/2026-10-30"]["rows"][2][change] = value
    with pytest.raises(ValueError):
        decode_body(body)


@pytest.mark.parametrize(("field", "value"), (
    ("evaluation_hash", "q" * 64), ("input_hash", "a" * 63), ("input_hash", None),
    ("evaluated_at", "2026-11-30"), ("evaluated_at", "2026-11-30T21:00:00"),
    ("evaluated_at", "2026-11-31T21:00:00+00:00"),
    ("evaluated_at", "2026-10-29T21:00:00+00:00"), ("evaluated_at", 1),
))
def test_invalid_engine_identity_or_clock_is_rejected(field, value):
    body = json.loads(FIXTURE.read_bytes())["body"]
    body["cohorts"]["US/2026-10-30"][field] = value
    with pytest.raises(ValueError):
        decode_body(body)


@pytest.mark.parametrize("problem", ("missing_metric", "duplicate_pair", "missing_pair", "wrong_market"))
def test_structural_errors_are_rejected_with_a_matching_checksum(problem):
    body = json.loads(FIXTURE.read_bytes())["body"]
    entry = body["cohorts"]["US/2026-10-30"]
    if problem == "missing_metric":
        del entry["rows"][2]["planned"]["positions"]
    elif problem == "duplicate_pair":
        entry["rows"][3]["strategy"] = entry["rows"][2]["strategy"]
    elif problem == "missing_pair":
        entry["rows"].pop()
    else:
        entry["market"] = "KR"
    with pytest.raises(ValueError):
        decode_body(body)


@pytest.mark.parametrize("status", ("no_candidate", "unfilled", "pending", "withheld", "complete"))
def test_valid_engine_status_boundaries_are_preserved(status):
    body = json.loads(FIXTURE.read_bytes())["body"]
    entry = body["cohorts"]["US/2026-10-30"]
    for row in entry["rows"]:
        row["status"] = status
        if status in ("no_candidate", "complete"):
            row["planned"] = EMPTY_METRICS.copy()
        if status in COMPLETE:
            row.update(filled=EMPTY_METRICS.copy(), return_pct=0.0, costs_pct=0.0)
            if status == "unfilled":
                row["nonfills"] = row["planned"]["positions"]
                row["filled"]["risk_use_pct"] = 0
        else:
            row.update(filled=None, return_pct=None, costs_pct=None)
    entries = decode_body(body)
    _, count, delta = compare(entries, 10)
    assert (count, delta) == ((1, 0) if status in COMPLETE else (0, None))


@pytest.mark.parametrize("status", ("no_candidate", "unfilled"))
@pytest.mark.parametrize("nonzero", ("return_pct", "costs_pct", "filled_positions"))
def test_non_execution_cannot_carry_realized_scores(status, nonzero):
    body = json.loads(FIXTURE.read_bytes())["body"]
    row = body["cohorts"]["US/2026-10-30"]["rows"][2]
    row.update(status=status, filled=EMPTY_METRICS.copy(), return_pct=0.0, costs_pct=0.0)
    if status == "no_candidate":
        row["planned"] = EMPTY_METRICS.copy()
    else:
        row["nonfills"] = row["planned"]["positions"]
    if nonzero == "filled_positions":
        row["filled"]["positions"] = 1
    else:
        row[nonzero] = 0.25
    with pytest.raises(ValueError):
        decode_body(body)


def test_rounding_edges_and_finite_returns_remain_valid():
    body = json.loads(FIXTURE.read_bytes())["body"]
    entry = body["cohorts"]["US/2026-10-30"]
    entry["evaluated_at"] = "2026-11-30T21:00:00.123456789+00:00"
    row = entry["rows"][2]
    row["return_pct"] = 1e300
    row["filled"].update(risk_use_pct=100 + 1e-9, top3_pct_invested=100 + 1e-9,
                         sector_max_pct=row["filled"]["exposure_pct"] + 1e-9)
    assert decode_body(body)[0]["rows"][2]["return_pct"] == 1e300


def test_duplicate_market_session_json_key_is_rejected():
    envelope = json.loads(FIXTURE.read_bytes())
    body = envelope["body"]
    key = "US/2026-10-30"
    serialized_entry = json.dumps({key: body["cohorts"][key]})[1:-1]
    raw = json.dumps(envelope).replace(serialized_entry, f"{serialized_entry}, {serialized_entry}")
    with pytest.raises(ValueError):
        decode(raw.encode(), body["contract_hash"])


def test_common_mean_does_not_overflow_with_finite_returns():
    body = json.loads(FIXTURE.read_bytes())["body"]
    original = body["cohorts"]["US/2026-10-30"]
    for row in original["rows"]:
        row["return_pct"] = 1e308
    second = copy.deepcopy(original)
    second["session"] = "2026-11-02"
    body["cohorts"]["US/2026-11-02"] = second
    comparison, paired, delta = compare(decode_body(body), 10)
    assert paired == 2 and delta == 0
    assert all(row["공통 평균 순수익 (%)"] == 1e308 for row in comparison)


@pytest.mark.parametrize("status", ["complete", "unfilled", "no_candidate", "pending", "withheld"])
def test_order_counts_must_match_status(status):
    body = json.loads(FIXTURE.read_bytes())["body"]
    row = body["cohorts"]["US/2026-10-30"]["rows"][2]
    assert row["planned"]["positions"] == 2
    row.update(status=status, nonfills=1, filled=None, return_pct=None, costs_pct=None)
    if status in COMPLETE:
        row.update(filled=EMPTY_METRICS.copy(), return_pct=0, costs_pct=0)
    if status == "withheld":
        row["nonfills"] = 3
    with pytest.raises(ValueError):
        decode_body(body)


@pytest.mark.parametrize("field,value", [
    ("cash_pct", 80), ("risk_pct", 1), ("risk_use_pct", 1), ("costs_pct", 0.1),
])
def test_no_allocation_cannot_use_cash_or_risk(field, value):
    body = json.loads(FIXTURE.read_bytes())["body"]
    row = body["cohorts"]["US/2026-10-30"]["rows"][2]
    row.update(planned=EMPTY_METRICS.copy(), filled=EMPTY_METRICS.copy(), reasons=["NO_ALLOCATION"],
               nonfills=0, costs_pct=0, return_pct=0)
    if field == "costs_pct":
        row[field] = value
    else:
        row["filled"].update(risk_use_pct=0)
        row["filled"][field] = value
    with pytest.raises(ValueError):
        decode_body(body)


def test_partial_nonfills_are_valid_for_completed_and_withheld_rows():
    body = json.loads(FIXTURE.read_bytes())["body"]
    rows = body["cohorts"]["US/2026-10-30"]["rows"]
    rows[2]["nonfills"] = 1
    filled = rows[2]["filled"]
    filled.update(positions=1, exposure_pct=10, cash_pct=89.985, sector_max_pct=10, theme_max_pct=10)
    rows[3].update(status="withheld", nonfills=1, filled=None, costs_pct=None, return_pct=None,
                   reasons=["PRICE_SESSION_MISSING"])
    comparison, pairs, delta = compare(decode_body(body), 10)
    assert (pairs, delta) == (0, None)
    assert [item["전략별 완료"] for item in comparison] == [1, 0]
    assert [item["미체결 주문"] for item in comparison] == [1, 1]


@pytest.mark.parametrize("status,planned", [
    ("no_candidate", 2), ("unfilled", 0), ("complete", 2),
])
def test_balanced_counts_cannot_mask_an_inconsistent_status(status, planned):
    body = json.loads(FIXTURE.read_bytes())["body"]
    row = body["cohorts"]["US/2026-10-30"]["rows"][2]
    if planned == 0:
        row["planned"] = EMPTY_METRICS.copy()
    row.update(status=status, filled=EMPTY_METRICS.copy(), nonfills=planned, costs_pct=0, return_pct=0)
    with pytest.raises(ValueError):
        decode_body(body)


def test_ten_order_limit_only_applies_to_equal10():
    body = json.loads(FIXTURE.read_bytes())["body"]
    for row in body["cohorts"]["US/2026-10-30"]["rows"]:
        count = 10 if row["strategy"] == "equal10" else 11
        row["planned"].update(positions=count, exposure_pct=40, cash_pct=59.94, top3_pct_invested=60)
        row["nonfills"] = count - row["filled"]["positions"]
    assert compare(decode_body(body), 10)[1] == 1
