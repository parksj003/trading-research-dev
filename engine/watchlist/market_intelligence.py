"""Capture verified observations from pinned core publications."""

import argparse
import csv
import gzip
import hashlib
import io
import json
import math
import os
import re
import subprocess
import tempfile
from collections import Counter, defaultdict
from datetime import datetime, time, timedelta, timezone
from functools import lru_cache
from heapq import heappop, heappush
from itertools import groupby
from pathlib import Path
from zoneinfo import ZoneInfo

from pandas import isna

from .session_calendar import get_calendar

TRACKS = {"KR": ("KOSPI", "KOSDAQ"), "US": ("NASDAQ100", "SP500")}
CORE_PATH = "watchlist/published/latest/"
RULE = "connections-v1"
CONFIG = {"version": 1, "lag": 5, "volume_ratio_min": 1.5, "rs_baseline_min": 90}
calendar = lru_cache(maxsize=2)(get_calendar)


def encode(value):
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def instant(value):
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.utcoffset() is None:
        raise ValueError("timezone required")
    return stamp.astimezone(timezone.utc)


def number(value):
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError):
        return None


def flag(value):
    return {"true": True, "false": False}.get(str(value).lower())


@lru_cache(maxsize=4096)
def offset(market, day, count):
    return calendar(market).session_offset(day, count).date().isoformat()


def _validate_receipt(receipt):
    before = receipt.get("before")
    if (
        not re.fullmatch("[0-9a-f]{40}", receipt["after"])
        or (before is not None and not re.fullmatch("[0-9a-f]{40}", before))
        or receipt["activity_type"] not in ("push", "force_push")
        or receipt["ref"] != "refs/heads/main"
    ):
        raise ValueError("invalid publication receipt")


def _read_core(repo, commit, name):
    return subprocess.check_output(["git", "-C", repo, "show", f"{commit}:{CORE_PATH}{name}"])


def source(repo, receipt, *, manifest_bytes=None, availability_proven=None):
    _validate_receipt(receipt)
    commit = receipt["after"]
    raw = manifest_bytes if manifest_bytes is not None else _read_core(repo, commit, "manifest.json")
    man = json.loads(raw)
    when = instant(receipt["timestamp"])
    if instant(man["generated_at"]) > when or not man["run_id"]:
        raise ValueError("invalid source chronology")
    if availability_proven is None:
        known, previous = _prior_manifest(repo, receipt.get("before"))
        availability_proven = known and previous != raw
    meta = dict(
        source_commit=commit,
        source_manifest_hash=digest(raw),
        source_run_id=man["run_id"],
        publication_ref=receipt["ref"],
        generated_at=man["generated_at"],
        available_at=when.isoformat() if availability_proven else None,
        as_of=man["as_of"],
    )
    if meta["available_at"] is None:
        meta["observed_at"] = when.isoformat()
    if "config_hash" in man:
        meta["source_config_hash"] = man["config_hash"]
    if receipt.get("before"):
        meta["source_previous_commit"] = receipt["before"]
    if receipt.get("id") is not None:
        meta["source_activity_id"] = receipt["id"]
        meta["source_manifest_commit"] = subprocess.check_output(
            ["git", "-C", repo, "log", "-1", "--format=%H", commit, "--", CORE_PATH + "manifest.json"], text=True,
        ).strip()
    if "evidence_at" in receipt:
        meta["evidence_at"] = instant(receipt["evidence_at"]).isoformat()
    if "first_observed_at" in receipt:
        meta["first_observed_at"] = receipt["first_observed_at"]
    return meta, _core_files(repo, commit, man)


def _core_files(repo, commit, man):
    files = {}
    for name in ("summary.json", "sectors.csv", "candidates.csv"):
        data = _read_core(repo, commit, name)
        spec = man["files"][name]
        if len(data) != spec["bytes"] or digest(data) != spec["sha256"]:
            raise ValueError(f"source integrity failure: {name}")
        if name.endswith(".csv"):
            reader = csv.DictReader(io.StringIO(data.decode("utf-8-sig")))
            rows = list(reader)
            if (
                len(reader.fieldnames or []) != len(set(reader.fieldnames or []))
                or len(rows) != spec["rows"]
                or any(None in r or None in r.values() for r in rows)
            ):
                raise ValueError(f"invalid source rows: {name}")
            files[name] = rows
        else:
            files[name] = json.loads(data)
    summary = files["summary.json"]
    if summary["d_str"] != man["d_str"] or any(
        k in summary and summary[k] != man.get(k) for k in ("run_id", "config_hash")
    ):
        raise ValueError("manifest / summary mismatch")
    return files


@lru_cache(maxsize=4096)
def _session_close(market, day):
    if market == "KR":
        from .trend_watchlist import session_ready_times

        ready = session_ready_times([day], market).iloc[0]
        return None if isna(ready) else (ready - timedelta(minutes=5)).to_pydatetime()
    return calendar(market).session_close(day)


def _market_session(meta, market):
    days = {meta["as_of"].get(t) for t in TRACKS[market]}
    if None in days or "" in days:
        return None, "트랙 거래일 미확인"
    if len(days) != 1:
        return None, "트랙 거래일 불일치"
    day = days.pop()
    cal = calendar(market)
    if not cal.is_session(day):
        return None, "거래소 세션 미확인"
    close = _session_close(market, day)
    if close is None:
        return None, "장 마감 시각 미확인"
    if close + timedelta(minutes=5) > instant(meta["generated_at"]):
        return None, "장 마감 또는 봉 확정 대기"
    return day, None


def _latest_ready_session(market, generated_at):
    now = instant(generated_at)
    zone = ZoneInfo("Asia/Seoul" if market == "KR" else "America/New_York")
    cal = calendar(market)
    day = cal.date_to_session(now.astimezone(zone).date().isoformat(), direction="previous").date().isoformat()
    close = _session_close(market, day)
    if close is None:
        return None
    return day if close + timedelta(minutes=5) <= now else offset(market, day, -1)


def _weekday_clock_reference(market, generated_at):
    # Match the published core weekday diagnostic. Its value is checked separately
    # from the authoritative exchange session and is allowed to name a holiday.
    local = instant(generated_at).astimezone(ZoneInfo("Asia/Seoul" if market == "KR" else "America/New_York"))
    close = time(15, 35) if market == "KR" else time(16, 5)
    day = local.date() - timedelta(days=local.time() < close)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day.isoformat()


def snapshot(meta, files, market):
    day, _ = _market_session(meta, market)
    if not day:
        return None
    summary = files["summary.json"]
    regimes = summary["regimes"]
    tracks = TRACKS[market]
    rows = [r for r in files["candidates.csv"] if r["market"] == market]
    sectors = {}
    for row in files["sectors.csv"]:
        if row["market"] == market and row["level"] == "sector":
            key = (row["macro_theme"], row["sector"])
            if key in sectors:
                raise ValueError("duplicate sector")
            sectors[key] = row
    ok = {}
    ready_day = _latest_ready_session(market, meta["generated_at"])
    reference_day = _weekday_clock_reference(market, meta["generated_at"])
    track_counts = Counter(row["sub_market"] for row in rows)
    for track in tracks:
        obs = summary.get("price_observation", {}).get("tracks", {}).get(track, {})
        reference = obs.get("clock_reference_date")
        # The core diagnostic follows a weekday clock. The exchange calendar resolves
        # holidays and early closes while the benchmark and candidate dates still apply.
        diagnostic_consistent = reference == reference_day and obs.get("session_unconfirmed") is (reference != day)
        ok[track] = (
            ready_day == regimes.get(track, {}).get("as_of") == day == obs.get("benchmark_as_of")
            and diagnostic_consistent
            and regimes[track].get("regime_quality") == "ok"
            and obs.get("candidate_rows") == track_counts[track]
        )
    for index, row in enumerate(rows):
        ticker = _ticker_key(market, row.get("ticker"))
        if ticker is None or ticker != row["ticker"]:
            rows[index] = dict(row, ticker=ticker)
    keys = [(row["sub_market"], row["ticker"]) for row in rows if row["ticker"]]
    if len(keys) != len(set(keys)) or any(row["sub_market"] not in tracks for row in rows):
        raise ValueError("invalid candidate identity")
    return dict(meta=meta, market=market, day=day, regimes=regimes, ok=ok, sectors=sectors, rows=rows)


def _ticker_key(market, value):
    if not isinstance(value, str):
        return None
    code = value.strip().upper()
    if code in ("NAN", "NONE", "NULL", "N/A"):
        return None
    if market == "KR" and re.fullmatch(r"[A-Z0-9]{1,6}", code):
        return code.zfill(6)
    if market == "US" and re.fullmatch(r"[A-Z0-9][A-Z0-9.-]{0,19}", code):
        return code.replace(".", "-")
    return None


def fresh(row, day):
    return (
        bool(row["ticker"])
        and row["as_of"] == day
        and flag(row.get("is_stale_price")) is False
        and number(row.get("stale_bars")) == 0
    )


def sector_values(row):
    return {
        k: number(row.get(k))
        for k in (
            "median_rs",
            "passed_cnt",
            "univ_total",
            "pct_above_50dma",
            "sub_rank",
            "sector_power",
            "actionable_cnt",
            "rs_delta_4w",
        )
    }


def observations(s, prev, earlier_sectors=()):
    day, market = s["day"], s["market"]
    lag = offset(market, day, -CONFIG["lag"])
    sectors = s["sectors"]
    for theme, sector in sorted(set(sectors) | set((prev or {}).get("sectors", ())) | set(earlier_sectors)):
        key = (theme, sector)
        now = sector_values(sectors.get(key, {}))
        old = sector_values((prev or {}).get("sectors", {}).get(key, {}))
        rows = [r for r in s["rows"] if (r["macro_theme"], r["sector"]) == key]
        valid = [r for r in rows if fresh(r, day) and s["ok"][r["sub_market"]]]
        ratios = [v for r in valid if (v := number(r.get("vol_ratio_50d"))) is not None]
        risks = sorted({r.get("setup_stage", "") for r in valid if "과열" in r.get("setup_stage", "")})
        regimes = {t: s["regimes"].get(t, {}).get("regime") if s["ok"][t] else None for t in TRACKS[market]}
        context = dict(
            risk_flags=risks + [t + " 시장 약세" for t in regimes if regimes[t] == "RISK_OFF"],
            regimes=regimes,
            volume_expanded=sum(v >= CONFIG["volume_ratio_min"] for v in ratios),
            volume_valid=len(ratios),
            candidate_total=len(rows),
            now=now,
            previous=old,
        )
        members = [
            dict(
                ticker=r["ticker"],
                track=r["sub_market"],
                selected=flag(r.get("selected")),
                actionable=flag(r.get("is_actionable")),
                rs=number(r.get("rs_score")),
                rs_high=flag(r.get("rs_line_new_high")),
            )
            for r in valid
        ]
        context["candidates"] = members
        context["candidate_valid"] = len(valid)
        context["risk_management"] = {t: s["regimes"].get(t, {}).get("signal_light") for t in TRACKS[market]}
        limitation = "전체 구성·분류 이력 미확인"
        missing_sector = key not in sectors
        if missing_sector:
            limitation += " · 이번 게시에 같은 섹터 분류 없음"
        if old["univ_total"] is not None and old["univ_total"] != now["univ_total"]:
            limitation += " · 모집단 분모 변경"
        if prev and any(k[1] == sector and k[0] != theme for k in prev["sectors"]):
            limitation += " · 분류 변경 가능"
        condition = None
        if (
            prev
            and all(prev["ok"].values())
            and all(s["ok"].values())
            and all(x[k] is not None for k in ("median_rs", "passed_cnt", "univ_total") for x in (old, now))
        ):
            condition = now["median_rs"] > old["median_rs"] and now["passed_cnt"] > old["passed_cnt"]
        yield ("A", theme, sector), condition, dict(context, comparison=lag, limit=limitation)
        strong = sorted(
            {m["ticker"] for m in members if m["rs_high"] is True and regimes[m["track"]] == "RISK_OFF"}
        )
        certain = (
            all(s["ok"].values())
            and len(valid) == len(rows)
            and all(m["rs_high"] is not None and regimes[m["track"]] for m in members)
        )
        condition = None if missing_sector else True if len(strong) >= 2 else False if certain else None
        yield (
            ("B", theme, sector),
            condition,
            dict(
                context,
                strong=strong,
                comparison=day,
                limit="후보 표본 내 동반 강세 · 전체 산업 대표성 미확인"
                + (" · 이번 게시에 같은 섹터 분류 없음" if missing_sector else ""),
            ),
        )
    for track in TRACKS[market]:

        def values(snap):
            r = (snap or {}).get("regimes", {}).get(track, {})
            return {
                k: number(r.get(k))
                for k in ("benchmark_close", "pct_above_50dma", "breadth_valid_count", "breadth_total")
            } | {"valid": r.get("breadth_valid") is True}

        now, old = values(s), values(prev)
        condition = ret = change = None
        if (
            s["ok"][track]
            and prev
            and prev["ok"][track]
            and all(
                x["valid"]
                and all(x[k] is not None for k in x if k != "valid")
                and x["benchmark_close"] > 0
                and 0 < x["breadth_valid_count"] <= x["breadth_total"]
                for x in (old, now)
            )
        ):
            ret = (now["benchmark_close"] / old["benchmark_close"] - 1) * 100
            change = now["pct_above_50dma"] - old["pct_above_50dma"]
            condition = ret > 0 and change < 0
        yield (
            ("C", "", track),
            condition,
            dict(
                now=now,
                previous=old,
                comparison=lag,
                index_return=ret,
                breadth_change=change,
                limit="50일선 상회율 유효 표본 기준",
                risk_flags=[s["regimes"].get(track, {}).get("signal_light") or "국면 미확인"],
            ),
        )


def summarize(kind, d, day):
    now, old = d["now"], d["previous"]

    def fmt(value):
        return "미확인" if value is None else f"{value:g}"

    def pass_rate(values):
        count, total = values["passed_cnt"], values["univ_total"]
        return None if count is None or not total else 100 * count / total

    if kind == "A":
        fact = (
            f"게시 RS 중앙값 {fmt(old['median_rs'])} → {fmt(now['median_rs'])}점, "
            f"통과 {fmt(old['passed_cnt'])}/{fmt(old['univ_total'])} → {fmt(now['passed_cnt'])}/{fmt(now['univ_total'])}종목"
        )
        breadth = [x["pct_above_50dma"] for x in (old, now)]
        delta = None if None in breadth else breadth[1] - breadth[0]
        counter = (
            f"50일선 상회율 변화 {fmt(delta)}%p · 순위 {fmt(old['sub_rank'])} → {fmt(now['sub_rank'])}위 · "
            f"Power {fmt(old['sector_power'])} → {fmt(now['sector_power'])}점 · 기존 적격 {fmt(now['actionable_cnt'])}종목 · "
            f"통과율 {fmt(pass_rate(old))} → {fmt(pass_rate(now))}%"
        )
        follow = "다음 세션에도 RS와 통과 종목 수가 함께 개선되는지 확인"
    elif kind == "B":
        fact = f"종목별 약세 국면에서 RS 신고가 {len(d['strong'])}/{d['candidate_total']}종목 " + ", ".join(
            d["strong"]
        )
        counter = (
            f"신고가·약세 동시 확인 외 후보 {d['candidate_total'] - len(d['strong'])}종목 · 트랙별 국면 "
            + ", ".join(f"{k} {v or '미확인'}" for k, v in d["regimes"].items())
        )
        follow = "다음 세션의 종목별 국면과 RS 신고가 재확인"
    else:
        fact = f"지수 수익률 {fmt(d['index_return'])}% · 50일선 상회율 변화 {fmt(d['breadth_change'])}%p"
        counter = (
            f"지수 종가 {fmt(old['benchmark_close'])} → {fmt(now['benchmark_close'])} · "
            f"50일선 상회율 {fmt(old['pct_above_50dma'])} → {fmt(now['pct_above_50dma'])}% · Breadth 유효 표본 "
        ) + " → ".join(f"{fmt(x['breadth_valid_count'])}/{fmt(x['breadth_total'])}종목" for x in (old, now))
        follow = "다음 세션에도 지수와 참여 방향이 엇갈리는지 확인"
    return [f"{d['comparison']} ~ {day} · {fact}", counter, d["limit"], follow]


def _inputs_as_known(publications, inputs):
    waiting = []
    for meta, files in publications:
        push_time = _input_time(meta)
        index = len(inputs)
        inputs.append(meta)
        while waiting and waiting[0][0] <= push_time:
            _, earlier, data = heappop(waiting)
            yield earlier, inputs[earlier], data
        known = instant(meta["evidence_at"]) if "evidence_at" in meta else push_time
        if known > push_time:
            heappush(waiting, (known, index, files))
        else:
            yield index, meta, files
    while waiting:
        _, index, files = heappop(waiting)
        yield index, inputs[index], files


def _phase_checkpoint(snapshots, states, market_coverage, segments, gaps):
    saved_snapshots, saved_states, saved_coverage = [], [], []
    for market in TRACKS:
        history = snapshots[market]
        if history:
            last_day = max(history)
            start = offset(market, last_day, -CONFIG["lag"])
            for day, snapshot_data in history.items():
                if day >= start:
                    comparison = {key: snapshot_data[key] for key in ("day", "meta", "ok", "regimes")}
                    comparison["sectors"] = list(snapshot_data["sectors"].values())
                    saved_snapshots.append([market, day, comparison])
            state_start = offset(market, last_day, -2)
            for key, past in states[market].items():
                recent = {day: value for day, value in past.items() if day >= state_start}
                if recent:
                    saved_states.append([market, list(key), recent])
        if market_coverage[market]:
            saved_coverage.append(market_coverage[market][max(market_coverage[market])])
    return dict(snapshots=saved_snapshots, states=saved_states, coverage=saved_coverage, segments=segments, gaps=gaps)


def evaluate(publications, *, phase_prior=None, gap_reason=None):
    phase = phase_prior is not None
    prior = phase_prior or {}
    checkpoint = prior.get("phase_checkpoint", {})
    snapshots = defaultdict(dict)
    states = defaultdict(lambda: defaultdict(dict))
    market_coverage = defaultdict(dict)
    last_evaluated = {}
    for market, day, data in checkpoint.get("snapshots", ()):
        snapshots[market][day] = dict(data, sectors={(row["macro_theme"], row["sector"]): row for row in data["sectors"]})
    for market, key, days in checkpoint.get("states", ()):
        states[market][tuple(key)] = dict(days)
    for row in checkpoint.get("coverage", ()):
        market_coverage[row["market"]][row["session_date"]] = row
    for row in prior.get("coverage", ()):
        if row.get("last_evaluated_session"):
            last_evaluated[row["market"]] = row["last_evaluated_session"]
    segments = dict(checkpoint.get("segments", {}))
    gaps = dict(checkpoint.get("gaps", {}))
    events, coverage, inputs, samples = (list(prior.get(k, ())) for k in ("events", "coverage", "inputs", "comparison_samples"))
    for index, meta, files in _inputs_as_known(publications, inputs):
        for market in TRACKS:
            verified = meta["available_at"] is not None or phase and bool(meta.get("verified_at"))
            s = snapshot(meta, files, market) if verified else None
            if not s:
                reason = _market_session(meta, market)[1] if verified else "코어 최초 이용 시각 미확인"
                if phase:
                    snapshots[market].clear()
                    states[market].clear()
                    gaps[market] = reason
                coverage.append(
                    dict(market=market, session_date=None, quality="미확인", input=index, evaluated=0,
                         reason=reason, last_evaluated_session=last_evaluated.get(market))
                )
                continue
            day = s["day"]
            history = snapshots[market]
            gap = None
            if phase:
                pending_gap = gaps.pop(market, None)
                gap = gap_reason or pending_gap
                last = max(history, default=None)
                if last and day not in (last, offset(market, last, 1)):
                    gap = gap or "연속 거래일 관찰 공백"
                if not all(s["ok"].values()):
                    gap = gap or "트랙 가격 기준 미확인"
                    gaps[market] = "앞선 트랙 가격 기준 미확인"
                if gap:
                    history.clear()
                    states[market].clear()
                if gap or market not in segments:
                    segments[market] = index
            previous_revision = history.get(day)
            previous_coverage = market_coverage[market].get(day, {})
            rev = 1 + previous_coverage.get("revision", 0)
            if all(s["ok"].values()) or not previous_revision or not all(previous_revision["ok"].values()):
                history[day] = s
            baseline = history.get(offset(market, day, -CONFIG["lag"]))
            yesterday = history.get(offset(market, day, -1))
            earlier_sectors = set((yesterday or {}).get("sectors", ())) | set((previous_revision or {}).get("sectors", ()))
            for (kind, theme, label), past in states[market].items():
                if kind in ("A", "B") and (theme, label) not in s["sectors"]:
                    through_today = max((date for date in past if date <= day), default=None)
                    if through_today and (
                        past[through_today].get("active")
                        or through_today == day and past[through_today].get("withdrawal_input") is not None
                    ):
                        earlier_sectors.add((theme, label))
            results = list(observations(s, baseline, earlier_sectors))
            unknown = sum(hit is None for _, hit, _ in results)
            evaluated = len(results) - unknown
            if evaluated:
                last_evaluated[market] = max(day, last_evaluated.get(market, day))
            record = dict(
                market=market,
                session_date=day,
                revision=rev,
                input=index,
                quality="지연" if not all(s["ok"].values()) else "부분 확인" if unknown else "정상",
                supersedes_input=None if gap else previous_coverage.get("input"),
                unknown=unknown,
                evaluated=evaluated,
                last_evaluated_session=last_evaluated.get(market),
                unverified=[list(key) for key, hit, _ in results if hit is None],
            )
            if gap:
                record["gap_before"] = gap
            if phase and baseline is None:
                record["period_comparison_pending"] = True
            if phase and not evaluated:
                record["reason"] = "확정 가격 또는 비교 근거 부족"
            coverage.append(record)
            market_coverage[market][day] = record
            for key, hit, evidence in results:
                kind, theme, label = key
                evidence["comparison_commit"] = (
                    meta["source_commit"]
                    if kind == "B"
                    else baseline["meta"]["source_commit"]
                    if baseline
                    else None
                )
                if kind == "A" and yesterday and all(yesterday["ok"].values()):
                    prior = sector_values(yesterday["sectors"].get((theme, label), {}))
                    evidence["previous_session"] = yesterday["day"]
                    evidence["one_session_change"] = {
                        k: evidence["now"][k] - value
                        for k, value in prior.items()
                        if value is not None and evidence["now"][k] is not None
                    }
                identity = digest(encode([RULE, market, *key, segments[market]] if phase else [RULE, market, *key]))[:24]
                past = states[market][key]
                earlier = max((date for date in past if date < day), default=None)
                last = past.get(earlier, {})
                same_day = past.get(day, {})
                episode = last.get("active")
                prior_hits = [past.get(offset(market, day, -n), {}).get("hit") for n in (1, 2)]
                status = "유지" if episode else None
                if hit is True and not episode:
                    episode, status = identity + "-" + day, "신규"
                elif episode and hit is False and prior_hits[0] is False:
                    status = "종료"
                elif not episode and same_day:
                    prior_episode = same_day.get("active")
                    if hit is False and prior_episode:
                        episode, status = prior_episode, "철회"
                        evidence["withdraws_input"] = same_day.get("first_hit_input")
                    elif hit is None and same_day.get("active"):
                        episode, status = same_day["active"], "유지"
                    elif (withdrawal := same_day.get("withdrawal_input")) is not None:
                        record.setdefault("carried_withdrawals", []).append([*key, withdrawal])
                if hit is not None or not same_day or all(s["ok"].values()):
                    past[day] = dict(
                        hit=hit,
                        active=episode if status in ("신규", "유지") else None,
                        withdrawal_input=index if status == "철회" else
                        None if hit is True else same_day.get("withdrawal_input"),
                        first_hit_input=index if status == "신규" and not same_day.get("active")
                        else same_day.get("first_hit_input"),
                    )
                if episode:
                    events.append(
                        dict(
                            notification_id=episode + "-" + ("종료" if status == "종료" else "시작")
                            if status in ("신규", "종료")
                            else None,
                            event_id=identity + "-" + day,
                            sector_id=digest(encode([market, theme, label]))[:24],
                            episode_id=episode,
                            revision=rev,
                            input=index,
                            kind=kind,
                            market=market,
                            theme=theme,
                            label=label,
                            session_date=day,
                            transition=status,
                            condition=hit,
                            state=status if status in ("종료", "철회") else "진행",
                            persistence="지속 관찰"
                            if sum(x is True for x in [hit, *prior_hits]) >= 2
                            else "초기",
                            quality="미확인"
                            if hit is None
                            else "부분 확인"
                            if kind in ("A", "B")
                            else "정상",
                            evidence=evidence,
                            summary=summarize(kind, evidence, day),
                        )
                    )
            for r in s["rows"]:
                if s["ok"][r["sub_market"]] and fresh(r, day):
                    groups = [
                        k
                        for k, v in (
                            ("selected", flag(r.get("selected"))),
                            ("actionable", flag(r.get("is_actionable"))),
                            ("RS90", (number(r.get("rs_score")) or 0) >= CONFIG["rs_baseline_min"]),
                        )
                        if v
                    ]
                    if groups:
                        samples.append([index, market, day, r["sub_market"], r["ticker"], groups])
    evidence = getattr(publications, "evidence", prior.get("receipt_evidence", ()))
    if not inputs and evidence:
        # A proved ordinary push can retract the only provisional input. Keep a
        # pending view for the correction without evaluating or creating a revision.
        last = evidence[-1]
        inputs.append(dict(source_commit=last["after"], source_manifest_hash=last["manifest_hash"],
                           source_run_id=last["run_id"], available_at=None, observed_at=last["timestamp"],
                           source_activity_id=last["id"], receipt_disposition="unchanged"))
        coverage.extend(dict(market=market, session_date=None, quality="미확인", input=0, evaluated=0,
                             reason="일반 푸시 확인 · 관찰 게시 없음") for market in TRACKS)
    result = dict(
        inputs=inputs,
        coverage=coverage,
        events=events,
        comparison_samples=samples,
        evaluation_schema={
            "version": 1,
            "mode": "published_input_replay",
            "group_key": ["episode_id", "track", "ticker"],
            "sample_columns": ["input", "market", "session_date", "track", "ticker", "groups"],
            "outcome_fields": [
                "entry_session",
                "entry_source",
                "benchmark",
                "horizon_sessions",
                "maturity",
                "excess_return_pct",
                "mae_pct",
                "price_evidence_hash",
            ],
            "horizons": [1, 5, 10, 20],
            "primary": "median_20_session_excess_return_pct",
            "utility_fields": [
                "review_minutes",
                "meaningful_change",
                "new_notifications",
                "duplicate_notifications",
                "additional_unplanned_trade",
                "risk_rules_followed",
            ],
        },
    )
    if evidence:
        result["receipt_evidence"] = evidence
    if phase:
        result["phase_checkpoint"] = _phase_checkpoint(snapshots, states, market_coverage, segments, gaps)
    return result


def maturity(market, entry, through, observed, horizon=20):
    """Observed dates must have both instrument and benchmark verified outcomes."""
    if horizon not in (1, 5, 10, 20):
        raise ValueError("unsupported evaluation horizon")
    due = offset(market, entry, horizon - 1)
    if through < due:
        return "미성숙"
    needed = calendar(market).sessions_in_range(entry, due)
    return "성숙" if all(s.date().isoformat() in observed for s in needed) else "결측"


def _atomic_write(path, raw):
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    temporary = Path(temporary)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(raw)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _write_run(root, run, body, manifest):
    directory = root / "runs" / run
    directory.mkdir(parents=True, exist_ok=True)
    for name, raw in (("events.json.gz", body), ("manifest.json", manifest)):
        path = directory / name
        if not path.exists():
            _atomic_write(path, raw)
        if path.read_bytes() != raw:
            raise ValueError("immutable run integrity failure")


def _input_time(source):
    return instant(source["available_at"] or source.get("observed_at") or source["verified_at"])


def _input_lineage(result):
    markets = defaultdict(set)
    for row in result["coverage"]:
        markets[row["input"]].add(row["market"])
    return [[source["source_commit"], source["source_manifest_hash"], _input_time(source).isoformat(),
             source.get("source_activity_id"), source["available_at"] is not None, source.get("source_previous_commit"),
             sorted(markets[index])] for index, source in enumerate(result["inputs"])]


def _preserved_lineage(directory, previous):
    if previous.get("lineage_version") == 2 and "input_lineage" in previous:
        return previous["input_lineage"]
    # Legacy runs have lineage only in the verified result body.
    raw = (directory / "events.json.gz").read_bytes()
    if len(raw) != previous["events_bytes"] or len(raw) > 8_000_000 or digest(raw) != previous["events_sha256"]:
        raise ValueError("previous observation integrity failure")
    with gzip.GzipFile(fileobj=io.BytesIO(raw)) as stream:
        decoded = stream.read(64_000_001)
    if len(decoded) > 64_000_000:
        raise ValueError("previous observation size limit")
    return _input_lineage(json.loads(decoded))


def _keeps_lineage(previous, current, evidence):
    proofs = defaultdict(list)
    for proof in evidence:
        proofs[proof["after"], proof["manifest_hash"], proof["timestamp"]].append(proof)
    start = 0
    for old in previous:
        after, manifest_hash, timestamp, activity_id, verified, before, markets = old
        applicable = [proof for proof in proofs[after, manifest_hash, timestamp]
                      if activity_id is None or proof["id"] == activity_id]
        downgrade = not before and any(proof["disposition"] == "unconfirmed" for proof in applicable)
        match = next((i for i in range(start, len(current)) if (
            current[i][:3] == old[:3] and (activity_id is None or current[i][3] == activity_id)
            and (not verified or current[i][4] or downgrade) and current[i][6] == markets
        )), None)
        if match is not None:
            start = match + 1
        elif not ((not verified or not before) and any(
            proof["disposition"] == "unchanged" and proof["before"] and proof["previous_manifest_hash"] == manifest_hash
            for proof in applicable
        )):
            return False
    return True


def publish(result, root):
    if not result["inputs"] or not any(r["input"] == len(result["inputs"]) - 1 for r in result["coverage"]):
        raise ValueError("latest source has no observation coverage")
    raw_result = encode(result)
    if len(raw_result) > 64_000_000:
        raise ValueError("observation payload exceeds decoded size limit")
    body = gzip.compress(raw_result, compresslevel=6, mtime=0)
    if len(body) > 8_000_000:
        raise ValueError("observation payload exceeds compressed size limit")
    lineage = _input_lineage(result)
    evidence = result.get("receipt_evidence", ())
    knowledge_at = max([_input_time(result["inputs"][-1]), *(instant(row["evidence_at"]) for row in evidence)])
    run = digest(body + encode([RULE, CONFIG, lineage]))[:32]
    manifest = encode(
        dict(
            schema=1,
            rule=RULE,
            config=CONFIG,
            run_id=run,
            source=result["inputs"][-1],
            lineage_version=2,
            input_lineage=lineage,
            knowledge_at=knowledge_at.isoformat(),
            events_sha256=digest(body),
            events_bytes=len(body),
        )
    )
    pointer = encode(dict(schema=1, run_id=run, rule=RULE, manifest_sha256=digest(manifest)))
    # Serialize writers and make the single reader-visible pointer change atomic.
    import fcntl

    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    with (root / ".prepare.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        latest = root / "latest.json"
        current_pointer = None
        if latest.exists():
            current_pointer = latest.read_bytes()
            current = json.loads(current_pointer)
            previous_dir = root / "runs" / current["run_id"]
            previous_manifest = (previous_dir / "manifest.json").read_bytes()
            if digest(previous_manifest) != current["manifest_sha256"]:
                raise ValueError("previous observation integrity failure")
            previous = json.loads(previous_manifest)
            previous_time = instant(previous["knowledge_at"]) if "knowledge_at" in previous else _input_time(previous["source"])
            if previous_time > knowledge_at:
                raise ValueError("stale publication")
            if not _keeps_lineage(_preserved_lineage(previous_dir, previous), lineage, evidence):
                raise ValueError("previous observation lineage is incomplete or out of order")
        _write_run(root, run, body, manifest)
        if current_pointer != pointer:
            _atomic_write(latest, pointer)
    return run


def _receipt_versions(receipts, cutoff):
    """Merge attestations for one activity, with evidence visible only at its cutoff."""
    identified, legacy = {}, {}
    for receipt in receipts:
        when = instant(receipt["timestamp"])
        if when > cutoff:
            continue
        known = instant(receipt.get("evidence_at", receipt["timestamp"]))
        if known > cutoff:
            continue
        if known < when:
            raise ValueError("receipt evidence precedes its activity")
        _validate_receipt(receipt)
        activity_id = receipt.get("id")
        if activity_id is None:
            key = when, receipt["before"] if "before" in receipt else None, receipt["after"]
            legacy[key] = receipt
            continue
        if type(activity_id) not in (int, str) or not activity_id:
            raise ValueError("invalid activity ID")
        identified.setdefault(activity_id, []).append((known, receipt))

    for versions in identified.values():
        versions.sort(key=lambda item: item[0])
        known_at, first = versions[0]
        merged = dict(first)
        for known, version in versions[1:]:
            if (instant(version["timestamp"]) != instant(first["timestamp"])
                    or any(version[k] != first[k] for k in ("ref", "after", "activity_type"))):
                raise ValueError("activity ID collision")
            for key in ("before", "previous_activity_id"):
                added = version.get(key)
                if added is None:
                    continue
                if merged.get(key) not in (None, added):
                    raise ValueError("activity ID collision")
                if merged.get(key) is None:
                    if known == known_at and "evidence_at" not in version:
                        raise ValueError("receipt enrichment requires evidence_at")
                    merged[key] = added
                    known_at = max(known_at, known)
        if known_at != instant(first["timestamp"]):
            merged["evidence_at"] = known_at.isoformat()
            merged["first_observed_at"] = versions[0][0].isoformat()
        yield merged
    yield from legacy.values()


def _ordered_receipts(receipts, head, previous_id=None):
    # Legacy duplicates can share an ID-less edge. A proved version describes
    # that same delivery only when both records lack independent activity IDs.
    legacy_proven = {r["after"] for r in receipts if r.get("id") is None and r.get("before") is not None}
    pending = tuple(r for r in receipts if r.get("id") is not None
                    or r.get("before") is not None or r["after"] not in legacy_proven)
    if len(pending) == 1:
        expected = pending[0].get("previous_activity_id")
        if expected is not None and expected != previous_id:
            raise ValueError("cannot prove publication order")
        return pending
    if len(pending) > 64:
        raise ValueError("cannot prove publication order within a timestamp batch")

    # The provider activity ID identifies a push. Only ref transitions and
    # independently attested predecessor IDs can order pushes in the same second.
    if head is None or not any(r.get("before") == head for r in pending):
        destinations = {r["after"] for r in pending}
        roots = {r.get("before") for r in pending if r.get("before") not in destinations}
        if len(roots) != 1:
            raise ValueError("cannot prove publication order")
        head = next(iter(roots))

    solutions, explored = [], 0

    def search(remaining, tip, prior, ordered):
        nonlocal explored
        explored += 1
        if explored > 10_000:
            raise ValueError("cannot prove publication order within a timestamp batch")
        if not remaining:
            solutions.append(ordered)
            return
        for i, item in enumerate(remaining):
            witness = item.get("previous_activity_id")
            if item.get("before") == tip and (witness is None or witness == prior):
                search(remaining[:i] + remaining[i+1:], item["after"], item.get("id"), (*ordered, item))
                if len(solutions) > 1:
                    return

    search(pending, head, previous_id, ())
    if len(solutions) != 1:
        raise ValueError("cannot prove publication order")
    return solutions[0]


def _prior_manifest(repo, commit):
    if commit is None:
        return False, None
    if commit == "0" * 40:
        return True, None
    tree = subprocess.run(
        ["git", "-C", repo, "ls-tree", f"{commit}^{{commit}}", "--", CORE_PATH + "manifest.json"],
        capture_output=True,
    )
    if tree.returncode:
        return False, None
    return True, _read_core(repo, commit, "manifest.json") if tree.stdout else None


class _Replay:
    def __init__(self, repo, receipts, cutoff):
        self.evidence = []
        self._inputs = _replay(repo, receipts, cutoff, self.evidence)

    def __iter__(self):
        return self

    def __next__(self):
        return next(self._inputs)


def replay(repo, receipts, cutoff):
    return _Replay(repo, receipts, cutoff)


def _replay(repo, receipts, cutoff, evidence):
    head = head_manifest = previous_id = active_publication = None
    seen_legacy = set()
    ordered = sorted(_receipt_versions(receipts, cutoff), key=lambda r: instant(r["timestamp"]))
    for when, batch in groupby(ordered, key=lambda r: instant(r["timestamp"])):
        for receipt in _ordered_receipts(list(batch), head, previous_id):
            after, before = receipt["after"], receipt.get("before")
            activity_id = receipt.get("id")
            if activity_id is None and before is None and after in seen_legacy:
                continue
            current = head_manifest if after == head else _read_core(repo, after, "manifest.json")
            known, previous = (True, head_manifest) if before and before == head else _prior_manifest(repo, before)
            changed = current != (previous if known else head_manifest)
            if known:
                disposition = "publication" if changed else "unchanged"
            else:
                disposition = "unconfirmed"
            observed = when.isoformat()
            known_at = instant(receipt.get("evidence_at", receipt["timestamp"])).isoformat()
            # Identified deliveries and every correction retain their physical
            # identity even when an unchanged push produces no observation input.
            proof = dict(id=activity_id, timestamp=observed, evidence_at=known_at,
                         before=before, after=after, manifest_hash=digest(current),
                         previous_manifest_hash=digest(previous) if previous is not None else None,
                         disposition=disposition, run_id=json.loads(current)["run_id"])
            if disposition == "publication":
                active_publication = [activity_id, after, observed]
            elif disposition == "unchanged" and before == head and active_publication:
                proof["same_publication"] = active_publication
            else:
                active_publication = None
            if "first_observed_at" in receipt:
                proof["first_observed_at"] = receipt["first_observed_at"]
            evidence.append(proof)
            head, head_manifest, previous_id = after, current, activity_id
            seen_legacy.add(after)
            if changed:
                yield source(repo, receipt, manifest_bytes=current, availability_proven=known)


def _read_bounded(stream, maximum):
    content = bytearray()
    while chunk := stream.read(min(262_144, maximum + 1 - len(content))):
        content.extend(chunk)
        if len(content) > maximum:
            raise ValueError("previous observation size limit")
    return content


def _current_observation(root):
    latest = root / "latest.json"
    if not latest.exists():
        return None, {}, {}
    pointer = json.loads(latest.read_bytes())
    if pointer.get("rule") != RULE or not re.fullmatch(r"[0-9a-f]{32}", pointer["run_id"]):
        raise ValueError("invalid previous observation pointer")
    directory = root / "runs" / pointer["run_id"]
    raw = (directory / "manifest.json").read_bytes()
    if digest(raw) != pointer["manifest_sha256"]:
        raise ValueError("previous observation manifest integrity failure")
    manifest = json.loads(raw)
    if (manifest["schema"], manifest["rule"], manifest["run_id"]) != (1, RULE, pointer["run_id"]):
        raise ValueError("previous observation identifiers differ")
    body_path = directory / "events.json.gz"
    with body_path.open("rb") as stream:
        body = _read_bounded(stream, 8_000_000)
    if len(body) != manifest["events_bytes"] or digest(body) != manifest["events_sha256"]:
        raise ValueError("previous observation payload integrity failure")
    with gzip.GzipFile(fileobj=io.BytesIO(body)) as stream:
        raw_result = _read_bounded(stream, 64_000_000)
    result = json.loads(raw_result)
    if result["inputs"][-1] != manifest["source"]:
        raise ValueError("previous observation input differs")
    return pointer["run_id"], manifest["source"], result


def _store_capture(root, result, *, archive):
    raw = encode(result)
    if len(raw) > 64_000_000:
        raise ValueError("observation payload exceeds decoded size limit")
    body = gzip.compress(raw, compresslevel=6, mtime=0)
    if len(body) > 8_000_000:
        raise ValueError("observation payload exceeds compressed size limit")
    mode = "archive" if archive else "prospective"
    run = digest(body + encode([RULE, CONFIG, mode]))[:32]
    manifest = encode(dict(schema=1, rule=RULE, config=CONFIG, run_id=run, observation_mode=mode,
                           source=result["inputs"][-1], events_sha256=digest(body), events_bytes=len(body)))
    _write_run(root, run, body, manifest)
    return run, encode(dict(schema=1, rule=RULE, run_id=run, manifest_sha256=digest(manifest)))


def _checkout_head(repo):
    return subprocess.check_output(["git", "-C", repo, "rev-parse", "--verify", "HEAD^{commit}"], text=True).strip()


def _is_ancestor(repo, ancestor, descendant):
    result = subprocess.run(
        ["git", "-C", repo, "merge-base", "--is-ancestor", ancestor, descendant], capture_output=True,
    )
    return result.returncode == 0


def _has_direct_parent(repo, commit, parent):
    # A shallow boundary hides parents from traversal, but the commit object still records them.
    raw = subprocess.check_output(["git", "--no-replace-objects", "-C", repo, "cat-file", "commit", commit])
    headers, _, _ = raw.partition(b"\n\n")
    return f"parent {parent}".encode("ascii") in headers.split(b"\n")


def _older_capture(meta, previous):
    if "generated_at" in previous and instant(meta["generated_at"]) < instant(previous["generated_at"]):
        return True
    shared = [(meta["as_of"].get(track), before) for track, before in previous.get("as_of", {}).items()]
    dates = [(current, before) for current, before in shared if current and before]
    return any(current < before for current, before in dates) and all(current <= before for current, before in dates)


def record_observation(repo, root, *, archive=None, gap_reason=None, clock=lambda: datetime.now(timezone.utc)):
    """Record one checked-out publication or archive a pinned input without promotion."""
    import fcntl

    if archive is not None and not re.fullmatch(r"[0-9a-f]{40}", archive):
        raise ValueError("archive requires a pinned commit SHA")
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    with (root / ".prepare.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        current_run, previous, prior = _current_observation(root) if archive is None else (None, {}, {})
        pending = root / ".pending-gap.json"
        try:
            commit = archive or _checkout_head(repo)
            raw_manifest = _read_core(repo, commit, "manifest.json")
            manifest = json.loads(raw_manifest)
            if not manifest["run_id"] or not isinstance(manifest["as_of"], dict):
                raise ValueError("invalid core publication identifiers")
            meta = dict(source_commit=commit, source_manifest_hash=digest(raw_manifest), source_run_id=manifest["run_id"],
                        generated_at=manifest["generated_at"], as_of=manifest["as_of"], available_at=None, observed_at=None)
            files = _core_files(repo, commit, manifest)
            if "config_hash" in manifest:
                meta["source_config_hash"] = manifest["config_hash"]
            begin = clock()
            if begin.utcoffset() is None or instant(meta["generated_at"]) > begin:
                raise ValueError("invalid capture chronology")
            meta["verified_at"] = begin.isoformat()
            historical = archive is not None or bool(previous and _older_capture(meta, previous))
            phase_active = "phase_checkpoint" in prior
            continues = False
            if not historical and previous:
                last_commit = previous["source_commit"]
                continues = (
                    commit == last_commit or _is_ancestor(repo, last_commit, commit)
                    or _has_direct_parent(repo, commit, last_commit)
                )
                if not continues:
                    # At the same endpoint, an unproven checkout cannot supersede a saved correction.
                    same_endpoint = (
                        meta["as_of"] == previous.get("as_of") and "generated_at" in previous
                        and instant(meta["generated_at"]) == instant(previous["generated_at"])
                    )
                    historical = _is_ancestor(repo, commit, last_commit) or same_endpoint
            if not historical and phase_active and previous["source_manifest_hash"] == meta["source_manifest_hash"]:
                if gap_reason:
                    _atomic_write(pending, encode(dict(prior_run=current_run, reason=gap_reason)))
                return current_run
            gap = gap_reason
            if not historical and pending.exists():
                marker = json.loads(pending.read_bytes())
                if marker.get("prior_run") == current_run:
                    gap = gap or marker["reason"]
            if not historical and prior and not phase_active:
                gap = gap or "전향 관찰 시작 · 구형 판본은 이력으로 보존"
            if not historical and phase_active and not gap and not continues:
                gap = "관찰 기준 커밋 사이의 연속성 미확인"
            result = evaluate([(meta, files)], phase_prior={} if historical else prior, gap_reason=gap)
            finished = clock()
            if finished.utcoffset() is None or finished < begin or (
                not historical and phase_active and instant(previous["verified_at"]) > finished
            ):
                raise ValueError("invalid verification clock")
            meta["verified_at"] = finished.isoformat()
        except (KeyError, TypeError, ValueError, OSError, subprocess.CalledProcessError):
            if archive is None:
                _atomic_write(pending, encode(dict(prior_run=current_run, reason="앞선 코어 게시 검증 실패")))
            raise
        run, pointer = _store_capture(root, result, archive=historical)
        if not historical:
            if _checkout_head(repo) != commit:
                _atomic_write(pending, encode(dict(prior_run=current_run, reason="검증 중 코어 체크아웃 이동")))
                raise ValueError("core checkout changed during observation verification")
            _atomic_write(root / "latest.json", pointer)
        elif archive is None:
            _atomic_write(pending, encode(dict(prior_run=current_run, reason="현재 체크아웃에서 과거 게시 확인")))
        return run


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("repo", "output"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--archive", metavar="SHA", help="store a pinned historical observation without changing latest")
    parser.add_argument("--gap-reason", help="start a new observation segment after a known continuity gap")
    args = parser.parse_args()
    print(record_observation(args.repo, args.output, archive=args.archive, gap_reason=args.gap_reason))


if __name__ == "__main__":
    main()
