"""Read-only sector observations. Network/file reads are injected by the app."""

import gzip
import hashlib
import io
import json
import math
import re
from collections import Counter
from datetime import date, datetime, timedelta, timezone

import requests
import streamlit as st


def checked(raw, expected):
    if not raw or hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError("게시 무결성 확인 필요")
    return raw


@st.cache_data(ttl=120, max_entries=8, show_spinner=False)
def core_source(key, run_id, _src):
    response = requests.get(
        f"https://api.github.com/repos/{_src['repo']}/commits",
        params={"sha": _src["branch"], "path": _src["root"] + "/latest/manifest.json", "per_page": 1},
        headers={"Authorization": "Bearer " + _src["token"]},
        timeout=(5, 15),
    )
    response.raise_for_status()
    return response.json()[0]["sha"]


def core_activity(src):
    # A restored branch can return to the same SHA and run ID. Read current ref
    # activity even on a warm run cache so restoration cannot inherit its proof.
    branch = src["branch"]
    response = requests.get(
        f"https://api.github.com/repos/{src['repo']}/activity",
        params={"ref": branch if branch.startswith("refs/heads/") else "refs/heads/" + branch,
                "direction": "desc", "per_page": 100},
        headers={"Authorization": "Bearer " + src["token"]},
        timeout=(5, 15),
    )
    response.raise_for_status()
    return response.json()


def _activity_tip(activities, meta):
    expected = meta["source_activity_id"]
    available = datetime.fromisoformat(meta["available_at"])
    window = [(datetime.fromisoformat(row["timestamp"]), row) for row in activities]
    window = sorted((step for step in window if step[0] >= available), key=lambda step: step[0])
    if not window or len({when for when, _ in window}) != len(window):
        return None
    when, source = window[0]
    if when != available or source["id"] != expected or source["after"] != meta["source_commit"]:
        return None
    if len({row["id"] for _, row in window}) != len(window):
        return None
    tip = source["after"]
    for _, row in window[1:]:
        if row["activity_type"] != "push" or row["before"] != tip:
            return None
        tip = row["after"]
    return tip


def _validate_observations(result, source):
    inputs, coverage, events = (result[key] for key in ("inputs", "coverage", "events"))
    if not all(isinstance(group, list) for group in (inputs, coverage, events)) or not inputs or not coverage:
        raise ValueError("게시 자료 필수 목록 누락")
    if inputs[-1] != source or any(
        not isinstance(meta, dict)
        or not all(isinstance(meta.get(key), str) and meta[key]
                   for key in ("source_commit", "source_run_id", "source_manifest_hash"))
        or "available_at" not in meta
        or not isinstance(meta["available_at"] or meta.get("observed_at"), str)
        for meta in inputs
    ):
        raise ValueError("입력 계보 불일치")
    for meta in inputs:
        timing = meta["available_at"] if meta["available_at"] is not None else meta["observed_at"]
        if datetime.fromisoformat(timing).utcoffset() is None:
            raise ValueError("입력 시각의 시간대 누락")

    def input_ref(value):
        return type(value) is int and 0 <= value < len(inputs)

    coverage_keys = {}
    covered_markets = set()
    for row in coverage:
        index, market, day = (row[key] for key in ("input", "market", "session_date"))
        if not input_ref(index) or market not in ("KR", "US") or not isinstance(row["quality"], str):
            raise ValueError("평가 범위 입력 참조 오류")
        if (index, market) in covered_markets:
            raise ValueError("입력별 중복 평가 범위")
        covered_markets.add((index, market))
        if day is not None:
            date.fromisoformat(day)
        prior = row.get("supersedes_input")
        if prior is not None and (not input_ref(prior) or (prior, market, day) not in coverage_keys):
            raise ValueError("평가 범위 이전 판본 참조 오류")
        coverage_keys[index, market, day] = len(coverage_keys)
    if {index for index, _, _ in coverage_keys} != set(range(len(inputs))):
        raise ValueError("입력별 평가 범위 누락")

    for event in events:
        index, market, day = (event[key] for key in ("input", "market", "session_date"))
        if not input_ref(index) or day is None or (index, market, day) not in coverage_keys:
            raise ValueError("관찰 입력 참조 오류")
        if not all(isinstance(event[key], str) for key in ("kind", "theme", "label", "quality", "persistence", "transition", "state")):
            raise ValueError("관찰 상태 형식 오류")
        if (event["kind"] not in ("A", "B", "C") or type(event["revision"]) is not int or event["revision"] < 1
                or event["condition"] is not None and type(event["condition"]) is not bool):
            raise ValueError("관찰 판본 형식 오류")
        evidence, summary = event["evidence"], event["summary"]
        if (not isinstance(evidence, dict) or not isinstance(summary, list) or len(summary) != 4
                or any(not isinstance(line, str) for line in summary)):
            raise ValueError("관찰 근거 형식 오류")
        if not isinstance(evidence["risk_flags"], list) or any(not isinstance(flag, str) for flag in evidence["risk_flags"]):
            raise ValueError("관찰 위험 상태 형식 오류")
        if event["kind"] == "A":
            now, daily = evidence.get("now"), evidence.get("one_session_change", {})
            if not isinstance(now, dict) or not isinstance(daily, dict):
                raise ValueError("섹터 비교 근거 누락")
            for value in (now.get("rs_delta_4w"), daily.get("median_rs")):
                if value is not None and (type(value) not in (int, float) or not math.isfinite(value)):
                    raise ValueError("섹터 비교 근거 형식 오류")
            if daily.get("median_rs") is not None and date.fromisoformat(evidence["previous_session"]) >= date.fromisoformat(day):
                raise ValueError("이전 세션 비교일 오류")
        if "volume_valid" in evidence and not {"volume_expanded", "candidate_total"} <= evidence.keys():
            raise ValueError("거래량 근거 누락")
        withdrawal = evidence.get("withdraws_input")
        if withdrawal is not None and (not input_ref(withdrawal) or (withdrawal, market, day) not in coverage_keys
                                       or coverage_keys[withdrawal, market, day] >= coverage_keys[index, market, day]):
            raise ValueError("철회 입력 참조 오류")
        if any(not isinstance(member.get(key), str) or not member[key]
               for member in evidence.get("candidates", ()) for key in ("track", "ticker")):
            raise ValueError("관찰 종목 식별자 오류")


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
    _validate_observations(result, man["source"])
    return result


def render(result, market, current=True, sectors=None, received_at=None):
    st.markdown("#### 시장 신호 연결")
    st.caption("기존 지표를 연결한 관찰 기록입니다. 매수 적격은 기존 종목 진단에서 확인하세요.")
    if received_at:
        st.caption(f"관찰 산출물 게시 시각 미확인 · 이 판본 화면 로드 {received_at}")
    market_coverage = [r for r in result["coverage"] if r["market"] == market]
    latest = max(market_coverage, key=lambda row: row["input"], default={})
    pending = not latest.get("evaluated")
    if latest and pending:
        source = result["inputs"][latest["input"]]
        timing = (
            f"코어 이용 가능 {source['available_at']}" if source["available_at"]
            else f"푸시에서 존재 확인 {source.get('observed_at', '미확인')}"
        )
        last_evaluated = latest.get("last_evaluated_session")
        previous = f" · 마지막 평가 거래일 {last_evaluated}" if last_evaluated else ""
        reason = latest.get("reason") or latest["quality"]
        st.warning(f"최신 판본 평가 보류 · {reason} · {timing}{previous}")
    coverage = {r["session_date"]: r for r in market_coverage if r["session_date"]}
    if not coverage:
        st.info("거래일 미확인 · 평가할 수 없습니다.")
        return
    end = max(coverage)
    if latest.get("session_date") and latest["session_date"] < end and not pending:
        timestamp = result["inputs"][latest["input"]]["available_at"]
        st.caption(f"최신 수신 코어의 거래일 {latest['session_date']} · 이용 가능 {timestamp}")
    weeks = st.radio("조회 기간", [1, 2, 4], index=2, horizontal=True, format_func=lambda n: f"{n}주")
    start = (date.fromisoformat(end) - timedelta(weeks=weeks)).isoformat()
    days = {day: r for day, r in coverage.items() if start < day <= end}
    st.caption("게시가 확인된 거래일 " + " · ".join(sorted(days)))
    last = coverage[end]
    meta = result["inputs"][last["input"]]
    st.caption(f"거래일 {end} · 코어 이용 가능 {meta['available_at']} · {last['quality']}")
    rows = [
        e
        for e in result["events"]
        if e["market"] == market and e["session_date"] in days
    ]
    if not pending:
        counts = Counter(r["transition"] for r in rows if r["session_date"] == end and r["input"] == last["input"])
        st.write(f"최근 거래일 · 새 관찰 {counts['신규']} · 유지 {counts['유지']} · 종료 {counts['종료']} · 철회 {counts['철회']}")
    if any(r["quality"] != "정상" for r in days.values()):
        st.caption("자료가 부족한 비교 조건은 평가 보류입니다.")
    if not rows and not pending:
        st.info(
            "평가 가능한 조건에서 관찰 이벤트 없음"
            if last.get("evaluated")
            else "데이터 부족으로 평가하지 못했습니다."
        )
    if not rows:
        return
    label = st.selectbox(
        "관찰 섹터 또는 지수",
        sorted({(r["theme"], r["label"]) for r in rows}),
        format_func=lambda k: " · ".join(filter(None, k)),
    )
    choices = sorted(
        (r for r in rows if (r["theme"], r["label"]) == label),
        key=lambda e: (e["session_date"], e["revision"], e["kind"]),
        reverse=True,
    )
    r = st.selectbox(
        "관찰 기록", choices,
        format_func=lambda e: f"{e['session_date']} · {e['kind']} · 판본 {e['revision']} · {e['transition']}",
    )
    evidence = r["evidence"]
    state = {True: "조건 충족", False: "조건 해제", None: "조건 평가 보류"}[r["condition"]]
    st.caption(f"{r['state']} · {state}")
    if (withdrawn := evidence.get("withdraws_input")) is not None:
        st.caption(f"같은 거래일의 앞선 관찰을 철회했습니다. 앞선 코어 이용 가능 {result['inputs'][withdrawn]['available_at']}")
    for heading, line in zip(
        ("관측 사실", "함께 볼 근거와 반대 근거", "대표성 한계", "다음 거래일"), r["summary"]
    ):
        st.markdown(f"**{heading}**  \n{line}")
    st.caption(
        f"당시 코어 이용 가능 {result['inputs'][r['input']]['available_at']} · 판본 {r['revision']} · {r['quality']} · {r['persistence']}"
    )
    if (verified_at := result["inputs"][r["input"]].get("evidence_at")) is not None:
        st.caption(f"계보 확인 {verified_at}")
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
    current = current and not pending and r["input"] == len(result["inputs"]) - 1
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
                f"현재 게시 {r['session_date']} · 중앙 RS {latest['median_rs']}점 · "
                f"통과 {latest['passed_cnt']}/{latest['univ_total']}종목 · 기존 적격 {latest['actionable_cnt']}종목"
            )
    if current and evidence.get("candidates"):
        return st.selectbox(
            "현재 게시 종목 상세", [None] + [(m["track"], m["ticker"]) for m in evidence["candidates"]],
            format_func=lambda candidate: f"{candidate[1]} · {candidate[0]}" if candidate else "선택",
        )


def panel(src, core, market, read, cached_read, core_errors, sectors=None):
    key = json.dumps({k: v for k, v in src.items() if k != "token"}, sort_keys=True)
    memory = ("market-intelligence", key)
    reception = ("market-intelligence-reception", key)
    try:
        core_run = core.get("run_id")
        pointer = cached_read(key, core_run, "market_intelligence/latest.json", src)
        if not pointer and memory in st.session_state:
            raise ValueError("이전 정상 자료")
        if not pointer:
            st.caption("시장 신호 연결 게시물 없음")
            return
        pointer = json.loads(pointer)
        result = load_run(
            key,
            None,
            pointer["rule"],
            pointer["run_id"],
            pointer["manifest_sha256"],
            lambda p: read(src, p),
        )
        last_received = st.session_state.get(reception)
        if not last_received or last_received[0] != pointer["run_id"]:
            st.session_state[reception] = (pointer["run_id"], datetime.now(timezone.utc).isoformat(timespec="seconds"))
        st.session_state[memory] = result
    except Exception:
        result = st.session_state.get(memory)
        if not result:
            st.warning("관찰 게시 자료를 검증할 수 없습니다.")
            return
        current = False
    else:
        current = _matches_core(key, src, core, core_errors, result["inputs"][-1], cached_read)
    if not current:
        st.warning("이전 정상 자료만 표시 중 · 현재 코어와 혼합 비교를 보류합니다.")
    try:
        return render(result, market, current, sectors, st.session_state.get(reception, (None, None))[1])
    except (KeyError, ValueError, TypeError, IndexError):
        st.warning("관찰 게시 형식 확인 필요")


def _matches_core(key, src, core, errors, meta, cached_read):
    run = core.get("run_id")
    if errors or not run or run != meta["source_run_id"] or not meta["available_at"]:
        return False
    if src["mode"] != "github" or not meta.get("source_activity_id") or not meta.get("source_manifest_commit"):
        return False
    try:
        # Compare the observed activity first, then verify that later ordinary
        # pushes left the manifest untouched at the independently pinned tip.
        tip = _activity_tip(core_activity(src), meta)
        if not tip:
            return False
        commit = core_source(key, tip, dict(src, branch=tip))
        if commit != meta["source_manifest_commit"]:
            return False
        raw = cached_read(key, commit, "latest/manifest.json", dict(src, branch=commit))
        return bool(raw and hashlib.sha256(raw).hexdigest() == meta["source_manifest_hash"] and json.loads(raw) == core)
    except (OSError, ValueError, TypeError, KeyError, IndexError, RuntimeError, requests.RequestException):
        return False
