"""Read-only close review of an already authorized private snapshot."""
from __future__ import annotations

import math
from typing import NamedTuple

import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots
import streamlit as st

from ohlcv_chart import add_price_traces

RED, AMBER, GREEN, BLUE = "#c74658", "#aa661b", "#14786e", "#315faa"


def number(value):
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError):
        return None


def show(value, digits=2):
    value = number(value)
    return "미확인" if value is None else f"{value:,.{digits}f}"


def series(chart):
    frame = pd.DataFrame({k: chart[k] for k in ("d", "o", "h", "l", "c", "v")}).set_index("d")
    for n in (20, 50):
        frame[f"s{n}"] = frame.c.rolling(n).mean()
    prev_volume = frame.v.rolling(20).mean().shift()
    frame["vr"] = frame.v / prev_volume
    # Same dated rule as compute_features.dist_days_25d, with an explicit unknown state.
    frame["pressure"] = ((frame.c.pct_change() <= -.01) & (frame.v > frame.v.shift()) &
                         (frame.v > prev_volume)).astype("boolean").where(frame.vr.notna())
    frame["blue_dot"] = pd.array(chart.get("blue_dots", [None] * len(frame)), dtype="boolean")
    return frame


class CycleReturns(NamedTuple):
    peak_date: str
    peak_pct: float
    current_pct: float
    peak_cost: float
    current_cost: float


def cycle_returns(frame, fills, as_of):
    """Gross close return versus each session's then-current moving average cost."""
    if not fills or any(t["date"] not in frame.index or t["date"] > as_of or
                        not number(t.get("after_avg")) for t in fills):
        return None
    avg = pd.Series({t["date"]: t["after_avg"] for t in fills}, dtype=float)
    avg = avg.reindex(frame.index).ffill()
    ret = (frame.c / avg - 1).dropna() * 100
    if ret.empty:
        return None
    peak = ret.idxmax()
    return CycleReturns(peak, ret.at[peak], ret.iloc[-1], avg.at[peak], avg.iloc[-1])


def review(position, chart, fills, now, stale, recon):
    r = dict(position=position, fills=fills, rank=3, state="자료 확인", color=AMBER, add="판정 보류",
             reason="확정 일봉이 없습니다.", frame=None, returns=None, price_from_peak_pct=None, pivot=None, trail=None, patterns=[])
    if not chart or not chart.get("d"):
        return r
    frame = r["frame"] = series(chart)
    day = frame.index[-1]
    bar = frame.iloc[-1]
    tech, risk = position.get("diagnostic", {}), position.get("risk", {})
    advanced = tech.get("as_of") == day and tech.get("advanced_status") == "computed"
    r["trail"] = position.get("review_trail")
    r["blue_dot_benchmark"] = chart.get("blue_dot_benchmark")
    r["rs"] = chart.get("rs")
    r["rs_label"] = chart.get("rs_label", "지수 대비 RS")
    clean_setup = (advanced and not tech.get("is_stale_price") and len(frame) >= 200 and
                   frame[['o','h','l','v']].tail(200).notna().all().all() and tech.get("volume_observed") is True)
    if clean_setup and str(tech.get("pivot_inputs_as_of") or "") == frame.index[-2]:
        r["pivot"] = number(tech.get("pivot_price"))
        if tech.get("is_true_vcp"):
            r["patterns"].append("VCP 수축")
        if tech.get("pocket_pivot"):
            r["patterns"].append("포켓 피벗 후보")
        if number(tech.get("base_len_days")) and tech["base_len_days"] >= 15:
            r["patterns"].append(f"베이스 {tech['base_len_days']}봉")
    if len(frame) >= 252 and bar.c >= frame.c.tail(252).max():
        r["patterns"].append("252일 종가 최고")
    flags = position.get("quality") or []
    accounting = {"order_ambiguous", "fractional_excluded", "insufficient_inventory", "negative_inventory", "cost_unknown"}
    prefix = chart.get("close_prefix") or {}
    split_days = chart.get("splits", []) + prefix.get("splits", [])
    split = bool(fills and any(d >= fills[0]["date"] for d in split_days))
    r["split"] = split
    if set(flags) & accounting or split or not fills or any(t["date"] > day for t in fills):
        r["reason"] = "체결 순서·수량·분할 또는 보유 사이클과 가격 기준일 대조 필요"
        return r
    if position.get("plan_date") and str(position["plan_date"]) > day:
        r["reason"] = "현재 손절 계획이 차트 기준일 이후에 기록됨"
        return r
    start = fills[0]["date"]
    history = frame[["c"]]
    if start < frame.index[0] and prefix.get("d"):
        older = pd.DataFrame({"c": prefix["c"]}, index=prefix["d"])
        history = pd.concat([older, history])
    if start in history.index:
        closes = history.loc[start:day, "c"]
        if closes.gt(0).all() and closes.notna().all():
            peak = closes.idxmax()
            r.update(peak_close_day=peak, peak_close=closes.at[peak],
                     price_from_peak_pct=(closes.iloc[-1] / closes.at[peak] - 1) * 100)
            r["returns"] = cycle_returns(history, fills, day)
    else:
        r["coverage_note"] = f"보유 시작 {start} · 연속 종가 확보 {history.index[0]}부터"
    if r["returns"] is not None:
        r["current_pct"] = r["returns"].current_pct
    elif position.get("inventory_verified"):
        cost = number(fills[-1].get("after_avg"))
        ledger_cost = number(position.get("avg_cost"))
        if cost and cost > 0 and ledger_cost and math.isclose(cost, ledger_cost) and number(bar.c) and bar.c > 0:
            r["current_pct"] = (bar.c / cost - 1) * 100
    if stale or not chart.get("next_close") or now >= pd.Timestamp(chart["next_close"]):
        r["reason"] = f"가격 또는 스냅샷 갱신 필요 · 마지막 종가 {day}"
        return r
    if not position.get("inventory_verified", recon.get("status") == "checked" and recon.get("mismatch_count") == 0):
        r["reason"] = "원장과 잔고 대조 미확인"
        return r
    stop, trail = number(risk.get("stop")), r["trail"] or {}
    line = number(trail.get("line"))
    if stop is not None and bar.c <= stop:
        r.update(rank=0, state="손절 검토", color=RED, reason=f"종가 {show(bar.c)} ≤ 손절 {show(stop)}")
    elif line is not None and trail.get("broken") and bar.c < line:
        r.update(rank=1, state="비중축소 검토", color=RED,
                 reason=f"{trail['rule'].upper()} {show(line)} 아래 {trail['below']}봉 · 트레일링 이탈")
    elif pd.isna(bar.s50) or pd.isna(bar.pressure) or stop is None:
        r["reason"] = "50일선·거래량·손절 계획 중 자료 부족"
    elif line is not None and bar.c < line:
        r.update(rank=2, state="트레일링 재점검", color=AMBER,
                 reason=f"{trail['rule'].upper()} 아래 {trail['below']}봉 · 확인 대기")
    elif bar.c < bar.s50 or risk.get("status") == "near":
        r.update(rank=2, state="지지 재점검", color=AMBER,
                 reason=(f"종가 {show(bar.c)} < 50일선 {show(bar.s50)}" if bar.c < bar.s50
                         else f"계획 손절 {show(stop)} 근접"))
    elif frame.pressure.tail(25).count() == 25 and frame.pressure.tail(25).sum() >= 5:
        r.update(rank=2, state="매도압력 누적", color=AMBER, reason=f"최근 25봉 중 매도압력 {int(frame.pressure.tail(25).sum())}일")
    elif bar.pressure:
        r.update(rank=4, state="매도압력 · 지지 유지", color=AMBER,
                 reason=f"거래량 직전 20봉 평균의 {bar.vr:.2f}배 · 종가가 50일선 {show(bar.s50)} 위")
    else:
        r.update(rank=5, state="50일 지지 유지", color=GREEN, reason=f"종가 {show(bar.c)} ≥ 50일선 {show(bar.s50)}")
    if r["rank"] >= 4 and r["pivot"] and number(tech.get("buy_zone_high")):
        distance = (bar.c / r["pivot"] - 1) * 100
        if bar.c > tech["buy_zone_high"]:
            r["add"] = f"추격 보류 · 피벗 대비 {distance:+.1f}%"
        elif bar.pressure:
            r["add"] = "매도압력 소화 확인"
        elif tech.get("is_actionable") is True:
            r["add"] = f"기술적 자리 검토 · 피벗 대비 {distance:+.1f}%"
        else:
            r["add"] = f"셋업 대기 · 피벗 대비 {distance:+.1f}%"
    return r


def chart_figure(item, bars, show_dots=True, compact=False):
    frame = item["frame"].tail(bars)
    data = frame.to_dict("list")
    data["d"] = frame.index.tolist()
    fig = make_subplots(rows=2, cols=1, shared_xaxes=True, row_heights=[.77,.23], vertical_spacing=.04)
    add_price_traces(fig, data, bars, True, GREEN, RED)
    if show_dots:
        dots = frame[frame.blue_dot.fillna(False)]
        if not dots.empty:
            fig.add_scatter(x=dots.index, y=dots.c, name="RS 블루닷", mode="markers",
                            marker=dict(symbol="circle-open", size=10, color="#2474df", line=dict(width=2)),
                            hovertemplate="%{x} · 종가 %{y:,.2f}<extra>RS 블루닷</extra>", row=1, col=1)
    missing = frame.o.isna()
    if missing.any():
        fig.add_scatter(x=frame.index[missing], y=frame.c[missing], mode="markers", name="종가만 확인", row=1, col=1)
    fig.add_bar(x=frame.index, y=frame.v, marker_color="#a6b7c9", name="거래량", row=2, col=1)
    pressure = frame[frame.pressure.fillna(False)]
    fig.add_scatter(x=pressure.index, y=pressure.v, mode="markers", name="종목 매도압력",
                    marker=dict(symbol="diamond", size=9, color=AMBER), row=2, col=1)
    for label, symbol, color in (("매수","triangle-up",GREEN), ("추가매수","square",BLUE), ("매도","triangle-down",RED)):
        fills = [t for t in item["fills"] if t["label"] == label and t["date"] in frame.index
                 and number(t.get("unit_price")) and not item.get("split")]
        if fills:
            fig.add_scatter(x=[t["date"] for t in fills], y=[t["unit_price"] for t in fills], mode="markers",
                            name=f"체결 · {label}", customdata=[t["qty"] for t in fills],
                            hovertemplate="%{x} · %{y:,.2f} × %{customdata}<extra>"+label+"</extra>",
                            marker=dict(symbol=symbol,size=12,color=color,line=dict(color="white",width=1)), row=1,col=1)
    # Today's snapshot levels are points on its date only. Never backfill a revised plan.
    for label, value, color in (("현재 손절", item["position"]["risk"].get("stop"), RED),
                                ("피벗",item["pivot"],BLUE), ("트레일링",(item["trail"] or {}).get("line"),AMBER)):
        if number(value) and (label != "현재 손절" or str(item["position"].get("plan_date") or "") <= frame.index[-1]
                              and not any(t["date"] > frame.index[-1] for t in item["fills"])):
            fig.add_scatter(x=[frame.index[-1]], y=[value], name=label, mode="markers",
                            marker=dict(symbol="line-ew",size=15,line=dict(width=3,color=color)),row=1,col=1)
    fig.update_xaxes(type="category", rangeslider_visible=False, nticks=5)
    fig.update_layout(height=340, margin=dict(l=4,r=5,t=6,b=0), showlegend=not compact,
                      legend=dict(orientation="h",font=dict(size=10),y=-.15),hovermode="closest")
    return fig


def render_fills(fills):
    st.markdown("**현재 사이클 체결 내역**")
    if fills:
        st.dataframe([{"체결일": t["date"], "구분": t["label"], "체결가": t.get("unit_price"),
                       "수량": t["qty"], "체결 후 평단": t.get("after_avg")} for t in fills], hide_index=True)
    else:
        st.caption("사이클 체결 근거 미확인")


def render(data, held, now, stale, label):
    source = data.get("close_review") or {}
    if not held:
        st.info("원장에서 확인된 보유 종목이 없습니다.")
        return
    if not source:
        st.info("이전 스냅샷입니다. 장 마감 차트는 비공개 포트폴리오를 갱신한 뒤 표시됩니다.")
    trades = {}
    for t in (data.get("analytics") or {}).get("trades", []):
        key = (t["account"], t["market"], t["code"])
        trades.setdefault(key, []).append(t)
    items = []
    for p in held:
        key = (p["account"], p["market"], p["code"])
        all_fills = trades.get(key, [])
        start = all_fills[-1].get("cycle_start") if all_fills else None
        fills = [dict(t) for t in all_fills if start and t.get("cycle_start") == start]
        for i,t in enumerate(fills):
            t["label"] = "매도" if t["side"] == "sell" else "추가매수" if i else "매수"
        chart = source.get("charts", {}).get(f"{p['market']}/{p['code']}")
        row = review(p, chart, fills, now, stale, data.get("reconciliation") or {})
        row["title"] = f"{label(p)} · {p['market']} / {p['account']}"
        items.append(row)
    items.sort(key=lambda r: (r["rank"], r["price_from_peak_pct"] if r["price_from_peak_pct"] is not None else math.inf,
                              r["title"]))
    st.subheader("마감 점검 순서")
    st.dataframe([{"종목 · 계좌":r["title"], "보유 판단":r["state"], "근거":r["reason"], "추가매수 위치":r["add"],
                   "보유 중 최고 종가 대비(%)":round(r["price_from_peak_pct"],1) if r["price_from_peak_pct"] is not None else None,
                   "가격 기준일":r["frame"].index[-1] if r["frame"] is not None else "미확인"} for r in items],
                 hide_index=True, width="stretch")
    markets = source.get("markets", {})
    st.caption("시장 분배일 · 최근 25거래일　" + ("　｜　".join(
        f"{m} {show(v.get('distribution_days_25d'),0)}일 ({v.get('as_of') or '기준일 미확인'}"
        + ("" if v.get("regime_quality") == "ok" else " · 자료 점검") + ")"
        for m,v in markets.items()) or "게시 자료 미확인"))
    st.subheader("보유 멀티차트")
    layout, period, overlay = st.columns([2,1,1])
    columns = layout.radio("한 줄당 차트 수", [1,2,3,4], index=1, horizontal=True, key="portfolio_grid_cols")
    bars = period.selectbox("기간", [60,120,250], format_func=lambda n:f"{n}거래일", key="portfolio_review_bars")
    show_dots = overlay.checkbox("RS 블루닷", value=True, key="portfolio_review_blue_dots")
    with st.expander("차트 읽는 법 · ◆ 25봉 집계 기준"):
        st.markdown("**체결과 기준선**　▲ 매수 · ■ 추가매수 · ▼ 매도는 원장 체결가입니다. 현재 손절·피벗·트레일링은 마지막 봉에 표시합니다.")
        st.markdown("**◆ 종목 매도압력**　종가가 전일보다 1% 이상 하락하고 거래량이 전일과 직전 20봉 평균을 모두 넘은 날입니다. "
                    "최근 25봉의 ◆를 세며, 회복해도 25봉을 벗어날 때까지 포함합니다. 거래량 근거가 부족하면 누계는 미확인입니다.")
        st.markdown("**매매일지와 시장 분배일**　매매일지는 전일 대비 거래량 증가와 설정한 하락 기준(변동성 배수 또는 고정 %)을 적용합니다. "
                    "회복 해제를 켜면 분배일 종가에서 설정 폭(기본 +5%)만큼 회복한 날부터 제외합니다. 지수 분배일은 시장 게시본 기준입니다.")
        st.markdown("**RS 블루닷(파란 원)**　종목 종가 ÷ 비교지수 종가가 최근 최대 252봉 고점의 99.5% 이상이고 종가는 같은 기간 고점보다 2% 이상 낮은 날입니다. "
                    "동일 거래일의 비교봉이 연속 180개 이상 필요합니다.")
        st.markdown("**가격과 수익률**　종가 고점은 이번 보유 사이클의 첫 체결일부터 계산합니다. 평가수익률은 당일 평단 기준으로, 추가매수로 평단이 오르면 같은 종가에서도 낮아집니다.")
        st.markdown("**판단 관점**　가격과 거래량은 오닐, 50일 지지와 피벗 거리는 미너비니, 돌파 후 눌림의 거래량과 지지 회복은 라이언의 관점으로 살펴봅니다.")
        st.caption(f"Yahoo 일봉 · 원장 정수 체결 · 수수료·실현손익 제외 · 트레일링 {source.get('trail_rule', '미확인')} "
                   f"확인 {source.get('trail_confirm', '미확인')}봉 (샹들리에 1봉)")
    for offset in range(0, len(items), columns):
        for col, r in zip(st.columns(columns), items[offset:offset+columns]):
            title = r["title"]
            with col.container(border=True):
                p, frame = r["position"], r["frame"]
                st.text(f"{label(p)}　·　{p['currency']}　·　{p['account']}")
                st.badge(r["state"],color={RED:"red",AMBER:"orange",GREEN:"green"}[r["color"]])
                st.write(r["reason"])
                if frame is None:
                    with st.expander("체결 내역 보기"):
                        render_fills(r["fills"])
                    continue
                day = frame.index[-1]
                ret = r["returns"]
                st.caption(f"{day} 종가 {show(frame.c.iloc[-1])}　·　추가매수: {r['add']}")
                st.plotly_chart(chart_figure(r, bars, show_dots, compact=columns >= 3),width="stretch",key=f"portfolio_review_chart_{title}",config={"displayModeBar":False})
                drawdown = r["price_from_peak_pct"]
                price_text = f"{drawdown:.1f}%" if drawdown is not None else "미확인"
                current = r.get("current_pct")
                return_text = f"{current:+.1f}%" if current is not None else "미확인"
                if r.get("coverage_note"):
                    st.caption(r["coverage_note"])
                with st.container(horizontal=True, gap="small"):
                    st.markdown(f"보유 중 최고 종가 대비 **{price_text}**", width="content")
                    st.markdown(f"평단 기준 수익률 **{return_text}**", width="content")
                with st.expander("판단 근거와 체결 내역"):
                    if drawdown is not None:
                        st.caption(f"보유 중 최고 종가 {show(r['peak_close'])} ({r['peak_close_day']}) → 현재 {show(frame.c.iloc[-1])}")
                    if ret:
                        st.caption(f"당일 평단 기준 평가수익률　최고 {ret.peak_pct:+.1f}% ({ret.peak_date}, 평단 {show(ret.peak_cost)})"
                                   f" → 현재 {ret.current_pct:+.1f}% (평단 {show(ret.current_cost)})")
                    pressure = frame.pressure.tail(25)
                    count = str(int(pressure.sum())) if len(pressure)==25 and pressure.notna().all() else "미확인"
                    st.caption(f"◆ 워치리스트 매도압력 {count}일 / 25봉　·　{r.get('rs_label','지수 대비 RS')} "
                               + " / ".join(show(x,1) for x in (r.get("rs") or [None]))+"%p")
                    risk = p["risk"]
                    st.caption(f"손절 {show(risk.get('stop'))} ({'평단 기준 기본값' if risk.get('default') else '매수 일지 '+str(p.get('plan_date') or '날짜 미확인')})"
                               + f"　·　목표 {show(risk.get('target'))}　·　피벗 {show(r['pivot'])}")
                    if r["fills"] and not r.get("split"):
                        shown = sum(t["date"] in frame.tail(bars).index and bool(number(t.get("unit_price"))) for t in r["fills"])
                        if shown < len(r["fills"]):
                            st.caption(f"차트에 표시한 체결 {shown}/{len(r['fills'])}건 · 전체 기록은 아래 체결 내역에서 확인")
                    if show_dots:
                        known = frame.blue_dot.tail(bars)
                        last_dot = known.iloc[-1]
                        status = "미확인" if pd.isna(last_dot) else "발생" if last_dot else "없음"
                        st.caption(f"RS 블루닷 기준일 {status} · 기간 중 {int(known.sum())}봉 · 판정 가능 {known.count()}/{len(known)}봉"
                                   + (f" · 비교 {r['blue_dot_benchmark']}" if r.get("blue_dot_benchmark") else " · 지수 미확인"))
                    if r["patterns"]:
                        st.caption(" · ".join(r["patterns"]))
                    render_fills(r["fills"])
