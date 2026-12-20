"""Read-only Blue Dot panel for the existing manual watchlist."""
import gzip
import hashlib
import io
import json
from statistics import mean, median

import streamlit as st

TRACKS = ("KOSPI", "KOSDAQ", "NASDAQ100", "SP500")
STATES = {"new": "신규", "continued": "지속", "ended": "해제", "unknown": "미관측", "late": "지연"}


def decode(manifest, packed):
    if not packed or len(packed) > 8_000_000:
        raise ValueError("missing observation")
    with gzip.GzipFile(fileobj=io.BytesIO(packed)) as stream:
        raw = stream.read(16_000_001)
    if len(raw) > 16_000_000:
        raise ValueError("observation too large")
    doc = json.loads(raw)
    body = doc["body"]
    canonical = json.dumps(body, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()
    if (doc["schema"] != 1 or hashlib.sha256(canonical).hexdigest() != doc["sha256"]
            or hashlib.sha256(manifest).hexdigest() != body["manifest_sha256"]):
        raise ValueError("wrong revision")
    dates = json.loads(manifest)["as_of"]
    tracks = body["tracks"]
    if set(tracks) != set(TRACKS) or any(tracks[t]["day"] != dates[t] for t in TRACKS):
        raise ValueError("track mismatch")
    return tracks


def summary(signals, days):
    key = str(days)
    extra = [s for s in signals if s["lead"] != 0]
    due = [s for s in extra if key in s["results"]]
    mature = [s for s in due if s["gap_at"] is None or s["gap_at"] > days]
    leads = [s["lead"] for s in mature if s["lead"] is not None and s["lead"] <= days]
    return {"기간": days, "추가 관찰": len(extra), "전환": len(leads), "미전환": len(mature)-len(leads),
            "기간 미도래": len(extra)-len(due), "관찰 공백": len(due)-len(mature),
            "전환율(%)": round(100*len(leads)/len(mature), 2) if mature else None,
            "선행일 중앙값": median(leads) if leads else None}


def performance(signals, days, overlap):
    group = [s for s in signals if (s["lead"] == 0) == overlap]
    due = [s["results"][str(days)] for s in group if str(days) in s["results"]]
    valid = [result for result in due if result is not None]
    row = {"구분": "기존 후보와 동시" if overlap else "추가 관찰", "거래일": days, "평가": len(valid),
           "기간 미도래": len(group)-len(due), "가격 검증 보류": len(due)-len(valid)}
    for key, label in (("return", "평균 수익률(%)"), ("mae", "평균 MAE(%)"), ("mfe", "평균 MFE(%)")):
        row[label] = round(mean(v[key] for v in valid), 2) if valid else None
    return row


def render(read):
    with st.expander("🔵 RS Blue Dot · 후보 선정 전 관찰", expanded=True):
        try:
            tracks = decode(read("latest/manifest.json"), read("blue_dot/latest.json.gz"))
            track = st.radio("관찰 시장", TRACKS, horizontal=True, key="blue_dot_track")
            state = tracks[track]
            counts = state["coverage"]
            signals = state["signals"]
            table = [{"상태": STATES[r["state"]], "종목코드": r["ticker"], "종목명": r["name"],
                      "최초 관찰": r["first"], "후보": "통과" if r["passed"] else r["reason"] or "확인 불가",
                      "선발": r["selected"], "매수 검토 적격": r["actionable"]} for r in state["rows"]]
            st.caption(f'{state["day"]} 기준 · 기본 요건 미달도 미충족에 포함 · 매수 신호 아님')
            st.caption(" · ".join(f"{label} {counts.get(k, 0)}" for k, label in
                                  [("dot", "충족"), ("off", "미충족"), ("unknown", "미관측"), ("late", "지연")]))
            if table:
                st.dataframe(table, hide_index=True)
            else:
                st.info("이번 판본에 표시할 관찰 기록이 없습니다.")
            if signals:
                st.caption("최근 60거래일 이내 시작한 관찰 · 기존 후보가 아니었던 종목의 첫 후보 진입 기준")
                st.dataframe([summary(signals, h) for h in (5, 10, 20)], hide_index=True)
                with st.expander("종목별 후보 전환 이력"):
                    st.dataframe([{"종목코드": s["ticker"], "최초 관찰": s["first"],
                                   "첫 후보 진입": s["converted"] or "—", "선행 거래일": s["lead"],
                                   "관찰 공백": s["gap_at"] is not None} for s in reversed(signals)],
                                 hide_index=True)
                st.caption("다음 거래일 시가 기준 단순 가격 변화 · 비용 제외 · 실제 체결 및 공식 성과와 무관")
                st.dataframe([performance(signals, h, group) for h in (5, 10, 20)
                              for group in (False, True)], hide_index=True)
        except Exception:
            st.info("최신 게시본과 일치하는 Blue Dot 관찰 자료를 확인할 수 없습니다.")
