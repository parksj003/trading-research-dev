"""Offline observations from immutable core publications and GitHub push receipts."""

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
from collections import defaultdict
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

from .session_calendar import get_calendar

TRACKS = {"KR": ("KOSPI", "KOSDAQ"), "US": ("NASDAQ100", "SP500")}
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


def source(repo, receipt):
    commit = receipt["after"]
    if (
        not re.fullmatch("[0-9a-f]{40}", commit)
        or receipt["activity_type"] != "push"
        or receipt["ref"] != "refs/heads/main"
    ):
        raise ValueError("invalid publication receipt")

    def read(name):
        return subprocess.check_output(
            ["git", "-C", repo, "show", f"{commit}:watchlist/published/latest/{name}"]
        )

    raw = read("manifest.json")
    man = json.loads(raw)
    when = instant(receipt["timestamp"])
    if instant(man["generated_at"]) > when or not man["run_id"]:
        raise ValueError("invalid source chronology")
    meta = dict(
        source_commit=commit,
        source_manifest_hash=digest(raw),
        source_run_id=man["run_id"],
        publication_ref=receipt["ref"],
        generated_at=man["generated_at"],
        available_at=when.isoformat(),
        as_of=man["as_of"],
    )
    files = {}
    for name in ("summary.json", "sectors.csv", "candidates.csv"):
        data = read(name)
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
    if files["summary.json"]["d_str"] != man["d_str"]:
        raise ValueError("manifest / summary mismatch")
    return meta, files


def snapshot(meta, files, market):
    summary = files["summary.json"]
    regimes = summary["regimes"]
    tracks = TRACKS[market]
    days = {meta["as_of"].get(t) for t in tracks}
    if len(days) != 1 or None in days:
        return None
    day = days.pop()
    cal = calendar(market)
    if not cal.is_session(day) or cal.session_close(day) > instant(meta["generated_at"]):
        return None
    rows = [r for r in files["candidates.csv"] if r["market"] == market]
    sectors = {}
    for row in files["sectors.csv"]:
        if row["market"] == market and row["level"] == "sector":
            key = (row["macro_theme"], row["sector"])
            if key in sectors:
                raise ValueError("duplicate sector")
            sectors[key] = row
    ok = {}
    for track in tracks:
        obs = summary.get("price_observation", {}).get("tracks", {}).get(track, {})
        ok[track] = (
            regimes.get(track, {}).get("as_of") == day == obs.get("benchmark_as_of")
            and obs.get("session_unconfirmed") is False
            and obs.get("clock_reference_date") == day
            and regimes[track].get("regime_quality") == "ok"
            and obs.get("candidate_rows") == sum(r["sub_market"] == track for r in rows)
        )
    keys = [(r["sub_market"], r["ticker"]) for r in rows]
    if len(keys) != len(set(keys)) or any(t not in tracks for t, _ in keys):
        raise ValueError("invalid candidate identity")
    return dict(meta=meta, market=market, day=day, regimes=regimes, ok=ok, sectors=sectors, rows=rows)


def fresh(row, day):
    return (
        row["as_of"] == day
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


def observations(s, prev):
    day, market = s["day"], s["market"]
    lag = offset(market, day, -CONFIG["lag"])
    for (theme, sector), row in s["sectors"].items():
        key = (theme, sector)
        now = sector_values(row)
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
        condition = True if len(strong) >= 2 else False if certain else None
        yield (
            ("B", theme, sector),
            condition,
            dict(
                context,
                strong=strong,
                comparison=day,
                limit="후보 표본 내 동반 강세 · 전체 산업 대표성 미확인",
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

    if kind == "A":
        fact = (
            f"게시 RS 중앙값 {fmt(old['median_rs'])} → {fmt(now['median_rs'])}점, "
            f"통과 {fmt(old['passed_cnt'])}/{fmt(old['univ_total'])} → {fmt(now['passed_cnt'])}/{fmt(now['univ_total'])}종목"
        )
        breadth = [x["pct_above_50dma"] for x in (old, now)]
        delta = None if None in breadth else breadth[1] - breadth[0]
        counter = (
            f"50일선 상회율 변화 {fmt(delta)}%p · 순위 {fmt(old['sub_rank'])} → {fmt(now['sub_rank'])}위 · "
            f"Power {fmt(old['sector_power'])} → {fmt(now['sector_power'])}점 · 기존 적격 {fmt(now['actionable_cnt'])}종목"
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


def evaluate(publications):
    snapshots = defaultdict(dict)
    states = defaultdict(dict)
    events, coverage, inputs, samples = [], [], [], []
    for meta, files in publications:
        inputs.append(meta)
        for market in TRACKS:
            s = snapshot(meta, files, market)
            if not s:
                coverage.append(
                    dict(market=market, session_date=None, quality="미확인", input=len(inputs) - 1)
                )
                continue
            day = s["day"]
            history = snapshots[market]
            previous_revision = history.get(day)
            rev = 1 + sum(r["market"] == market and r["session_date"] == day for r in coverage)
            s["revision"] = rev
            if all(s["ok"].values()) or not previous_revision or not all(previous_revision["ok"].values()):
                history[day] = s
            baseline = history.get(offset(market, day, -CONFIG["lag"]))
            yesterday = history.get(offset(market, day, -1))
            results = list(observations(s, baseline))
            previous_input = next(
                (
                    r["input"]
                    for r in reversed(coverage)
                    if r["market"] == market and r["session_date"] == day
                ),
                None,
            )
            unknown = sum(hit is None for _, hit, _ in results)
            coverage.append(
                dict(
                    market=market,
                    session_date=day,
                    revision=rev,
                    input=len(inputs) - 1,
                    quality="지연" if not all(s["ok"].values()) else "부분 확인" if unknown else "정상",
                    supersedes_input=previous_input,
                    unknown=unknown,
                    evaluated=len(results) - unknown,
                )
            )
            # Preserve the missing reason even when there is no active episode.
            coverage[-1]["unverified"] = [list(key) for key, hit, _ in results if hit is None]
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
                identity = digest(encode([RULE, market, *key]))[:24]
                past = states[identity]
                earlier = [date for date in past if date < day]
                last = past[max(earlier)] if earlier else {}
                episode = last.get("active")
                prior_hits = [past.get(offset(market, day, -n), {}).get("hit") for n in (1, 2)]
                status = "유지" if episode else None
                if hit is True and not episode:
                    episode, status = identity + "-" + day, "신규"
                elif episode and hit is False and prior_hits[0] is False:
                    status = "종료"
                if hit is not None or day not in past or all(s["ok"].values()):
                    past[day] = dict(hit=hit, active=episode if status != "종료" else None)
                if hit is None and not episode and past.get(day, {}).get("active"):
                    episode, status = past[day]["active"], "유지"
                if episode:
                    events.append(
                        dict(
                            notification_id=episode + "-" + ("종료" if status == "종료" else "시작")
                            if status != "유지"
                            else None,
                            event_id=identity + "-" + day,
                            sector_id=digest(encode([market, theme, label]))[:24],
                            episode_id=episode,
                            revision=rev,
                            input=len(inputs) - 1,
                            kind=kind,
                            market=market,
                            theme=theme,
                            label=label,
                            session_date=day,
                            transition=status,
                            condition=hit,
                            state="종료" if status == "종료" else "진행",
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
                        samples.append([len(inputs) - 1, market, day, r["sub_market"], r["ticker"], groups])
    return dict(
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


def maturity(market, entry, through, observed, horizon=20):
    """Observed dates must have both instrument and benchmark verified outcomes."""
    if horizon not in (1, 5, 10, 20):
        raise ValueError("unsupported evaluation horizon")
    due = offset(market, entry, horizon - 1)
    if through < due:
        return "미성숙"
    needed = calendar(market).sessions_in_range(entry, due)
    return "성숙" if all(s.date().isoformat() in observed for s in needed) else "결측"


def publish(result, root):
    if not result["inputs"] or not any(
        r.get("evaluated") for r in result["coverage"] if r["input"] == len(result["inputs"]) - 1
    ):
        raise ValueError("latest source has no evaluable observations")
    body = gzip.compress(encode(result), compresslevel=6, mtime=0)
    run = digest(body + encode([RULE, CONFIG]))[:32]
    manifest = encode(
        dict(
            schema=1,
            rule=RULE,
            config=CONFIG,
            run_id=run,
            source=result["inputs"][-1],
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
        directory = root / "runs" / run
        directory.mkdir(parents=True, exist_ok=True)
        for name, raw in (("events.json.gz", body), ("manifest.json", manifest)):
            path = directory / name
            if not path.exists():
                with tempfile.NamedTemporaryFile(dir=directory, delete=False) as f:
                    f.write(raw)
                os.replace(f.name, path)
            if path.read_bytes() != raw:
                raise ValueError("immutable run integrity failure")
        latest = root / "latest.json"
        if latest.exists():
            current = json.loads(latest.read_bytes())
            previous = json.loads((root / "runs" / current["run_id"] / "manifest.json").read_bytes())
            if instant(previous["source"]["available_at"]) > instant(result["inputs"][-1]["available_at"]):
                raise ValueError("stale publication")
        with tempfile.NamedTemporaryFile(dir=root, delete=False) as f:
            f.write(pointer)
        os.replace(f.name, latest)
    return run


def replay(repo, receipts, cutoff):
    seen = set()
    for receipt in sorted(receipts, key=lambda r: instant(r["timestamp"])):
        if receipt["after"] not in seen and instant(receipt["timestamp"]) <= cutoff:
            yield source(repo, receipt)
            seen.add(receipt["after"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("repo", "receipts", "cutoff", "output"):
        parser.add_argument("--" + name, required=True)
    args = parser.parse_args()
    receipts = json.loads(Path(args.receipts).read_bytes())
    result = evaluate(replay(args.repo, receipts, instant(args.cutoff)))
    print(publish(result, args.output))


if __name__ == "__main__":
    main()
