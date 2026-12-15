"""Lazy rendering of a private Phase 1A summary."""
import hashlib
import json
import math
import re
from datetime import date, datetime, timedelta
from statistics import mean as arithmetic_mean
from sys import maxsize

import pandas as pd
import requests
import streamlit as st

import portfolio_view
from portfolio_cohort_source import MAX_SUMMARY_BYTES, SHA256, expected_contract_hash, read_summary

COMPLETE = {"complete", "no_candidate", "unfilled"}
STATUS = {"complete": "완료", "no_candidate": "무후보", "unfilled": "확정 미체결",
          "pending": "미완료", "withheld": "보류"}
STRATEGIES = {"sequential": "순차 위험 배분", "equal10": "상위 10 동일 금액 목표"}
METRICS = {"exposure_pct": "투자 노출 (%)", "risk_pct": "손절 위험 (자본 %)", "risk_use_pct": "위험 예산 사용률 (%)", "cash_pct": "잔여 현금 (%)",
           "positions": "편입 종목 수", "top3_pct_invested": "상위 3개 (투자액 %)",
           "sector_max_pct": "최대 섹터 (자본 %)", "theme_max_pct": "최대 테마 (자본 %)"}
HORIZONS = (10, 5, 20)
ROW_FIELDS = {"strategy", "horizon", "status", "return_pct", "planned", "filled", "nonfills", "costs_pct", "reasons"}
COHORT_FIELDS = {"market", "session", "evaluated_at", "input_hash", "evaluation_hash", "ineligible_selected", "rows"}
REASON_CODE = re.compile(r"[A-Z][A-Z0-9_]*")
EVALUATED_AT = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?\+00:00")
# The v1 engine reserves the 0.15% entry fee. Allow for weight rounding and
# floating-point summation when checking percentage caps.
ENTRY_FEE_RATE = 0.0015
MAX_EXPOSURE_PCT = 100 / (1 + ENTRY_FEE_RATE)
MIN_PLANNED_WEIGHT_PCT = 2
MAX_ORDERS = int(MAX_EXPOSURE_PCT // MIN_PLANNED_WEIGHT_PCT)
PERCENTAGE_EPSILON = 1e-7


def _numeric(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _order_count(value):
    return type(value) is int and 0 <= value <= MAX_ORDERS


def _nonnegative(value):
    return _numeric(value) and value >= 0


def _bounded(value, upper):
    return _nonnegative(value) and value <= upper + PERCENTAGE_EPSILON


def _valid_hash(value):
    return isinstance(value, str) and SHA256.fullmatch(value) is not None


def _validate_metrics(metrics):
    if not isinstance(metrics, dict) or metrics.keys() != METRICS.keys():
        raise ValueError("Invalid Phase 1A metrics")
    exposure = metrics["exposure_pct"]
    risk = metrics["risk_pct"]
    risk_use = metrics["risk_use_pct"]
    top_three = metrics["top3_pct_invested"]
    if (not _order_count(metrics["positions"]) or not _bounded(exposure, MAX_EXPOSURE_PCT)
            or not _nonnegative(risk) or not _bounded(metrics["cash_pct"], 100)
            or not all(_bounded(metrics[k], exposure) for k in ("sector_max_pct", "theme_max_pct"))):
        raise ValueError("Invalid Phase 1A metric values")
    if (risk_use is not None and not _bounded(risk_use, 100)) or (risk_use is None and risk > 0):
        raise ValueError("Invalid Phase 1A risk budget use")
    if ((top_three is None) != (exposure == 0)
            or (top_three is not None and not _bounded(top_three, 100))):
        raise ValueError("Invalid Phase 1A invested concentration")
    expected_cash = max(0, 100 - exposure * (1 + ENTRY_FEE_RATE))
    if not math.isclose(metrics["cash_pct"], expected_cash, rel_tol=0, abs_tol=PERCENTAGE_EPSILON):
        raise ValueError("Phase 1A cash does not match exposure")
    if (metrics["positions"] == 0) != (exposure == 0) or (exposure == 0 and (risk or risk_use)):
        raise ValueError("Phase 1A positions do not match exposure or risk")


def _validate_orders(row):
    planned = row["planned"]["positions"]
    nonfills = row["nonfills"]
    status = row["status"]
    if row["strategy"] == "equal10" and planned > 10:
        raise ValueError("Phase 1A equal10 plan exceeds ten orders")
    if nonfills > planned or (status == "pending" and nonfills):
        raise ValueError("Invalid Phase 1A nonfill count")
    # A withheld row may already have known nonfills while other orders are unresolved.
    if status not in COMPLETE:
        return

    filled = row["filled"]["positions"]
    if filled + nonfills != planned:
        raise ValueError("Phase 1A order counts do not balance")
    if status == "no_candidate" and planned:
        raise ValueError("Phase 1A no-candidate row contains orders")
    if (status == "unfilled") != (planned > 0 and filled == 0):
        raise ValueError("Phase 1A execution status conflicts with fills")
    if "NO_ALLOCATION" in row["reasons"] and planned:
        raise ValueError("Phase 1A no-allocation row contains orders")
    if not filled and (row["return_pct"] or row["costs_pct"]):
        raise ValueError("Phase 1A non-execution row contains realized scores")


def _validate_rows(rows):
    expected = {(n, strategy) for n in HORIZONS for strategy in STRATEGIES}
    if not isinstance(rows, list) or len(rows) != len(expected):
        raise ValueError("Invalid Phase 1A rows")
    observed = set()
    for row in rows:
        if not isinstance(row, dict) or row.keys() != ROW_FIELDS or type(row["horizon"]) is not int:
            raise ValueError("Invalid Phase 1A row")
        strategy = row["strategy"]
        if not isinstance(strategy, str):
            raise ValueError("Invalid Phase 1A strategy")
        observed.add((row["horizon"], strategy))
        reasons = row["reasons"]
        status = row["status"]
        if (not isinstance(status, str) or status not in STATUS or not _order_count(row["nonfills"])
                or not isinstance(reasons, list)
                or not all(isinstance(reason, str) for reason in reasons)):
            raise ValueError("Invalid Phase 1A status")
        _validate_metrics(row["planned"])
        if status in COMPLETE:
            if not _numeric(row["return_pct"]) or not _nonnegative(row["costs_pct"]):
                raise ValueError("Invalid Phase 1A score")
            _validate_metrics(row["filled"])
        elif any(row[name] is not None for name in ("return_pct", "costs_pct", "filled")):
            raise ValueError("Incomplete Phase 1A row contains scores")
        _validate_orders(row)
    if observed != expected:
        raise ValueError("Invalid Phase 1A strategy pairs")


def _unique_json_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate Phase 1A summary field")
    return result


def decode(raw, contract_hash):
    if len(raw) > MAX_SUMMARY_BYTES:
        raise ValueError("summary too large")
    if not _valid_hash(contract_hash):
        raise ValueError("Invalid Phase 1A contract pin")
    data = json.loads(raw, object_pairs_hook=_unique_json_object)
    if not isinstance(data, dict) or set(data) != {"body", "sha256"}:
        raise ValueError("Invalid Phase 1A summary envelope")
    body = data["body"]
    if (not isinstance(body, dict) or set(body) != {"version", "model", "contract_hash", "cohorts"}
            or body["version"] != "v1" or body["model"] != "conditional_open"
            or body["contract_hash"] != contract_hash):
        raise ValueError("invalid cohort summary")
    canonical = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    if hashlib.sha256(canonical).hexdigest() != data["sha256"]:
        raise ValueError("invalid cohort summary")
    cohorts = body["cohorts"]
    if not isinstance(cohorts, dict):
        raise ValueError("Invalid Phase 1A cohorts")
    for key, entry in cohorts.items():
        if not isinstance(entry, dict) or entry.keys() != COHORT_FIELDS:
            raise ValueError("Invalid Phase 1A cohort")
        market, session = entry["market"], entry["session"]
        if market not in ("KR", "US") or not isinstance(session, str) or key != f"{market}/{session}":
            raise ValueError("Invalid Phase 1A cohort key")
        session_date = date.fromisoformat(session)
        # The writer counts candidates in one Python list.
        excluded = entry["ineligible_selected"]
        if (session_date.isoformat() != session or
                (excluded is not None and (type(excluded) is not int or not 0 <= excluded <= maxsize))):
            raise ValueError("Invalid Phase 1A cohort key or count")
        if not all(_valid_hash(entry[k]) for k in ("input_hash", "evaluation_hash")):
            raise ValueError("Invalid Phase 1A cohort hashes")
        evaluated_at = entry["evaluated_at"]
        if (not isinstance(evaluated_at, str) or not EVALUATED_AT.fullmatch(evaluated_at)
                or datetime.fromisoformat(evaluated_at).date() < session_date):
            raise ValueError("Invalid Phase 1A evaluation time")
        _validate_rows(entry["rows"])
    return list(cohorts.values())


def mean(values):
    values = [value for value in values if value is not None]
    return arithmetic_mean(values) if values else None


def compare(cohorts, horizon):
    pairs = [
        {r["strategy"]: r for r in item["rows"] if r["horizon"] == horizon}
        for item in cohorts
    ]
    common = [p for p in pairs if all(p[s]["status"] in COMPLETE for s in STRATEGIES)]
    delta = mean([p["equal10"]["return_pct"] - p["sequential"]["return_pct"] for p in common])
    comparison = []
    for strategy, label in STRATEGIES.items():
        all_rows = [p[strategy] for p in pairs]
        shared = [p[strategy] for p in common]
        record = {"전략": label, "전략별 완료": sum(r["status"] in COMPLETE for r in all_rows),
                  "공통 완료": len(shared), "공통 평균 순수익 (%)": mean([r["return_pct"] for r in shared])}
        for status, name in STATUS.items():
            if status != "complete":
                record[name] = sum(r["status"] == status for r in all_rows)
        record["미체결 주문"] = sum(r["nonfills"] for r in all_rows)
        record["평균 거래 비용 (자본 %)"] = mean([r["costs_pct"] for r in shared])
        for kind, prefix in (("planned", "계획"), ("filled", "모의 체결")):
            for key, title in METRICS.items():
                record[f"{prefix} {title}"] = mean([r[kind][key] for r in shared])
        comparison.append(record)
    return comparison, len(common), delta


def render() -> bool:
    """Return whether research replaces the existing validation screen."""
    if not portfolio_view.allowed_user(st.user, portfolio_view.allowed_emails()):
        st.info("허용된 계정으로 로그인하면 코호트 연구를 조회할 수 있습니다.")
        if not getattr(st.user, "is_logged_in", False) and st.button("로그인", key="portfolio_cohort_login"):
            try:
                st.login()
            except Exception:
                st.warning("로그인을 시작할 수 없습니다. OIDC 설정을 확인하세요.")
        return False
    if st.button("로그아웃", key="portfolio_cohort_logout"):
        try:
            st.logout()
        except Exception:
            st.warning("로그아웃을 시작할 수 없습니다.")
        return False

    try:
        contract_hash = expected_contract_hash()
        raw = read_summary()
        if raw is None:
            st.info("아직 조회할 코호트 연구 결과가 없습니다.")
            return False
        entries = decode(raw, contract_hash)
        st.caption("조건부 시가 모의 · 시장별 독립 일별 포트폴리오 · v1")
        st.caption("가정한 진입과 청산 가격으로 산출한 모의 수치이며 실제 계좌의 체결 내역과 수익률은 별도로 확인해야 합니다.")
        st.caption("10일 순수익 차이가 주 지표입니다. 5일과 20일은 보조 지표입니다.")
        market = st.radio("코호트 시장", ("KR", "US"), horizontal=True, key="portfolio_cohort_market")
        horizon = st.radio("평가 거래일", HORIZONS, horizontal=True, key="portfolio_cohort_horizon")
        period = st.selectbox("코호트 기간", ("전체", "최근 90일", "최근 30일"))
        entries = [entry for entry in entries if entry["market"] == market]
        if entries and period != "전체":
            latest = max(date.fromisoformat(entry["session"]) for entry in entries)
            cutoff = latest - timedelta(days=int(period.split()[1][:-1]))
            entries = [entry for entry in entries if date.fromisoformat(entry["session"]) >= cutoff]
        rows, count, delta = compare(entries, horizon)
        if delta is not None and not math.isfinite(delta):
            raise ValueError("Invalid aggregate")
    except (requests.RequestException, OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError, ArithmeticError):
        st.warning("코호트 결과를 검증할 수 없어 조회를 보류했습니다.")
        return False
    if not entries:
        st.info("선택한 시장과 기간에 코호트가 없습니다.")
        return True
    st.metric("동일 금액 − 순차 · 공통 평균 순수익 차이", f"{delta:+.2f}%p" if count else "평가 대기")
    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
    excluded = sum(entry.get("ineligible_selected") or 0 for entry in entries)
    st.caption(f"선정 후보 중 공통 적격 조건 제외 {excluded}건")
    st.caption("성과·위험·노출 표는 공통 완료 세션 기준입니다. 전략별 차이에는 투자 노출과 위험 사용량의 차이가 포함됩니다.")
    reasons = sorted({reason if len(reason) <= 64 and REASON_CODE.fullmatch(reason) else "세부 근거 확인 필요"
                      for e in entries for r in e["rows"] if r["horizon"] == horizon and r["status"] == "withheld"
                      for reason in r["reasons"]})
    if reasons:
        with st.expander("보류 사유"):
            st.write(", ".join(reasons))
    return True
