import copy
import gzip
import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from watchlist import market_intelligence as mi


def publication(day, rs=80, passed=3, strong=True, late=False):
    tracks = mi.TRACKS["US"]
    info = {
        t: dict(
            as_of=day,
            regime="RISK_OFF",
            regime_quality="ok",
            benchmark_close=100 + rs,
            pct_above_50dma=100 - rs,
            breadth_valid=True,
            breadth_valid_count=8,
            breadth_total=10,
        )
        for t in tracks
    }
    rows = [
        dict(
            market="US",
            sub_market=t,
            ticker="SYN" + str(i),
            macro_theme="Synthetic",
            sector="Widgets",
            as_of=day,
            is_stale_price=False,
            stale_bars=0,
            selected=True,
            is_actionable=False,
            setup_stage="단기과열",
            rs_line_new_high=strong,
            rs_score=rs,
            vol_ratio_50d=1.5,
        )
        for i, t in enumerate(tracks)
    ]
    summary = dict(
        regimes=info,
        price_observation=dict(
            tracks={
                t: dict(
                    benchmark_as_of=day, clock_reference_date=day, session_unconfirmed=late, candidate_rows=1
                )
                for t in tracks
            }
        ),
    )
    sectors = [
        dict(
            market="US",
            level="sector",
            macro_theme="Synthetic",
            sector="Widgets",
            median_rs=rs,
            passed_cnt=passed,
            univ_total=10,
            pct_above_50dma=50,
            sub_rank=5,
            sector_power=60,
            actionable_cnt=0,
            rs_delta_4w=-3,
        )
    ]
    meta = dict(
        as_of=dict.fromkeys(tracks, day),
        generated_at=day + "T22:00:00Z",
        available_at=day + "T22:05:00Z",
        source_commit=mi.digest(day.encode())[:40],
        source_manifest_hash="0" * 64,
        source_run_id=day,
    )
    return meta, {"summary.json": summary, "sectors.csv": sectors, "candidates.csv": rows}


def events(result, kind):
    return [r for r in result["events"] if r["kind"] == kind]


def test_calendar_revisions_and_state():
    days = ["2026-11-23", "2026-11-24", "2026-11-25", "2026-11-27", "2026-11-30", "2026-12-01", "2026-12-02"]
    pubs = [publication(d, strong=i in (0, 1, 6), late=i == 3) for i, d in enumerate(days)]
    correction = copy.deepcopy(pubs[0])
    correction[0].update(available_at="2026-11-24T01:00:00Z", source_commit="f" * 40)
    pubs.insert(1, correction)
    before = copy.deepcopy(pubs)
    result = mi.evaluate(pubs)
    b = events(result, "B")
    assert [r["transition"] for r in b] == ["신규", "신규", "유지", "유지", "유지", "유지", "종료", "신규"]
    assert b[0]["notification_id"] == b[1]["notification_id"]
    assert b[0]["persistence"] == b[1]["persistence"] == "초기"
    assert b[2]["persistence"] == "지속 관찰"
    assert b[1]["revision"] == 2 and b[-1]["episode_id"] != b[0]["episode_id"]
    assert b[4]["condition"] is None and b[4]["quality"] == "미확인"
    assert b[0]["evidence"]["volume_expanded"] == 2
    assert b[0]["evidence"]["risk_flags"]
    assert pubs == before
    assert mi.offset("US", days[3], -1) == days[2]
    assert mi.offset("KR", "2026-07-20", -1) == "2026-07-16"
    assert mi.calendar("US").session_close(days[3]).hour == 18
    early = publication(days[3])
    early[0]["generated_at"] = days[3] + "T17:59:59Z"
    assert mi.snapshot(*early, "US") is None


def test_endpoints_track_scope_and_missing_baseline():
    first = publication("2026-11-20", rs=70, passed=2)
    last = publication("2026-11-30", rs=80)
    last[1]["sectors.csv"][0]["univ_total"] = 11
    last[1]["summary.json"]["regimes"]["SP500"]["regime"] = "RISK_ON"
    result = mi.evaluate([first, last])
    a = events(result, "A")[0]
    assert "2/10 → 3/11종목" in a["summary"][0] and "분모 변경" in a["summary"][2]
    assert a["evidence"]["comparison"] == "2026-11-20"
    assert len(events(result, "C")) == 2
    assert events(result, "B")[-1]["condition"] is False
    assert not events(mi.evaluate([last]), "A")
    last[1]["candidates.csv"][1].update(ticker="SYN0")
    last[1]["summary.json"]["regimes"]["SP500"]["regime"] = "RISK_OFF"
    assert not events(mi.evaluate([last]), "B")


def test_same_session_withdrawal_does_not_count_as_two_sessions():
    first = publication("2026-11-27")
    revision = publication("2026-11-27", strong=False)
    revision[0].update(available_at="2026-11-28T01:00:00Z", source_commit="b" * 40)
    later = publication("2026-11-30")

    rows = events(mi.evaluate([first, revision, later]), "B")
    assert [r["transition"] for r in rows] == ["신규", "철회", "신규"]
    assert rows[1]["episode_id"] == rows[0]["episode_id"]
    assert rows[1]["notification_id"] is None
    assert rows[2]["persistence"] == "초기"


def test_unrelated_revision_retains_withdrawal_reference_without_a_duplicate():
    first = publication("2026-11-27")
    withdrawn = publication("2026-11-27", strong=False)
    withdrawn[0].update(available_at="2026-11-28T01:00:00Z", source_commit="b" * 40)
    correction = copy.deepcopy(withdrawn)
    correction[0].update(available_at="2026-11-28T02:00:00Z", source_commit="c" * 40)
    correction[1]["sectors.csv"][0]["sector_power"] = 61
    result = mi.evaluate([first, withdrawn, correction])
    assert [row["transition"] for row in events(result, "B")] == ["신규", "철회"]
    assert result["coverage"][-1]["carried_withdrawals"] == [["B", "Synthetic", "Widgets", 1]]


@pytest.mark.parametrize("bad_key", ["", "   ", None, "NaN"])
def test_unidentifiable_candidate_cannot_confirm_b(bad_key):
    first = publication("2026-11-25")
    latest = publication("2026-11-27")
    latest[1]["candidates.csv"][0]["ticker"] = bad_key
    result = mi.evaluate([first, latest])
    row = events(result, "B")[-1]
    assert row["condition"] is None and row["evidence"]["strong"] == ["SYN1"]
    assert ["B", "Synthetic", "Widgets"] in result["coverage"][-1]["unverified"]


def test_b_counts_normalized_keys_once_across_tracks():
    latest = publication("2026-11-27")
    latest[1]["candidates.csv"][0]["ticker"] = " syn1 "
    assert not events(mi.evaluate([latest]), "B")
    rows = latest[1]["candidates.csv"]
    rows.append(dict(rows[0], ticker="SYN1"))
    latest[1]["summary.json"]["price_observation"]["tracks"][rows[0]["sub_market"]]["candidate_rows"] = 2
    with pytest.raises(ValueError, match="invalid candidate identity"):
        mi.evaluate([latest])


def test_core_weekday_clock_does_not_override_confirmed_us_early_close():
    import pandas as pd
    from watchlist.analysis_report import price_observation

    meta, files = publication("2026-11-27")
    summary = files["summary.json"]
    for timestamp, expected in [("18:04:59", False), ("18:10:00", True)]:
        meta["generated_at"] = f"2026-11-27T{timestamp}Z"
        summary["price_observation"] = price_observation(
            summary["regimes"], pd.DataFrame(files["candidates.csv"]), meta["generated_at"]
        )
        assert all(r["session_unconfirmed"] for r in summary["price_observation"]["tracks"].values())
        assert bool(events(mi.evaluate([(meta, files)]), "B")) is expected


def test_disappearing_sector_is_unverified_until_it_is_seen_again():
    first = publication("2026-11-27")
    missing = publication("2026-11-30")
    missing[1]["sectors.csv"].clear()
    later = publication("2026-12-01", strong=False)

    result = mi.evaluate([first, missing, later])
    rows = events(result, "B")
    assert [r["condition"] for r in rows] == [True, None, False]
    assert [r["transition"] for r in rows] == ["신규", "유지", "유지"]
    assert ["B", "Synthetic", "Widgets"] in result["coverage"][3]["unverified"]


def test_misaligned_tracks_publish_pending_while_preserving_last_evaluation(tmp_path):
    first = publication("2026-11-27")
    pending = publication("2026-11-30")
    pending[0]["as_of"]["SP500"] = "2026-11-27"
    result = mi.evaluate([first, pending])
    coverage = [r for r in result["coverage"] if r["market"] == "US"]

    assert coverage[-1]["session_date"] is None
    assert coverage[-1]["last_evaluated_session"] == "2026-11-27"
    assert coverage[-1]["evaluated"] == 0
    assert mi.publish(result, tmp_path / "observations")


def test_delayed_korean_close_uses_the_reviewed_session_time():
    meta, files = publication("2026-11-19")
    meta["as_of"] = dict.fromkeys(mi.TRACKS["KR"], "2026-11-19")
    meta["generated_at"] = "2026-11-19T07:34:59Z"
    assert mi.snapshot(meta, files, "KR") is None
    meta["generated_at"] = "2026-11-19T07:35:00Z"
    assert mi.snapshot(meta, files, "KR")["day"] == "2026-11-19"


def test_same_source_with_extended_metadata_can_replace_legacy_output(tmp_path):
    old = publication("2026-11-27")
    current = copy.deepcopy(old)
    current[0]["source_config_hash"] = "synthetic-configuration"
    legacy = mi.publish(mi.evaluate([old]), tmp_path)
    path = tmp_path / "runs" / legacy / "manifest.json"
    manifest = json.loads(path.read_bytes())
    del manifest["input_lineage"]
    path.write_bytes(mi.encode(manifest))
    pointer = tmp_path / "latest.json"
    original = json.loads(pointer.read_bytes())
    original["manifest_sha256"] = mi.digest(path.read_bytes())
    pointer.write_bytes(mi.encode(original))
    revised = mi.publish(mi.evaluate([current]), tmp_path)
    assert revised != legacy
    assert json.loads(pointer.read_bytes())["run_id"] == revised
    assert mi.publish(mi.evaluate([current]), tmp_path) == revised
    mi._atomic_write(pointer, mi.encode(original))
    assert mi.digest(path.read_bytes()) == json.loads(pointer.read_bytes())["manifest_sha256"]
    assert mi.publish(mi.evaluate([current]), tmp_path) == revised


def test_publish_integrity_and_maturity(tmp_path):
    result = mi.evaluate([publication("2026-11-27")])
    run = mi.publish(result, tmp_path)
    body = tmp_path / "runs" / run / "events.json.gz"
    assert json.loads(gzip.decompress(body.read_bytes())) == result
    latest = (tmp_path / "latest.json").read_bytes()
    with pytest.raises(ValueError):
        mi.publish(mi.evaluate([]), tmp_path)
    assert (tmp_path / "latest.json").read_bytes() == latest
    assert mi.maturity("US", "2026-11-27", "2026-12-03", []) == "미성숙"
    assert mi.maturity("US", "2026-11-27", "2026-11-30", [], 1) == "결측"
    assert mi.maturity("US", "2026-11-27", "2026-11-30", ["2026-11-27"], 1) == "성숙"


def test_concurrent_truncated_replay_cannot_replace_preserved_history(tmp_path):
    first, second, third = map(publication, ("2026-11-25", "2026-11-27", "2026-11-30"))
    preserved = mi.evaluate([first, second])
    original_run = mi.publish(preserved, tmp_path)
    latest = tmp_path / "latest.json"
    original_pointer = latest.read_bytes()
    for shorter in ([second], [second, third]):
        with pytest.raises(ValueError, match="observation lineage"):
            mi.publish(mi.evaluate(shorter), tmp_path)
        assert latest.read_bytes() == original_pointer

    extended = mi.evaluate([first, second, third])
    assert events(extended, "B")[1]["transition"] == "유지"
    with ThreadPoolExecutor(max_workers=2) as pool:
        complete = pool.submit(mi.publish, extended, tmp_path)
        incomplete = pool.submit(mi.publish, mi.evaluate([second, third]), tmp_path)
        assert json.loads(latest.read_bytes())["run_id"] in {original_run, complete.result()}
        with pytest.raises(ValueError, match="observation lineage"):
            incomplete.result()
    assert json.loads(latest.read_bytes())["run_id"] == complete.result()
    assert (tmp_path / "runs" / original_run / "events.json.gz").is_file()


def test_new_evidence_can_confirm_an_input_without_downgrading_confirmed_history(tmp_path):
    original = publication("2026-11-27")
    pending = copy.deepcopy(original)
    pending[0]["observed_at"] = pending[0]["available_at"]
    pending[0]["available_at"] = None
    next_session = publication("2026-11-30")
    mi.publish(mi.evaluate([pending]), tmp_path)
    confirmed = mi.publish(mi.evaluate([original, next_session]), tmp_path)
    with pytest.raises(ValueError, match="observation lineage"):
        mi.publish(mi.evaluate([pending, next_session]), tmp_path)
    assert json.loads((tmp_path / "latest.json").read_bytes())["run_id"] == confirmed


def test_failed_pointer_replace_can_retry_without_leaking_temporary_files(tmp_path, monkeypatch):
    prior = mi.evaluate([publication("2026-11-27")])
    newer = mi.evaluate([publication("2026-11-27"), publication("2026-11-30")])
    mi.publish(prior, tmp_path)
    latest = tmp_path / "latest.json"
    expected = latest.read_bytes()
    original_replace = mi.os.replace

    def fail_pointer_replace(src, dst):
        if dst == latest:
            raise OSError("simulated pointer failure")
        return original_replace(src, dst)

    with monkeypatch.context() as patch:
        patch.setattr(mi.os, "replace", fail_pointer_replace)
        with pytest.raises(OSError, match="pointer failure"):
            mi.publish(newer, tmp_path)
    assert latest.read_bytes() == expected
    assert {p.name for p in tmp_path.iterdir()} == {"latest.json", ".prepare.lock", "runs"}

    with ThreadPoolExecutor(max_workers=2) as pool:
        runs = list(pool.map(lambda _: mi.publish(newer, tmp_path), range(2)))
    assert runs[0] == runs[1] == json.loads(latest.read_bytes())["run_id"]
    with pytest.raises(ValueError, match="stale publication"):
        mi.publish(prior, tmp_path)
    assert json.loads(latest.read_bytes())["run_id"] == runs[0]


def test_original_files_and_pinned_publication_contract(tmp_path):
    """Replay reads immutable objects even if the working copy has since changed."""
    import csv
    import io
    import subprocess

    def git(*args):
        return subprocess.check_output(["git", "-C", tmp_path, *args], text=True).strip()

    git("init", "-q")
    local = tmp_path / "watchlist/published/latest"
    local.mkdir(parents=True)
    meta, files = publication("2026-11-27")
    man = dict(
        run_id="synthetic",
        as_of=meta["as_of"],
        d_str="2026-11-28",
        generated_at=meta["generated_at"],
        files={},
    )
    files["summary.json"]["d_str"] = man["d_str"]
    for name, rows in files.items():
        if name.endswith(".csv"):
            out = io.StringIO()
            writer = csv.DictWriter(out, rows[0].keys())
            writer.writeheader()
            writer.writerows(rows)
            body = out.getvalue().encode()
        else:
            body = mi.encode(rows)
        (local / name).write_bytes(body)
        man["files"][name] = dict(sha256=mi.digest(body), bytes=len(body), rows=len(rows))
    (local / "manifest.json").write_bytes(mi.encode(man))
    git("add", ".")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture")
    receipt = dict(
        ref="refs/heads/main",
        activity_type="push",
        timestamp=meta["available_at"],
        before="0" * 40,
        after=git("rev-parse", "HEAD"),
    )
    (local / "sectors.csv").write_text("newer working copy")
    before = {p.name: p.read_bytes() for p in local.iterdir()}
    result = mi.evaluate(mi.replay(tmp_path, [receipt], mi.instant(meta["available_at"])))
    assert events(result, "B")[0]["session_date"] == "2026-11-27"
    assert result["inputs"][0]["generated_at"] != result["inputs"][0]["available_at"]
    assert before == {p.name: p.read_bytes() for p in local.iterdir()}
    with pytest.raises(ValueError, match="chronology"):
        mi.source(tmp_path, dict(receipt, timestamp="2026-11-27T21:00:00Z"))

    def push(message, hour, prior):
        git("add", ".")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", message)
        return dict(receipt, before=prior["after"], after=git("rev-parse", "HEAD"), timestamp=hour)

    # Restore the original CSV bytes exactly, including the csv.writer line endings.
    (local / "sectors.csv").write_bytes(subprocess.check_output(
        ["git", "-C", tmp_path, "show", "HEAD:watchlist/published/latest/sectors.csv"]
    ))
    note = tmp_path / "note.txt"
    note.write_text("unrelated push")
    unchanged = push("unrelated", "2026-11-27T22:06:00Z", receipt)
    original_manifest = (local / "manifest.json").read_bytes()
    (local / "manifest.json").write_bytes(mi.encode(dict(man, run_id="correction")))
    correction = push("correction", "2026-11-27T22:07:00Z", unchanged)
    (local / "manifest.json").write_bytes(original_manifest)
    restoration = push("restore", "2026-11-27T22:08:00Z", correction)

    cutoff = mi.instant(restoration["timestamp"])
    pubs = list(mi.replay(tmp_path, [restoration, correction, receipt, unchanged, receipt], cutoff))
    assert [m["source_commit"] for m, _ in pubs] == [receipt["after"], correction["after"], restoration["after"]]
    assert [m["source_run_id"] for m, _ in pubs] == ["synthetic", "correction", "synthetic"]
    assert list(mi.replay(tmp_path, [unchanged], cutoff)) == []
    unproven = dict(unchanged)
    del unproven["before"]
    unconfirmed = mi.evaluate(mi.replay(tmp_path, [unproven], cutoff))
    assert unconfirmed["inputs"][0]["available_at"] is None
    assert mi.instant(unconfirmed["inputs"][0]["observed_at"]) == mi.instant(unchanged["timestamp"])
    assert not unconfirmed["events"]
    assert unconfirmed["coverage"][-1]["reason"] == "코어 최초 이용 시각 미확인"
    assert mi.publish(unconfirmed, tmp_path / "unconfirmed")
    unavailable_parent = dict(unproven, before="a" * 40)
    evidence = next(mi.replay(tmp_path, [unavailable_parent], cutoff))[0]
    assert evidence["available_at"] is None
    assert mi.instant(evidence["observed_at"]) == mi.instant(unchanged["timestamp"])
    assert list(mi.replay(tmp_path, [unproven, unchanged], cutoff)) == []
    batch = dict(unchanged, before=receipt["before"])
    delivered = next(mi.replay(tmp_path, [batch], cutoff))[0]
    assert delivered["source_commit"] == batch["after"]
    assert git("log", "-1", "--format=%H", batch["after"], "--", "watchlist/published/latest/manifest.json") == receipt["after"]
    assert delivered["source_manifest_hash"] == mi.digest(original_manifest)
    first_cutoff = mi.instant(unchanged["timestamp"])
    assert [m["source_run_id"] for m, _ in mi.replay(tmp_path, [correction, receipt, unchanged], first_cutoff)] == ["synthetic"]

    tied = dict(correction, timestamp=receipt["timestamp"], before=receipt["after"])
    assert [m["source_run_id"] for m, _ in mi.replay(tmp_path, [tied, receipt], cutoff)] == ["synthetic", "correction"]
    tied.pop("before")
    with pytest.raises(ValueError, match="publication order"):
        list(mi.replay(tmp_path, [tied, receipt], cutoff))

    restored = dict(restoration, after=receipt["after"], activity_type="force_push")
    assert [m["source_commit"] for m, _ in mi.replay(tmp_path, [receipt, correction, restored], cutoff)] == [
        receipt["after"], correction["after"], receipt["after"]
    ]
    broken = "2026-11-27T22:09:00Z"
    (local / "sectors.csv").write_bytes(b"damaged")
    damaged = push("damaged input", broken, restoration)
    with pytest.raises(ValueError, match="source integrity"):
        mi.source(tmp_path, damaged)
    receipts = [receipt, unchanged, correction, restoration, damaged]
    assert mi.evaluate(mi.replay(tmp_path, receipts, cutoff)) == mi.evaluate(pubs)
