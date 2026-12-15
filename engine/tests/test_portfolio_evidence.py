"""Only generated publications in disposable repositories."""
from copy import deepcopy
from datetime import timedelta
import json
from shutil import copytree

import pytest

from test_portfolio_cohorts import DAY, READY, SETTINGS, git, pinned_repo
from watchlist import portfolio_evidence as ev
from watchlist import portfolio_cohort_store as store
from watchlist import portfolio_cohorts as cohort
from watchlist import market_intelligence as core

SCOPE = "US/" + DAY
OBSERVED = DAY + "T22:06:00Z"


def clock(monkeypatch, when):
    monkeypatch.setattr(ev, "_now", lambda: core.instant(when))


@pytest.fixture(scope="module")
def base(tmp_path_factory):
    repo = tmp_path_factory.mktemp("sample") / "repo"
    event = pinned_repo(repo)["events"][0]["receipt"]
    return repo, dict(event, id="one", kind="publish")


def settings_for(event, at=OBSERVED):
    return dict(commit=event["after"], engine_commit="f"*40, screen=SETTINGS.copy(),
                observed_at=at, source_sha256="c"*64)


def review_for(event, index):
    return dict(scope=SCOPE, start=DAY + "T20:00:00Z", observed_through=READY,
                complete=True, index_sha256=index, coverage_sha256="b"*64,
                activity_ids=[event["id"]])


@pytest.fixture
def observed(tmp_path, base, monkeypatch):
    repo, event = base
    root = tmp_path / "archive"
    clock(monkeypatch, OBSERVED)
    index = ev.observe(root, repo, "US", DAY, event, settings_for(event))
    clock(monkeypatch, READY)
    return root, repo, review_for(event, index)


def files(root):
    return {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}


@pytest.mark.parametrize("command", ["observe", "review", "checkpoint", "verify"])
@pytest.mark.parametrize("disabled", [None, "false", "1"])
def test_default_off(tmp_path, monkeypatch, command, disabled):
    monkeypatch.delenv("PORTFOLIO_EVIDENCE_ENABLED", raising=False)
    if disabled:
        monkeypatch.setenv("PORTFOLIO_EVIDENCE_ENABLED", disabled)
    ev.main([command, "--root", str(tmp_path / "absent"), "--session", DAY, "--market", "US",
             "--repo", "missing", "--input", "missing"])
    assert not list(tmp_path.iterdir())


def test_verified_observation_to_capture_and_backup(base, tmp_path, monkeypatch):
    repo, event = base
    root = tmp_path / ev.FORMAT
    before = files(repo / core.CORE_PATH)
    monkeypatch.setenv("PORTFOLIO_EVIDENCE_ENABLED", "true")
    args = ["--root", str(tmp_path), "--market", "US", "--session", DAY]
    path = tmp_path / "request.json"
    path.write_bytes(core.encode(event))
    clock(monkeypatch, OBSERVED)
    config = tmp_path / "settings.json"
    config.write_bytes(core.encode(settings_for(event)))
    ev.main(["observe", *args, "--repo", str(repo), "--input", str(path), "--settings", str(config)])
    saved = files(root)
    clock(monkeypatch, READY)
    index = ev.observe(root, repo, "US", DAY, event, settings_for(event))
    assert files(root) == saved
    proof = review_for(event, index)
    path.write_bytes(core.encode(proof))
    ev.main(["review", *args, "--repo", str(repo), "--input", str(path)])
    record = ev._load(root / SCOPE / "review.json")
    evidence = record["evidence"]
    assert ev.review(root, repo, "US", DAY, proof) == evidence
    assert core.instant(evidence["events"][0]["available_at"]) == core.instant(OBSERVED)
    assert record["contract_hash"] == cohort.identity(cohort.contract())
    assert not (root / "inputs").exists()
    digest = ev.verify(root, "US", DAY, None)
    backup = copytree(root, tmp_path / "restore")
    assert ev.verify(backup, "US", DAY, digest) == digest
    assert ev.reviewed_input(backup, "US", DAY, digest) == evidence
    with monkeypatch.context() as patch:
        patch.setattr(cohort, "contract", lambda: {"version":"changed"})
        with pytest.raises(ValueError, match="CONTRACT_CHANGED"):
            ev.reviewed_input(backup, "US", DAY, digest)
    ev.main(["verify", *args, "--expected", digest])
    frozen = tmp_path / "frozen"
    assert store.capture(frozen, repo, evidence, READY) == "ready"
    summary = json.loads((frozen / "summary.json").read_bytes())["body"]
    rows = summary["cohorts"][SCOPE]["rows"]
    assert len(rows) == 6 and all(r["status"] == "pending" and r["return_pct"] is None for r in rows)
    assert files(repo / core.CORE_PATH) == before


@pytest.mark.parametrize("key,value", [
    ("scope", "KR/"+DAY), ("complete", False), ("complete", 1),
    ("activity_ids", []), ("activity_ids", ["one","one"]), ("activity_ids", ["one","lost"]),
    ("observed_through", "2026-11-02T14:28:59Z"), ("observed_through", "2026-11-02T14:30:01Z"),
    ("start", DAY+"T20:00:01Z"), ("coverage_sha256", "bad"), ("index_sha256", "0"*64),
])
def test_coverage_gaps_never_freeze(observed, key, value):
    root, repo, proof = observed
    before = files(root)
    proof[key] = value
    with pytest.raises(ValueError):
        ev.review(root, repo, "US", DAY, proof)
    assert files(root) == before


@pytest.mark.parametrize("field", cohort.SCREEN_KEYS)
@pytest.mark.parametrize("bad", [None, False, -1, float("nan"), "1", 101])
def test_all_effective_settings_required(base, field, bad):
    _, event = base
    settings = settings_for(event)
    if bad is None:
        settings["screen"].pop(field)
    else:
        settings["screen"][field] = bad
    with pytest.raises(ValueError):
        ev._settings(settings, event["after"], {"engine_commit":"f"*40, "generated_at": OBSERVED},
                     core.instant(READY))


@pytest.mark.parametrize("key,value", [
    ("commit", "0"*40), ("engine_commit", "0"*40), ("source_sha256", "bad"),
    ("observed_at", "2026-11-02T14:29:00Z"), ("observed_at", "2026-11-02T14:28:00"),
])
def test_wrong_settings_proof(tmp_path, base, monkeypatch, key, value):
    repo, event = base
    clock(monkeypatch, OBSERVED)
    proof = settings_for(event)
    proof[key] = value
    with pytest.raises(ValueError):
        ev.observe(tmp_path, repo, "US", DAY, event, proof)
    assert not list(tmp_path.rglob("*.json"))


@pytest.mark.parametrize("field,value", [
    ("id", "../unsafe"), ("timestamp", "2026-10-30"), ("timestamp", "2030-10-30T23:30:00Z"),
    ("ref", "refs/heads/dev"), ("after", "main"), ("before", "x"*40),
    ("activity_type", "force_push"), ("kind", "unknown"), ("extra","reject"),
])
def test_invalid_push(base, tmp_path, monkeypatch, field, value):
    repo, event = base
    clock(monkeypatch, OBSERVED)
    with pytest.raises(ValueError):
        ev.observe(tmp_path, repo, "US", DAY, dict(event, **{field:value}))
    assert not list(tmp_path.rglob("*.json"))


@pytest.mark.parametrize("command", ["observe", "review"])
@pytest.mark.parametrize("location", ["sibling", "other", "bare", "marker", "events", "alias"])
def test_archive_boundary(tmp_path, base, monkeypatch, command, location):
    repo = copytree(base[0], tmp_path / "source")
    sub = repo / "nested"
    sub.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    root = other / "absent" / "archive"
    if location == "sibling":
        root = repo / "private"
    elif location == "marker":
        (other / ".git").write_text("gitdir: missing")
    elif location == "events":
        events = root / ev.FORMAT / SCOPE / "events"
        events.mkdir(parents=True)
        git(events, "init", "-q")
    elif location == "alias":
        alias = tmp_path / "alias"
        try:
            alias.symlink_to(repo, target_is_directory=True)
        except OSError:
            if ev.os.name != "nt":
                raise
            ev.subprocess.run(["cmd", "/c", "mklink", "/J", str(alias), str(repo)], check=True)
        root = alias / "private"
    else:
        git(other, "init", "-q", *(["--bare"] if location == "bare" else []))
    clock(monkeypatch, OBSERVED)
    monkeypatch.setenv("PORTFOLIO_EVIDENCE_ENABLED", "true")
    payload = tmp_path / "input.json"
    payload.write_bytes(core.encode(base[1] if command == "observe" else {}))
    before = files(tmp_path)
    with pytest.raises(ValueError, match="ROOT_OVERLAP"):
        ev.main([command, "--root", str(root), "--repo", str(sub), "--input", str(payload),
                 "--market", "US", "--session", DAY])
    assert files(tmp_path) == before
    assert location == "events" or not root.exists()


def test_restored_review_rejects_git_before_lock(observed, tmp_path):
    root, repo, proof = observed
    ev.review(root, repo, "US", DAY, proof)
    digest = ev.verify(root, "US", DAY, None)
    restored = copytree(root, tmp_path / "restore")
    (restored / SCOPE / ".writer.lock").unlink()
    git(restored, "init", "-q")
    with pytest.raises(ValueError, match="ROOT_OVERLAP"):
        ev.reviewed_input(restored, "US", DAY, digest)
    assert not (restored / SCOPE / ".writer.lock").exists()


def test_conflict_and_overlap(base, observed):
    root, repo, _ = observed
    before = files(root)
    with pytest.raises(ValueError, match="CONFLICTING"):
        ev.observe(root, repo, "US", DAY, dict(base[1], timestamp=OBSERVED))
    with pytest.raises(ValueError, match="OVERLAP"):
        ev.observe(repo / "nested", repo, "US", DAY, base[1])
    assert files(root) == before


@pytest.mark.parametrize("seconds", [-1, 0, 1])
def test_strict_observation_cutoff(base, tmp_path, monkeypatch, seconds):
    repo, event = base
    _, cutoff = cohort.session_details("US", DAY)
    clock(monkeypatch, (cutoff + timedelta(seconds=seconds)).isoformat())
    proof = review_for(event, ev.observe(tmp_path, repo, "US", DAY, event, settings_for(event)))
    clock(monkeypatch, READY)
    if seconds < 0:
        assert ev.review(tmp_path, repo, "US", DAY, proof)["complete"]
    else:
        with pytest.raises(ValueError, match="LATE_DISCOVERY"):
            ev.review(tmp_path, repo, "US", DAY, proof)


def next_push(repo, event, kind, number):
    manifest = repo / core.CORE_PATH / "manifest.json"
    data = json.loads(manifest.read_bytes())
    data["run_id"] += str(number)
    manifest.write_bytes(core.encode(data))
    git(repo, "add", ".")
    git(repo, "-c", "user.name=Fixture", "-c", "user.email=sample@example.invalid",
        "commit", "-qm", "revision")
    return dict(event, id=str(number), before=event["after"], after=git(repo,"rev-parse","HEAD"),
                timestamp=DAY+f"T22:{number:02d}:00Z", kind=kind,
                source_commit=event["after"])


@pytest.mark.parametrize("change", ["withdraw", "correct", "republish"])
def test_edition_lineage(base, observed, tmp_path, monkeypatch, change):
    root, source, proof = observed
    repo = copytree(source, tmp_path / "editions")
    event = next_push(repo, base[1], "correct" if change=="correct" else "withdraw", 10)
    clock(monkeypatch, DAY+"T22:11:00Z")
    settings = settings_for(event, event["timestamp"]) if change == "correct" else None
    proof["index_sha256"] = ev.observe(root, repo, "US", DAY, event, settings)
    proof["activity_ids"].append("10")
    if change == "republish":
        event = next_push(repo, event, "republish", 12)
        event["source_commit"] = base[1]["after"]
        clock(monkeypatch, DAY+"T22:13:00Z")
        proof["index_sha256"] = ev.observe(root, repo, "US", DAY, event,
                                         settings_for(event, event["timestamp"]))
        proof["activity_ids"].append("12")
    clock(monkeypatch, READY)
    evidence = ev.review(root, repo, "US", DAY, proof)
    plan = cohort.freeze(evidence, store.receipt_events(evidence),
                         lambda e,m: store.approved_snapshot(repo,e,m), READY)
    if change == "withdraw":
        assert plan["reason"] == "EDITION_WITHDRAWN"
    else:
        assert plan["edition"]["commit"] == event["after"] and plan["status"] == "ready"


@pytest.mark.parametrize("problem", ["missing", "changed", "conflict", "wrong_parent", "order", "tie"])
def test_untrusted_history(observed, problem):
    root, _, _ = observed
    first = ev._records(root/SCOPE, SCOPE)["one"]
    second = deepcopy(first)
    second["activity"].update(id="two", timestamp=DAY+"T22:08:00Z", kind="correct",
                              source_commit=first["activity"]["after"])
    second["verified_at"] = DAY+"T22:09:00Z"
    if problem in ("missing", "changed"):
        if problem=="missing":
            second["files"].pop("summary.json")
        else:
            second["files"]["summary.json"] = "e30="
        with pytest.raises(ValueError):
            ev._validate_record(second, SCOPE)
        return
    if problem=="conflict":
        second["activity"]["kind"] = "publish"
    if problem=="wrong_parent":
        second["activity"]["source_commit"] = "0"*40
    if problem=="order":
        second["verified_at"] = first["verified_at"]
    if problem=="tie":
        second["activity"]["timestamp"] = first["activity"]["timestamp"]
    with pytest.raises(ValueError):
        ev._lineage({"one":first, "two":second}, core.instant(READY))


def test_external_checkpoint_catches_coherent_rollback(observed, tmp_path):
    root, repo, proof = observed
    old = copytree(root, tmp_path / "old")
    ev.review(root, repo, "US", DAY, proof)
    trusted = ev.verify(root, "US", DAY, None)
    with pytest.raises(ValueError, match="CHECKPOINT"):
        ev.verify(old, "US", DAY, trusted)
    path = root / SCOPE / "review.json"
    path.write_bytes(path.read_bytes()+b" ")
    with pytest.raises(ValueError, match="CORRUPT"):
        ev.verify(root, "US", DAY, trusted)


def test_missing_settings_cannot_be_added_retroactively(tmp_path, base, monkeypatch):
    repo, event = base
    clock(monkeypatch, OBSERVED)
    proof = review_for(event, ev.observe(tmp_path, repo, "US", DAY, event))
    clock(monkeypatch, READY)
    with pytest.raises(ValueError, match="MISSING_SETTINGS"):
        ev.review(tmp_path, repo, "US", DAY, proof)
    with pytest.raises(ValueError, match="CONFLICTING"):
        ev.observe(tmp_path, repo, "US", DAY, event, settings_for(event))


def test_omitted_intermediate_manifest(tmp_path, base, observed, monkeypatch):
    root, source, proof = observed
    repo = copytree(source, tmp_path / "source")
    missed = next_push(repo, base[1], "correct", 10)
    last = next_push(repo, missed, "correct", 11)
    last["source_commit"] = base[1]["after"]
    clock(monkeypatch, DAY + "T22:15:00Z")
    proof["index_sha256"] = ev.observe(root, repo, "US", DAY, last, settings_for(last, last["timestamp"]))
    proof["activity_ids"].append("11")
    clock(monkeypatch, READY)
    with pytest.raises(ValueError, match="UNOBSERVED_EDITION"):
        ev.review(root, repo, "US", DAY, proof)


def test_concurrent_retries_and_interruption(tmp_path, monkeypatch, base):
    from concurrent.futures import ThreadPoolExecutor
    repo, event = base
    clock(monkeypatch, OBSERVED)

    def run(_):
        return ev.observe(tmp_path, repo, "US", DAY, event, settings_for(event))

    def interrupted(*_):
        raise OSError("synthetic disk failure")

    with monkeypatch.context() as patch:
        patch.setattr(core, "_atomic_write", interrupted)
        with pytest.raises(OSError):
            run(None)
    assert not list(tmp_path.rglob("*.json"))
    with ThreadPoolExecutor(2) as pool:
        assert len(set(pool.map(run, range(3)))) == 1
    assert len(list(tmp_path.rglob("*.json"))) == 1


def test_real_kr_cutoff_from_pinned_synthetic_files(base, tmp_path, monkeypatch):
    repo = copytree(base[0], tmp_path / "git")
    path = repo / core.CORE_PATH
    manifest = json.loads((path/"manifest.json").read_bytes())
    manifest["as_of"] = dict.fromkeys(core.TRACKS["KR"], DAY)
    for name in ev.FILES[1:]:
        raw = (path/name).read_text().replace("NASDAQ100", "KOSPI").replace("SP500", "KOSDAQ")
        raw = raw.replace("US", "KR").encode()
        (path/name).write_bytes(raw)
        manifest["files"][name].update(sha256=core.digest(raw), bytes=len(raw))
    (path/"manifest.json").write_bytes(core.encode(manifest))
    git(repo, "add", ".")
    git(repo, "-c", "user.name=Fixture", "-c", "user.email=sample@example.invalid", "commit", "-qm", "KR")
    event = dict(base[1], before=base[1]["after"], after=git(repo,"rev-parse","HEAD"))
    root = tmp_path / "archive"
    clock(monkeypatch, OBSERVED)
    proof = review_for(event, ev.observe(root, repo, "KR", DAY, event, settings_for(event)))
    proof.update(start=DAY+"T06:30:00Z", scope="KR/"+DAY)
    clock(monkeypatch, READY)
    approved = ev.review(root, repo, "KR", DAY, proof)
    assert approved["market"] == "KR"
    assert not (root/"US").exists()
    assert store.capture(tmp_path/"study", repo, approved, READY) == "ready"


@pytest.mark.parametrize("published", [READY, "2026-11-02T14:28:59Z", "2026-11-02T14:29:00Z"])
def test_review_is_immutable_after_late_withdrawal(tmp_path, base, observed, monkeypatch, published):
    root, source, proof = observed
    repo = copytree(source, tmp_path / "editions")
    ev.review(root, repo, "US", DAY, proof)
    path = root / SCOPE / "review.json"
    original = path.read_bytes()
    event = next_push(repo, base[1], "withdraw", 12)
    event["timestamp"] = published
    clock(monkeypatch, "2026-11-02T15:00:00Z")
    ev.observe(root, repo, "US", DAY, event)
    with pytest.raises(ValueError, match="ARCHIVE_CHANGED"):
        ev.review(root, repo, "US", DAY, proof)
    assert len(ev._records(root / SCOPE, SCOPE)) == 2
    assert path.read_bytes() == original
    checkpoint = ev.verify(root, "US", DAY, None)
    if core.instant(published) < cohort.session_details("US", DAY)[1]:
        with pytest.raises(ValueError, match="LATE_DISCOVERY"):
            ev.reviewed_input(root, "US", DAY, checkpoint)
    else:
        assert ev.reviewed_input(root, "US", DAY, checkpoint) == ev._load(path)["evidence"]
