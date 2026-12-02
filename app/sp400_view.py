"""Read-only view of the independent mid-cap publication."""
from datetime import date
import json
import math

import exchange_calendars as xc
import pandas as pd
import plotly.graph_objects as go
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


def sector_view(scan, power_scale):
    sectors = pd.DataFrame(scan["sectors"])
    if sectors.empty:
        st.info("이 탐색일에 게시된 섹터가 없습니다.")
        return
    sectors = sectors.sort_values("sub_rank")
    mode = st.radio("섹터 보기", ["강도 순위", "트리맵"], horizontal=True, key="sp400_sector_mode")
    color = dict(colorscale=power_scale, cmin=35, cmax=88)
    tooltip = ("%{customdata[0]}<br>강도 %{customdata[1]:.1f} · %{customdata[2]}위"
               "<br>RS 모집단 %{customdata[3]}개 · 기술 통과 %{customdata[4]}개<extra></extra>")
    details = ["sector", "sector_power", "sub_rank", "univ_total", "passed_cnt"]
    if mode == "강도 순위":
        top = sectors.head(10).iloc[::-1]
        fig = go.Figure(go.Bar(
            x=top.sector_power, y=top.sub_rank.astype(str), orientation="h",
            text=[f"{power:.1f}  {sector}" for power, sector in zip(top.sector_power, top.sector)],
            textposition="inside", insidetextanchor="start",
            marker=dict(color=top.sector_power, **color), customdata=top[details].to_numpy(),
            hovertemplate=tooltip))
        fig.update_xaxes(range=[0, 100], title="섹터 강도", fixedrange=True)
        fig.update_yaxes(type="category", ticksuffix="위", fixedrange=True)
        height = max(180, len(top) * 33 + 60)
    else:
        st.caption("면적은 섹터별 RS 모집단 크기, 색은 섹터 강도입니다.")
        fig = go.Figure(go.Treemap(
            labels=sectors.sector, parents=[""] * len(sectors), values=sectors.univ_total,
            customdata=sectors[details].to_numpy(), hovertemplate=tooltip,
            marker=dict(colors=sectors.sector_power, **color), textinfo="label",
            pathbar=dict(visible=False), tiling=dict(pad=2)))
        fig.update_layout(uniformtext=dict(minsize=11, mode="hide"))
        height = 445
    fig.update_layout(height=height, margin=dict(l=6, r=6, t=8, b=8))
    st.plotly_chart(fig, width="stretch", key="sp400_sector_chart")
    with st.expander(f"전체 섹터 순위 · {len(sectors)}개"):
        st.dataframe(sectors.rename(columns={"sub_rank": "순위", "sector": "섹터",
                     "sector_power": "강도", "univ_total": "RS 모집단", "passed_cnt": "기술 통과"}),
                     hide_index=True, width="stretch")


def candidate_grid(doc, expected, candle):
    rows = doc["candidates"]
    if not rows:
        st.info("추적 후보가 없습니다.")
        return
    sectors = sorted({r["sector"] for r in rows})
    selected = st.selectbox("후보 섹터", ["전체", *sectors], key="sp400_candidate_sector")
    filtered = [r for r in rows if selected == "전체" or r["sector"] == selected]
    charts = doc.get("charts") or {}
    bars = 80
    if charts:
        bars = st.radio("표시 기간", [20, 45, 80, 130], index=2, format_func=lambda n: f"{n}봉",
                        horizontal=True, key="sp400_chart_bars")
        st.caption("수정 일봉 · 거래량 · 이동평균 20일(파랑), 50일(주황), 200일(보라)")
    pages = math.ceil(len(filtered) / 4)
    page = st.selectbox("후보 페이지", range(pages),
                        format_func=lambda i: f"{4*i+1}–{min(4*i+4,len(filtered))} / {len(filtered)}",
                        key="sp400_grid_page") if pages > 1 else 0
    if not charts:
        st.info("이 게시본에는 후보 일봉 차트가 없습니다.")
    for i, row in enumerate(filtered[page*4:page*4+4]):
        if i % 2 == 0:
            columns = st.columns(2)
        with columns[i % 2].container(border=True):
            st.markdown(f"**{row['ticker']}** · {row['name']}")
            st.caption(row["sector"])
            stale = " · 가격 지연" if row["as_of"] < expected else ""
            st.text(f"RS {row['rs_score']:.1f} · 분석 {doc['scan']['full_scan_date']}\n"
                    f"${row['last_close']:,.2f} · 가격 {row['as_of']}{stale}")
            chart = charts.get(row["ticker"])
            if chart and candle and isinstance(chart, dict):
                dates = chart.get("d")
                if (isinstance(dates, list) and dates and dates[-1] == row["as_of"]
                        and all(isinstance(chart.get(k), list) and len(chart[k]) == len(dates)
                                for k in ("o", "h", "l", "c", "v"))
                        and chart["c"][-1] == row["last_close"]):
                    if len(dates) < bars:
                        st.caption(f"확정 일봉 {len(dates)}개 표시")
                    st.plotly_chart(candle(chart, "US", bars=bars, compact=True),
                                    width="stretch", theme=None, key=f"sp400_candle_{row['ticker']}")
                    continue
            if charts:
                st.caption("가격 기준일에 맞는 확정 일봉 차트가 없습니다.")


def render(read, now=None, *, candle=None, power_scale="Teal"):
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
        regime, coverage, count = st.columns(3)
        regime.metric(f"{scan['benchmark']} 국면", scan["regime"].get("regime") or scan["regime"]["signal_light"], border=True)
        coverage.metric("Breadth 커버리지", f"{b['breadth_coverage_pct']}%",
                        help=f"유효 {b['breadth_valid_count']} / 구성종목 {b['breadth_total']}", border=True)
        count.metric("추적 후보", f"{len(doc['candidates'])}개", border=True)
        st.caption(f"국면 품질 {scan['regime']['regime_quality']} · Breadth {b['breadth_status']} "
                   f"({b['breadth_valid_count']}/{b['breadth_total']})")
        panel = st.radio("SP400 화면", ["주도 섹터", "후보 멀티차트", "탐색 요약"], horizontal=True,
                         key="sp400_panel", label_visibility="collapsed")
        if panel == "주도 섹터":
            sector_view(scan, power_scale)
            return
        if panel == "후보 멀티차트":
            candidate_grid(doc, expected, candle)
            return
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
