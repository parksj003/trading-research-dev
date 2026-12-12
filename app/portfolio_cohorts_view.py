"""Lazy rendering of a private Phase 1A summary."""
import hashlib
import json
import math

import pandas as pd
import streamlit as st

SUMMARY = "portfolio_cohorts/v1/summary.json"
COMPLETE = {"complete", "no_candidate", "unfilled"}
STATUS = {"complete": "완료", "no_candidate": "무후보", "unfilled": "확정 미체결",
          "pending": "미완료", "withheld": "보류"}
STRATEGIES = {"sequential": "순차 위험 배분", "equal10": "상위 10 동일 금액 목표"}
METRICS = {"exposure_pct": "투자 노출 (%)", "risk_pct": "손절 위험 (자본 %)", "risk_use_pct": "위험 예산 사용률 (%)", "cash_pct": "잔여 현금 (%)",
           "positions": "편입 종목 수", "top3_pct_invested": "상위 3개 (투자액 %)",
           "sector_max_pct": "최대 섹터 (자본 %)", "theme_max_pct": "최대 테마 (자본 %)"}


def decode(raw):
    if len(raw) > 4_000_000:
        raise ValueError("summary too large")
    data = json.loads(raw)
    body = data["body"]
    canonical = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    if (body["version"] != "v1" or body["model"] != "conditional_open"
            or hashlib.sha256(canonical).hexdigest() != data["sha256"]):
        raise ValueError("invalid cohort summary")
    entries = list(body["cohorts"].values())
    if any(entry["market"] not in ("KR", "US") for entry in entries):
        raise ValueError("invalid cohort market")
    expected = {(n, strategy) for n in (5, 10, 20) for strategy in STRATEGIES}
    for entry in entries:
        keys = {(row["horizon"], row["strategy"]) for row in entry["rows"]}
        if keys != expected or len(entry["rows"]) != len(expected):
            raise ValueError("invalid cohort pair")
        for row in entry["rows"]:
            if (row["status"] not in STATUS
                    or row["status"] in COMPLETE and not math.isfinite(row["return_pct"])):
                raise ValueError("invalid cohort score")
    return entries


def mean(values):
    values = [value for value in values if value is not None]
    return sum(values) / len(values) if values else None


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


def render(read):
    st.caption("조건부 시가 모의 · 시장별 독립 일별 포트폴리오 · v1")
    st.caption("10일 순수익 차이가 주 지표입니다. 5일과 20일은 보조 지표입니다.")
    try:
        raw = read(SUMMARY)
        if raw is None:
            st.info("아직 조회할 코호트 연구 결과가 없습니다.")
            return
        entries = decode(raw)
        market = st.radio("코호트 시장", ("KR", "US"), horizontal=True)
        horizon = st.radio("평가 거래일", (10, 5, 20), horizontal=True)
        period = st.selectbox("코호트 기간", ("전체", "최근 90일", "최근 30일"))
        entries = [entry for entry in entries if entry["market"] == market]
        if entries and period != "전체":
            latest = max(pd.Timestamp(entry["session"]) for entry in entries)
            cutoff = latest - pd.Timedelta(days=int(period.split()[1][:-1]))
            entries = [entry for entry in entries if pd.Timestamp(entry["session"]) >= cutoff]
        rows, count, delta = compare(entries, horizon)
    except (OSError, RuntimeError, ValueError, TypeError, KeyError):
        st.warning("코호트 결과를 검증할 수 없어 조회를 보류했습니다.")
        return
    if not entries:
        st.info("선택한 시장과 기간에 코호트가 없습니다.")
        return
    st.metric("동일 금액 − 순차 · 공통 평균 순수익 차이", f"{delta:+.2f}%p" if count else "평가 대기")
    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
    excluded = sum(entry.get("ineligible_selected") or 0 for entry in entries)
    st.caption(f"선정 후보 중 공통 적격 조건 제외 {excluded}건")
    st.caption("성과·위험·노출 표는 공통 완료 세션 기준입니다. 전략별 차이에는 투자 노출과 위험 사용량의 차이가 포함됩니다.")
    reasons = sorted({reason for e in entries for r in e["rows"] if r["horizon"] == horizon and r["status"] == "withheld"
                      for reason in r["reasons"]})
    if reasons:
        with st.expander("보류 사유"):
            st.write(", ".join(reasons))
