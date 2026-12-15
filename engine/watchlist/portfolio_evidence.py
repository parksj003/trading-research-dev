"""Offline observer for one market/session. Never calls capture or evaluate."""
import argparse
from base64 import b64encode, b64decode
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import subprocess

from . import market_intelligence as core
from . import portfolio_cohorts as cohort
from . import portfolio_cohort_store as store

FILES = ("manifest.json", "summary.json", "candidates.csv", "sectors.csv")
FORMAT = "publication-evidence-v1"
SHA = re.compile("[0-9a-f]{64}")
COMMIT = re.compile("[0-9a-f]{40}")


def _now():
    return datetime.now(timezone.utc)


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _unique(pairs):
    result = dict(pairs)
    _require(len(result) == len(pairs), "DUPLICATE_FIELD")
    return result


def _parse(raw):
    return json.loads(raw, object_pairs_hook=_unique)


def _scope(market, session):
    key = store.safe_key(market, session)
    _require(core.calendar(market).is_session(session), "INVALID_SESSION")
    return key


def _validate_event(event):
    _require(isinstance(event, dict), "INVALID_EVENT")
    fields = {"id", "kind", "timestamp", "before", "after", "ref", "activity_type"}
    kind = event.get("kind")
    _require(kind in ("publish", "correct", "withdraw", "republish"), "INVALID_KIND")
    if kind != "publish":
        fields.add("source_commit")
        _require(COMMIT.fullmatch(event.get("source_commit", "")), "INVALID_SOURCE")
    _require(set(event) == fields, "INVALID_EVENT_FIELDS")
    _require(re.fullmatch(r"[a-zA-Z0-9_.-]{1,100}", event["id"]), "INVALID_ACTIVITY_ID")
    core._validate_receipt(event)
    _require(COMMIT.fullmatch(event["before"]) and event["before"] != event["after"], "INVALID_PARENT")
    _require(event["activity_type"] == "push", "FORCE_PUSH_REVIEW_REQUIRED")
    core.instant(event["timestamp"])


def _publication(repo, event, market, session):
    meta, files = core.source(repo, event)
    _require(meta["available_at"], "UNCHANGED_OR_UNKNOWN_MANIFEST")
    snapshot = core.snapshot(meta, files, market)
    _require(snapshot and snapshot["day"] == session and all(snapshot["ok"].values()),
             "CORE_SESSION_UNVERIFIED")
    raw = {name: core._read_core(repo, event["after"], name) for name in FILES}
    manifest = _parse(raw["manifest.json"])
    _parse(raw["summary.json"])
    _require(COMMIT.fullmatch(manifest["engine_commit"]), "INVALID_ENGINE")
    _require(core.digest(raw["manifest.json"]) == meta["source_manifest_hash"], "MANIFEST_CHANGED")
    return {name: b64encode(value).decode("ascii") for name, value in raw.items()}


def _validate_record(record, key):
    _require(record["format"] == FORMAT and record["scope"] == key, "WRONG_SCOPE")
    event = record["activity"]
    _validate_event(event)
    _require(core.instant(event["timestamp"]) <= core.instant(record["first_observed_at"])
             <= core.instant(record["verified_at"]), "INVALID_CHRONOLOGY")
    files = record["files"]
    if event["kind"] == "withdraw":
        _require(files == {} and record["settings"] is None, "INVALID_WITHDRAWAL")
        return
    _require(set(files) == set(FILES), "INCOMPLETE_ARCHIVE")
    raw = {name: b64decode(value, validate=True) for name, value in files.items()}
    manifest = _parse(raw["manifest.json"])
    if record["settings"] is not None:
        _settings(record["settings"], event["after"], manifest, core.instant(record["verified_at"]))
    for name in FILES[1:]:
        spec = manifest["files"][name]
        _require(len(raw[name]) == spec["bytes"] and core.digest(raw[name]) == spec["sha256"],
                 "FILE_INTEGRITY")


def _load(path):
    _require(not path.is_symlink(), "ARCHIVE_SYMLINK")
    raw = path.read_bytes()
    envelope = _parse(raw)
    record = envelope["record"]
    _require(raw == core.encode({"record": record, "sha256": cohort.identity(record)}),
             "ARCHIVE_CORRUPT")
    return record


def _save(path, record):
    _require(not path.is_symlink(), "ARCHIVE_SYMLINK")
    store.write_once(path, {"record": record, "sha256": cohort.identity(record)})


def _records(directory, key):
    records = {}
    for path in sorted((directory / "events").glob("*.json")):
        record = _load(path)
        _validate_record(record, key)
        activity = record["activity"]["id"]
        _require(path.stem == core.digest(activity.encode()), "EVENT_PATH_MISMATCH")
        records[activity] = record
    return records


def _index(records):
    return cohort.identity({k: cohort.identity(v) for k, v in records.items()})


def _separate(root, repo):
    # Git accepts a subdirectory as -C. Use the worktree root for both
    # isolation and path-limited history queries.
    result = subprocess.run(["git", "-C", repo, "rev-parse", "--show-toplevel"],
                            capture_output=True, check=True)
    top = os.fsdecode(result.stdout.removesuffix(b"\n"))
    _require(Path(top).is_absolute(), "UNKNOWN_REPOSITORY")
    left, right = root.resolve(), Path(top).resolve(strict=True)
    _require(repo.resolve(strict=True).is_relative_to(right), "UNKNOWN_REPOSITORY")
    _require(not left.is_relative_to(right) and not right.is_relative_to(left), "ROOT_OVERLAP")
    return right


def _outside_git(destination):
    # Check all ancestors, including missing directories and both sides of
    # aliases. A .git file can identify a linked worktree or submodule.
    for leaf in {destination.absolute(), destination.resolve()}:
        for folder in (leaf, *leaf.parents):
            _require(folder.name.lower() != ".git", "ROOT_OVERLAP")
            try:
                (folder / ".git").lstat()
            except FileNotFoundError:
                pass
            else:
                raise ValueError("ROOT_OVERLAP")
            # Bare repositories and separate Git metadata lack a .git entry.
            if (folder / "HEAD").is_file():
                _require(not any((folder / name).exists()
                                 for name in ("objects", "refs", "commondir")), "ROOT_OVERLAP")


def _directory(root, key):
    path = root / key
    _outside_git(path / "events")
    for item in (root, path.parent, path, path / "events", path / "review.json", path / ".writer.lock"):
        _require(not item.is_symlink(), "ARCHIVE_SYMLINK")
    return path


def observe(root, repo, market, session, event, settings=None):
    """One externally supplied, authenticated main activity. Pin all reads to its SHA."""
    repo = _separate(root, repo)
    key = _scope(market, session)
    _validate_event(event)
    directory = _directory(root, key)
    with store.locked(directory):
        records = _records(directory, key)
        if event["id"] in records:
            existing = records[event["id"]]
            _require(existing["activity"] == event and existing["settings"] == settings,
                     "CONFLICTING_ACTIVITY")
            return _index(records)
        first = _now()
        _require(core.instant(event["timestamp"]) <= first, "FUTURE_PUBLICATION")
        _require(core._is_ancestor(repo, event["before"], event["after"]), "UNKNOWN_ANCESTRY")
        files = {}
        if event["kind"] != "withdraw":
            files = _publication(repo, event, market, session)
        record = dict(format=FORMAT, scope=key, activity=event, files=files, settings=settings,
                      first_observed_at=first.isoformat(), verified_at=_now().isoformat())
        _validate_record(record, key)
        path = directory / "events" / (core.digest(event["id"].encode()) + ".json")
        _save(path, record)
        records[event["id"]] = record
        return _index(records)


def _lineage(records, cutoff):
    ordered = sorted(records.values(), key=lambda r: core.instant(r["activity"]["timestamp"]))
    current = withdrawn = last_time = last_known = None
    events = []
    for record in ordered:
        activity = record["activity"]
        at = core.instant(activity["timestamp"])
        if at >= cutoff:
            continue
        observed = core.instant(record["verified_at"])
        _require(observed < cutoff, "LATE_DISCOVERY")
        _require(last_time is None or (last_time < at and last_known < observed),
                 "AMBIGUOUS_EDITION_ORDER")
        last_time, last_known = at, observed
        kind = activity["kind"]
        if kind == "publish":
            _require(current is None and withdrawn is None, "MISSING_LINEAGE")
        elif kind == "republish":
            _require(withdrawn == activity["source_commit"], "INVALID_REPUBLICATION")
        else:
            _require(current == activity["source_commit"], "INVALID_LINEAGE")
        common = dict(available_at=record["verified_at"], evidence_at=record["verified_at"])
        if kind == "withdraw":
            withdrawn, current = current, None
            events.append(dict(kind="withdraw", source_commit=withdrawn, **common))
        else:
            current, withdrawn = activity["after"], None
            receipt = {k: activity[k] for k in ("id", "timestamp", "before", "after", "ref", "activity_type")}
            receipt.update(evidence_at=record["verified_at"], first_observed_at=record["first_observed_at"])
            manifest = b64decode(record["files"]["manifest.json"], validate=True)
            events.append(dict(kind="publish", receipt=receipt, manifest_hash=core.digest(manifest), **common))
    return events, current


def _settings(proof, commit, manifest, verified_at):
    _require(isinstance(proof, dict), "MISSING_SETTINGS_PROOF")
    _require(set(proof) == {"commit", "engine_commit", "screen", "observed_at", "source_sha256"},
             "INVALID_SETTINGS_PROOF")
    _require(proof["commit"] == commit and proof["engine_commit"] == manifest["engine_commit"]
             and SHA.fullmatch(proof["source_sha256"]), "WRONG_SETTINGS_SOURCE")
    _require(core.instant(manifest["generated_at"]) <= core.instant(proof["observed_at"]) <= verified_at,
             "SETTINGS_CHRONOLOGY")
    settings = proof["screen"]
    _require(set(settings) == set(cohort.SCREEN_KEYS), "MISSING_SETTING")
    for key, value in settings.items():
        bound = 1 if "per_trade" in key or key == "slippage_pct" else 100
        _require(type(value) in (int, float) and math.isfinite(value) and 0 <= value <= bound,
                 "INVALID_SETTING")
    return settings


def review(root, repo, market, session, attestation):
    """Require independent coverage and settings attestations. Never infer completeness."""
    repo = _separate(root, repo)
    key = _scope(market, session)
    directory = _directory(root, key)
    _, cutoff = cohort.session_details(market, session)
    with store.locked(directory):
        records = _records(directory, key)
        now = _now()
        a = attestation
        _require(set(a) == {"scope", "index_sha256", "coverage_sha256", "start", "observed_through",
                            "complete", "activity_ids"}, "INVALID_REVIEW")
        _require(a["complete"] is True and a["scope"] == key and SHA.fullmatch(a["coverage_sha256"]),
                 "INCOMPLETE_COVERAGE")
        _require(a["index_sha256"] == _index(records), "ARCHIVE_CHANGED")
        start, through = core.instant(a["start"]), core.instant(a["observed_through"])
        _require(start <= core._session_close(market, session) and cutoff <= through <= now,
                 "WINDOW_INCOMPLETE")
        expected = a["activity_ids"]
        _require(isinstance(expected, list) and len(expected) == len(set(expected))
                 and set(expected) == set(records) and records, "ACTIVITY_GAP")
        _require(all(start <= core.instant(r["activity"]["timestamp"]) and
                     core.instant(r["verified_at"]) <= through for r in records.values()), "OUTSIDE_WINDOW")
        ordered = sorted(records.values(), key=lambda r: core.instant(r["activity"]["timestamp"]))
        for previous, latest in zip(ordered, ordered[1:]):
            parent, child = previous["activity"]["after"], latest["activity"]["before"]
            _require(core._is_ancestor(repo, parent, child), "DISCONNECTED_HISTORY")
            # Non-publication commits may intervene but must leave the manifest untouched.
            if parent != child:
                changes = subprocess.check_output(["git", "-C", repo, "rev-list", "--full-history",
                                                   f"{parent}..{child}", "--", core.CORE_PATH+"manifest.json"])
                _require(not changes.strip(), "UNOBSERVED_EDITION")
        events, commit = _lineage(records, cutoff)
        _require(events, "NO_TIMELY_EDITION")
        screen = {}
        if commit:
            selected = records[events[-1]["receipt"]["id"]]
            manifest = _parse(b64decode(selected["files"]["manifest.json"], validate=True))
            screen = _settings(selected["settings"], commit, manifest, core.instant(selected["verified_at"]))
        evidence = dict(market=market, session=session, complete=True, observed_through=through.isoformat(),
                        events=events, screen_source_commit=commit, screen=screen)
        normalized = store.receipt_events(evidence)
        edition, _, reason = cohort.select_edition(normalized, cutoff)
        if commit:
            _require(edition and edition["commit"] == commit, "INVALID_SELECTION")
            snapshot = store.approved_snapshot(repo, edition, market)
            _require(snapshot and snapshot["day"] == session and all(snapshot["ok"].values()),
                     "SOURCE_UNVERIFIED")
            cohort.risk_caps(snapshot, screen, market)
        else:
            _require(reason == "EDITION_WITHDRAWN", "INVALID_WITHDRAWAL")
        _save(directory / "review.json", dict(attestation=a, evidence=evidence,
                                              screen_sha256=cohort.identity(screen),
                                              contract_hash=cohort.identity(cohort.contract())))
        return evidence


def verify(root, market, session, expected):
    """Check a quiescent backup against its independently retained checkpoint."""
    key = _scope(market, session)
    directory = _directory(root, key)
    records = _records(directory, key)
    _require(records, "EMPTY_ARCHIVE")
    path = directory / "review.json"
    review_hash = cohort.identity(_load(path)) if path.exists() else None
    digest = cohort.identity(dict(scope=key, index=_index(records), review=review_hash))
    if expected is not None:
        _require(digest == expected, "CHECKPOINT_MISMATCH")
    return digest


def reviewed_input(root, market, session, expected):
    """Return a checked handoff for a separately approved caller, without writing a study."""
    key = _scope(market, session)
    directory = _directory(root, key)
    _require(expected and SHA.fullmatch(expected), "MISSING_CHECKPOINT")
    _require((directory / "review.json").is_file(), "MISSING_REVIEW")
    with store.locked(directory):
        verify(root, market, session, expected)
        record = _load(directory / "review.json")
        _require(record["contract_hash"] == cohort.identity(cohort.contract()), "CONTRACT_CHANGED")
        records = _records(directory, key)
        approved = record["attestation"]
        ids = set(approved["activity_ids"])
        _require(ids <= records.keys() and
                 _index({k: records[k] for k in ids}) == approved["index_sha256"], "REVIEW_CHANGED")
        _, cutoff = cohort.session_details(market, session)
        for activity in records.keys() - ids:
            _require(core.instant(records[activity]["activity"]["timestamp"]) >= cutoff,
                     "LATE_DISCOVERY")
        return record["evidence"]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("observe", "review", "checkpoint", "verify"))
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--market", required=True, choices=core.TRACKS)
    parser.add_argument("--session", required=True)
    parser.add_argument("--repo", type=Path)
    parser.add_argument("--input", type=Path)
    parser.add_argument("--settings", type=Path)
    parser.add_argument("--expected")
    args = parser.parse_args(argv)
    if os.getenv("PORTFOLIO_EVIDENCE_ENABLED", "").lower() != "true":
        print("Publication evidence is OFF.")
        return
    root = args.root / FORMAT
    if args.command in ("checkpoint", "verify"):
        if args.command == "verify" and not args.expected:
            parser.error("verify requires --expected")
        print(verify(root, args.market, args.session, args.expected))
        return
    if not args.repo or not args.input:
        parser.error("observe and review require --repo and --input")
    payload = _parse(args.input.read_bytes())
    if args.command == "observe":
        settings = _parse(args.settings.read_bytes()) if args.settings else None
        print(observe(root, args.repo, args.market, args.session, payload, settings))
    else:
        review(root, args.repo, args.market, args.session, payload)
        print("Reviewed evidence stored.")


if __name__ == "__main__":
    main()
