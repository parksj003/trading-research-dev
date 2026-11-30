"""Read-only view of the independent mid-cap publication."""
from datetime import date
import json
import math

import exchange_calendars as xc
import pandas as pd
import streamlit as st

PAGE = "S&P 400 관찰"
PATH = "sp400-observation/latest.json"
STAGES = {"members": "구성종목", "valid_cap": "유효 시총", "current_price": "기준일 가격",
          "price_floor": "주가 하한", "history": "최소 이력", "liquidity": "거래대금",
          "features": "RS 모집단", "technical_pass": "기술 조건 통과", "tracked": "추적"}


def decode(raw):
    doc = json.loads(raw)
    if (not isinstance(doc, dict) or doc.get("schema") != "sp400-observation-v1"
            or doc.get("track") != "SP400" or doc.get("observation_only") is not True
            or doc.get("status") not in ("ok", "off", "stale", "failed")):
        raise ValueError("unsupported observation")
    if doc["status"] == "off":
        return doc
    date.fromisoformat(doc["session"])
    scan = doc["scan"]
    if scan:
        date.fromisoformat(scan["full_scan_date"])
        for key in ("breadth", "regime", "rejection_reasons", "stages", "with_sp500_floor", "cap_distribution_usd"):
            if not isinstance(scan[key], dict):
                raise ValueError(key)
        if not isinstance(scan["sectors"], list):
            raise ValueError("sectors")
    elif doc["status"] != "failed":
        raise ValueError("missing scan")
    if len(doc["candidates"]) > 20:
        raise ValueError("candidate bound")
    for r in doc["candidates"]:
        date.fromisoformat(r["as_of"])
        if not r["ticker"] or not math.isfinite(r["last_close"]) or not math.isfinite(r["rs_score"]):
            raise ValueError("candidate")
    return doc


def latest_closed(now):
    now = pd.Timestamp(now)
    cal = xc.get_calendar("XNYS")
    session = cal.date_to_session(now.tz_convert("America/New_York").date(), direction="previous")
    if now < cal.session_close(session) + pd.Timedelta(minutes=5):
        session = cal.previous_session(session)
    return session.date().isoformat()


def render(read, now=None):
    st.header(PAGE)
    st.caption("중형주 관찰 전용 · RS는 이 트랙 안의 백분위입니다. 공식 성과·매수 알림·배분에서 제외합니다.")
    try:
        raw = read(PATH)
    except Exception:
        st.error("관찰 게시 파일 조회에 실패했습니다.")
        return
    if raw is None:
        st.info("관찰 데이터 없음 · 아직 게시된 파일이 없습니다.")
        return
    try:
        doc = decode(raw)
        if doc["status"] == "off":
            st.info("기능 OFF · SP400 관찰 수집이 꺼져 있습니다.")
            return
        expected = latest_closed(now if now is not None else pd.Timestamp.now(tz="UTC"))
        if doc["status"] == "failed":
            st.error("수집 실패 · 마지막 정상 탐색과 확인된 가격을 표시합니다.")
        if doc["session"] < expected:
            st.warning(f"게시 지연 · 최근 확정 미국 거래일 {expected} / 게시 대상일 {doc['session']}")
        source = doc["membership"]
        if source.get("stale"):
            st.warning("오래된 구성종목 캐시 · 출처 조회 또는 검증 실패로 마지막 정상 목록을 사용했습니다.")
        scan = doc["scan"]
        if doc.get("metrics", {}).get("full_scan_missing_prices"):
            st.warning(f"전체 탐색 가격 누락·지연 {doc['metrics']['full_scan_missing_prices']}개")
        if not scan:
            st.info("완료된 전체 탐색이 없습니다.")
            return
        st.write(f"전체 탐색일 **{scan['full_scan_date']}** · 후보 최근 가격 기준일 **{doc['price_as_of'] or '없음'}**")
        st.caption(f"RS·국면·Breadth·섹터 분석 기준일 {scan['full_scan_date']}")
        b = scan["breadth"]
        st.write(f"**{scan['benchmark']} 국면** {scan['regime']['signal_light']} · "
                 f"**Breadth 커버리지** {b['breadth_valid_count']}/{b['breadth_total']} ({b['breadth_coverage_pct']}%)")
        st.caption(f"국면 품질 {scan['regime']['regime_quality']} · Breadth {b['breadth_status']}")
        st.subheader("관찰 후보")
        if not doc["candidates"]:
            st.write("추적 후보가 없습니다.")
        for r in doc["candidates"]:
            freshness = " · 가격 지연" if r["as_of"] < expected else ""
            st.text(f"{r['ticker']}  {r['name']}\n{r['sector']} · RS {r['rs_score']:.1f} · "
                    f"분석 {scan['full_scan_date']}\n${r['last_close']:,.2f} · 가격 {r['as_of']}{freshness}")
        st.subheader("섹터 강도")
        st.dataframe(pd.DataFrame(scan["sectors"]).rename(columns={"sub_rank": "순위", "sector": "섹터",
                     "sector_power": "강도", "univ_total": "표본", "passed_cnt": "통과"}), hide_index=True)
        with st.expander("후보·탈락 요약", expanded=True):
            st.write(" → ".join(f"{label} {scan['stages'][key]}" for key, label in STAGES.items()))
            for reason, count in scan["rejection_reasons"].items():
                st.text(f"{reason}  {count}")
            st.caption("기술 조건의 복수 탈락 사유는 중복 집계합니다.")
            alt = scan["with_sp500_floor"]
            st.write(f"기존 시총 하한 ${alt['floor_usd']:,.0f} 적용 시 유효 시총 {alt['valid_cap']} · "
                     f"RS 모집단 {alt['features']} · 기술 통과 {alt['technical_pass']}")
            st.caption("유효 시총 분포 (USD) · " + " / ".join(
                f"{k} {v:,.0f}" for k, v in scan["cap_distribution_usd"].items()))
        source = scan.get("membership", source)
        if source:
            st.caption(f"구성종목 출처 Wikipedia · 최근 지수 변경일 {source['effective_date']} · "
                       f"조회 시각 {source['retrieved_at']}")
    except (KeyError, IndexError, TypeError, ValueError, AttributeError):
        st.error("관찰 게시 형식 또는 기준일을 확인할 수 없습니다.")
