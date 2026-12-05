"""Read-only sector observations. Network/file reads are injected by the app."""

import gzip
import hashlib
import io
import json
import re
import subprocess
from collections import Counter
from datetime import date, timedelta

import requests
import streamlit as st


def checked(raw, expected):
    if not raw or hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError("게시 무결성 확인 필요")
    return raw


@st.cache_data(ttl=120, max_entries=8, show_spinner=False)
def core_source(key, run_id, _src):
    if _src["mode"] == "local":
        return subprocess.check_output(
            ["git", "-C", _src["dir"], "log", "-1", "--format=%H", "--", "latest/manifest.json"], text=True
        ).strip()
    response = requests.get(
        f"https://api.github.com/repos/{_src['repo']}/commits",
        params={"sha": _src["branch"], "path": _src["root"] + "/latest/manifest.json", "per_page": 1},
        headers={"Authorization": "Bearer " + _src["token"]},
        timeout=(5, 15),
    )
    response.raise_for_status()
    return response.json()[0]["sha"]


@st.cache_data(max_entries=4, ttl=300, show_spinner=False)
def load_run(key, commit, rule, run, manifest_sha, _read):
    if rule != "connections-v1" or not re.fullmatch("[0-9a-f]{32}", run):
        raise ValueError("지원하지 않는 게시 버전")
    path = "market_intelligence/runs/" + run + "/"
    man = json.loads(checked(_read(path + "manifest.json"), manifest_sha))
    if (man["schema"], man["rule"], man["run_id"]) != (1, rule, run):
        raise ValueError("게시 식별자 불일치")
    raw = checked(_read(path + "events.json.gz"), man["events_sha256"])
    if len(raw) != man["events_bytes"] or len(raw) > 8_000_000:
        raise ValueError("게시 크기 오류")
    with gzip.GzipFile(fileobj=io.BytesIO(raw)) as f:
        data = f.read(64_000_001)
    if len(data) > 64_000_000:
        raise ValueError("게시 크기 한도 초과")
    result = json.loads(data)
    if result["inputs"][-1] != man["source"]:
        raise ValueError("입력 계보 불일치")
    return result


def render(result, market, current=True, sectors=None):
    st.markdown("#### 시장 신호 연결")
    st.caption("기존 지표를 연결한 관찰 기록입니다. 매수 적격은 기존 종목 진단에서 확인하세요.")
    coverage = {
        r["session_date"]: r for r in result["coverage"] if r["market"] == market and r["session_date"]
    }
    if not coverage:
        st.info("거래일 미확인 · 평가할 수 없습니다.")
        return
    end = max(coverage)
    weeks = st.radio("조회 기간", [1, 2, 4], index=2, horizontal=True, format_func=lambda n: f"{n}주")
    start = (date.fromisoformat(end) - timedelta(weeks=weeks)).isoformat()
    days = {day: r for day, r in coverage.items() if start < day <= end}
    st.caption("게시가 확인된 거래일 " + " · ".join(sorted(days)))
    last = coverage[end]
    meta = result["inputs"][last["input"]]
    st.caption(f"거래일 {end} · 게시 {meta['available_at']} · {last['quality']}")
    rows = [
        e
        for e in result["events"]
        if e["market"] == market
        and e["session_date"] in days
        and days[e["session_date"]]["input"] == e["input"]
    ]
    counts = Counter(r["transition"] for r in rows if r["session_date"] == end)
    st.write(f"최근 거래일 · 새 관찰 {counts['신규']} · 유지 {counts['유지']} · 종료 {counts['종료']}")
    if any(r["quality"] != "정상" for r in days.values()):
        st.caption("자료가 부족한 비교 조건은 평가 보류입니다.")
    if not rows:
        st.info(
            "평가 가능한 조건에서 관찰 이벤트 없음"
            if last.get("evaluated")
            else "데이터 부족으로 평가하지 못했습니다."
        )
        return
    label = st.selectbox(
        "관찰 섹터 또는 지수",
        sorted({(r["theme"], r["label"]) for r in rows}),
        format_func=lambda k: " · ".join(filter(None, k)),
    )
    choices = [r for r in reversed(rows) if (r["theme"], r["label"]) == label]
    r = st.selectbox(
        "관찰 기록", choices, format_func=lambda e: f"{e['session_date']} · {e['kind']} · {e['transition']}"
    )
    evidence = r["evidence"]
    state = {True: "조건 충족", False: "조건 해제", None: "조건 평가 보류"}[r["condition"]]
    st.caption(f"{r['state']} · {state}")
    for heading, line in zip(
        ("관측 사실", "함께 볼 근거와 반대 근거", "대표성 한계", "다음 거래일"), r["summary"]
    ):
        st.markdown(f"**{heading}**  \n{line}")
    st.caption(
        f"당시 게시 {result['inputs'][r['input']]['available_at']} · 판본 {r['revision']} · {r['quality']} · {r['persistence']}"
    )
    if r["kind"] == "A":
        daily = evidence.get("one_session_change", {}).get("median_rs")
        if daily is not None:
            st.caption(f"당일 문맥 · {evidence['previous_session']} 대비 게시 중앙 RS {daily:+g}점")
        context = evidence["now"].get("rs_delta_4w")
        if context is not None:
            st.caption(f"기존 4주 RS 변화 {context:+g}점 · 현재 모집단 기준")
    st.write("기존 위험 상태 · " + (" / ".join(evidence["risk_flags"]) or "확인된 플래그 없음"))
    if "volume_valid" in evidence:
        st.write(
            f"후보 중 거래량 확장 {evidence['volume_expanded']}/{evidence['volume_valid']}종목 · 후보 전체 {evidence['candidate_total']}종목"
        )
    if current and sectors is not None and r["kind"] in ("A", "B"):
        selected = sectors[
            (sectors["market"] == market)
            & (sectors["level"] == "sector")
            & (sectors["macro_theme"] == label[0])
            & (sectors["sector"] == label[1])
        ]
        if len(selected) == 1:
            latest = selected.iloc[0]
            st.write(
                f"현재 게시 {end} · 중앙 RS {latest['median_rs']}점 · "
                f"통과 {latest['passed_cnt']}/{latest['univ_total']}종목 · 기존 적격 {latest['actionable_cnt']}종목"
            )
    if current and evidence.get("candidates"):
        return st.selectbox("현재 게시 종목 상세", [""] + [m["ticker"] for m in evidence["candidates"]])


def panel(src, core, market, read, cached_read, core_errors, sectors=None):
    key = json.dumps({k: v for k, v in src.items() if k != "token"}, sort_keys=True)
    memory = ("market-intelligence", key)
    try:
        pointer = cached_read(key, core["run_id"], "market_intelligence/latest.json", src)
        if not pointer and memory in st.session_state:
            raise ValueError("이전 정상 자료")
        if not pointer:
            st.caption("시장 신호 연결 게시물 없음")
            return
        pointer = json.loads(pointer)
        commit = core_source(key, core["run_id"], src)
        result = load_run(
            key,
            commit,
            pointer["rule"],
            pointer["run_id"],
            pointer["manifest_sha256"],
            lambda p: read(src, p),
        )
        meta = result["inputs"][-1]
        current = (
            not core_errors and commit == meta["source_commit"] and core["run_id"] == meta["source_run_id"]
        )
        if current:
            raw = cached_read(key, commit, "latest/manifest.json", dict(src, branch=commit))
            current = bool(
                raw
                and hashlib.sha256(raw).hexdigest() == meta["source_manifest_hash"]
                and json.loads(raw) == core
            )
        st.session_state[memory] = result
    except Exception:
        result = st.session_state.get(memory)
        if not result:
            st.warning("관찰 게시 자료를 검증할 수 없습니다.")
            return
        current = False
    if not current:
        st.warning("이전 정상 자료만 표시 중 · 현재 코어와 혼합 비교를 보류합니다.")
    try:
        return render(result, market, current, sectors)
    except (KeyError, ValueError, TypeError, IndexError):
        st.warning("관찰 게시 형식 확인 필요")
