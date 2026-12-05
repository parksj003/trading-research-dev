import copy
import gzip
import json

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


def test_cutoff_excludes_later_correction(monkeypatch):
    monkeypatch.setattr(mi, "source", lambda repo, r: r["after"])
    receipts = [
        dict(after="next", timestamp="2026-11-28T00:10:00Z"),
        dict(after="first", timestamp="2026-11-27T22:10:00Z"),
    ]
    assert list(mi.replay(".", receipts, mi.instant("2026-11-27T23:00:00Z"))) == ["first"]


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
