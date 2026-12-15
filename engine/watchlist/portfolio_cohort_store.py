"""Explicit, default-off command for private cohort capture and evaluation."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess

from . import market_intelligence as core
from . import portfolio_cohorts as cohort
from .exit_experiment_publish import cached_prices
from .exit_policy_experiments import stamp

ROOT = Path("portfolio_cohorts/v1")
MAX_SUMMARY_BYTES = 4_000_000
COMPLETE = {"complete", "unfilled", "no_candidate"}
RECOVERY_SUMMARY = "recovery-summary.json"
COMMITTED_SUMMARY = "committed-summary.json"
PREVIOUS_SUMMARY = "previous-summary.json"


def approved_snapshot(repo, event, market):
    receipt = event["receipt"]
    try:
        meta, files = core.source(repo, receipt)
    except (KeyError, ValueError, subprocess.CalledProcessError):
        return None
    if not meta["available_at"] or not meta.get("source_config_hash"):
        return None
    if event.get("manifest_hash") not in (None, meta["source_manifest_hash"]):
        return None
    parent = receipt.get("before")
    if receipt["activity_type"] == "push" and parent != "0" * 40 and not core._is_ancestor(repo, parent, event["commit"]):
        return None
    manifest = json.loads(core._read_core(repo, event["commit"], "manifest.json"))
    if (
        manifest.get("tactical_calculation_version") != "tactical-session-v2"
        or manifest.get("compass_calculation_version") != "regime-budget-v1.1"
        or not re.fullmatch("[0-9a-f]{40}", manifest.get("engine_commit") or "")
    ):
        return None
    try:
        snapshot = core.snapshot(meta, files, market)
    except (KeyError, ValueError):
        return None
    if snapshot:
        snapshot["published_limits"] = files["summary.json"].get("market_limits", {}).get(market, {})
        snapshot["edition_metadata"] = {
            "generated_at": meta["generated_at"], "published_at": meta["available_at"],
            "source_manifest_hash": meta["source_manifest_hash"],
            "source_config_hash": meta["source_config_hash"], "source_run_id": meta["source_run_id"],
            "engine_commit": manifest["engine_commit"],
        }
    return snapshot


def receipt_events(evidence):
    events = []
    for event in evidence["events"]:
        kind = event["kind"]
        if kind == "publish":
            receipt = event["receipt"]
            core._validate_receipt(receipt)
            commit = receipt["after"]
            available = stamp(event["available_at"])
            published = stamp(receipt["timestamp"])
            receipt_known = stamp(receipt.get("evidence_at", receipt["timestamp"]))
            if published > available or published > receipt_known:
                raise ValueError("PUBLICATION_CHRONOLOGY")
            at = max(receipt_known, stamp(event.get("evidence_at", event["available_at"])))
            event_hash = event.get("manifest_hash")
            normalized = dict(kind=kind, commit=commit, receipt=dict(receipt, timestamp=published.isoformat()),
                              available_at=available.isoformat(), evidence_at=at.isoformat())
            if event_hash is not None:
                if not isinstance(event_hash, str) or not re.fullmatch("[0-9a-f]{64}", event_hash):
                    raise ValueError("INVALID_MANIFEST_HASH")
                normalized["manifest_hash"] = event_hash
            events.append(normalized)
        elif kind == "withdraw":
            commit = event["source_commit"]
            if not re.fullmatch("[0-9a-f]{40}", commit):
                raise ValueError("INVALID_WITHDRAWAL_SOURCE")
            events.append(dict(kind=kind, commit=commit, available_at=event["available_at"],
                               evidence_at=event["evidence_at"]))
        else:
            raise ValueError("INVALID_EDITION_EVENT")
    return events


@contextmanager
def locked(root):
    root.mkdir(parents=True, exist_ok=True)
    with (root / ".writer.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def write_once(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    data = core.encode(value)
    if path.exists():
        if path.read_bytes() != data:
            raise ValueError("IMMUTABLE_RESEARCH_CONFLICT")
    else:
        core._atomic_write(path, data)


def summary_bytes(body):
    data = core.encode({"sha256": cohort.identity(body), "body": body})
    if len(data) > MAX_SUMMARY_BYTES:
        raise ValueError("RESEARCH_SUMMARY_LIMIT")
    return data


def checked_summary(raw, contract_hash):
    if len(raw) > MAX_SUMMARY_BYTES:
        raise ValueError("RESEARCH_SUMMARY_LIMIT")
    envelope = json.loads(raw)
    body = envelope.get("body") if isinstance(envelope, dict) else None
    if (not isinstance(body, dict) or body.get("version") != "v1"
            or body.get("model") != "conditional_open" or not isinstance(body.get("cohorts"), dict)
            or body.get("contract_hash") != contract_hash or cohort.identity(body) != envelope.get("sha256")):
        raise ValueError("RESEARCH_SUMMARY_INTEGRITY")
    return body


def load_summary(root, contract_hash):
    """Select a verified commit and check every available summary without writing."""
    committed = root / COMMITTED_SUMMARY
    mirrors = (root / "summary.json", root / RECOVERY_SUMMARY)
    previous = root / PREVIOUS_SUMMARY
    if not committed.is_file():
        if (any(path.exists() for path in (*mirrors, previous, committed))
                or any((root / "inputs").rglob("*.json"))
                or any((root / "evaluations").glob("*.json"))
                or any((root / "late-evidence").rglob("*.json"))):
            raise ValueError("RESEARCH_SUMMARY_RECOVERY_REQUIRED")
        summary = {"version": "v1", "model": "conditional_open", "contract_hash": contract_hash, "cohorts": {}}
        return summary, summary_bytes(summary)

    raw = committed.read_bytes()
    summary = checked_summary(raw, contract_hash)
    for path in (*mirrors, previous):
        if not path.is_file():
            if path.exists() or (path in mirrors and summary["cohorts"]):
                raise ValueError("RESEARCH_SUMMARY_RECOVERY_REQUIRED")
            continue
        copy_raw = path.read_bytes()
        if copy_raw == raw:
            continue
        copy = checked_summary(copy_raw, contract_hash)
        if copy != summary and not advances_summary(root, copy, summary):
            raise ValueError("RESEARCH_SUMMARY_RECOVERY_REQUIRED")
    return summary, raw


def replace_summary(path, data):
    if not path.exists() or path.read_bytes() != data:
        core._atomic_write(path, data)


def promote(root, summary, committed_raw, data):
    if data != committed_raw:
        if summary["cohorts"]:
            replace_summary(root / PREVIOUS_SUMMARY, committed_raw)
        # The witness is the commit point. Both public-facing copies follow it.
        core._atomic_write(root / COMMITTED_SUMMARY, data)
    replace_summary(root / RECOVERY_SUMMARY, data)
    replace_summary(root / "summary.json", data)


def safe_key(market, session):
    if market not in core.TRACKS or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", session):
        raise ValueError("INVALID_COHORT_KEY")
    return f"{market}/{session}"


def price_seals(previous):
    if previous.get("seals"):
        # Legacy per-strategy hashes cannot certify a shared price history.
        raise ValueError("RESEARCH_PRICE_SEAL_REVIEW_REQUIRED")
    return {ticker: dict(checkpoints) for ticker, checkpoints in previous.get("price_seals", {}).items()}


def extend_price_seals(rows, previous):
    seals = price_seals(previous)
    for row in rows:
        if row["status"] not in COMPLETE:
            continue
        for ticker, trade in row.get("trades", {}).items():
            checkpoints = seals.setdefault(ticker, {})
            day, fingerprint = trade["price_through"], trade["price_hash"]
            if checkpoints.setdefault(day, fingerprint) != fingerprint:
                raise ValueError("SHARED_PRICE_EVIDENCE_CONFLICT")
    return seals


def previous_revision(root, previous):
    if not previous:
        return {}
    evaluation_hash = previous["evaluation_hash"]
    if not re.fullmatch("[0-9a-f]{64}", evaluation_hash):
        raise ValueError("RESEARCH_EVALUATION_INTEGRITY")
    raw = (root / "evaluations" / (evaluation_hash + ".json")).read_bytes()
    if core.digest(raw) != evaluation_hash:
        raise ValueError("RESEARCH_EVALUATION_INTEGRITY")
    return json.loads(raw)


def advances_summary(root, older, newer):
    """Check revision order and retention of every previously sealed price."""
    earlier = older["cohorts"]
    later = newer["cohorts"]
    if not earlier.keys() <= later.keys() or earlier == later:
        return False
    for key, entry in later.items():
        prior = earlier.get(key)
        if prior == entry:
            continue
        if prior is not None and (
            entry["input_hash"] != prior["input_hash"]
            or stamp(entry["evaluated_at"]) <= stamp(prior["evaluated_at"])
        ):
            return False

        revision = previous_revision(root, entry)
        prior_revision = previous_revision(root, prior)
        if revision.get("input_hash") != entry["input_hash"] or (
            prior is not None and prior_revision.get("input_hash") != prior["input_hash"]
        ):
            raise ValueError("RESEARCH_EVALUATION_INTEGRITY")
        checkpoints = price_seals(revision)
        for ticker, sealed in price_seals(prior_revision).items():
            if not sealed.items() <= checkpoints.get(ticker, {}).items():
                return False
    return True


def prepare_evaluation(root, summary, plan, rows, evaluated_at):
    key = safe_key(plan["market"], plan["session"])
    previous = summary["cohorts"].get(key)
    evaluated_at = stamp(evaluated_at).isoformat()
    plan_hash = cohort.identity(plan)
    if previous and previous["input_hash"] != plan_hash:
        raise ValueError("RESEARCH_INPUT_CONFLICT")
    if previous and stamp(previous["evaluated_at"]) > stamp(evaluated_at):
        raise ValueError("OLDER_EVALUATION")
    old = previous_revision(root, previous)
    revision = dict(input_hash=plan_hash, rows=rows, price_seals=extend_price_seals(rows, old))
    revision_hash = cohort.identity(revision)
    if previous and previous["evaluated_at"] == evaluated_at and previous["evaluation_hash"] != revision_hash:
        raise ValueError("EVALUATION_TIME_CONFLICT")
    entry = dict(
        market=plan["market"], session=plan["session"], evaluated_at=evaluated_at,
        input_hash=plan_hash, evaluation_hash=revision_hash,
        ineligible_selected=plan.get("ineligible_selected"),
        rows=[{k: v for k, v in row.items() if k != "trades"} for row in rows],
    )
    updated = dict(summary, cohorts={**summary["cohorts"], key: entry})
    return revision_hash, revision, summary_bytes(updated)


def save_evaluation(root, summary, committed_raw, revision_hash, revision, data):
    write_once(root / "evaluations" / (revision_hash + ".json"), revision)
    promote(root, summary, committed_raw, data)


def preserve_late_evidence(root, key, events, cutoff, observed_through):
    for event in events:
        _, known = cohort.source_time(event)
        if cutoff <= known <= observed_through:
            digest = cohort.identity(event)
            write_once(root / "late-evidence" / key / (digest + ".json"), event)


def capture(root, repo, evidence, now):
    key = safe_key(evidence["market"], evidence["session"])
    events = receipt_events(evidence)
    observed_through = stamp(evidence["observed_through"])
    if observed_through > stamp(now):
        raise ValueError("OBSERVATION_AFTER_CURRENT_TIME")
    with locked(root):
        contract = cohort.contract()
        contract_hash = cohort.identity(contract)
        contract_path = root / "contract.json"
        prior_contract = contract_path.is_file()
        if prior_contract and core.digest(contract_path.read_bytes()) != contract_hash:
            raise ValueError("RESEARCH_CONTRACT_CHANGED")
        if not prior_contract and any((root / name).exists() for name in (
            COMMITTED_SUMMARY, "summary.json", RECOVERY_SUMMARY, PREVIOUS_SUMMARY,
        )):
            raise ValueError("RESEARCH_CONTRACT_MISSING")
        summary, committed_raw = load_summary(root, contract_hash)
        path = root / "inputs" / (key + ".json")
        committed_input = summary["cohorts"].get(key)
        new_input = not path.exists()
        if new_input:
            if committed_input is not None:
                raise ValueError("RESEARCH_INPUT_INTEGRITY")
            plan = cohort.freeze(evidence, events, lambda e, m: approved_snapshot(repo, e, m), now)
        else:
            original = json.loads(path.read_bytes())
            verify_input(original, contract_hash, committed_input)
            plan = original["plan"]
            if safe_key(plan["market"], plan["session"]) != key:
                raise ValueError("RESEARCH_INPUT_IDENTITY")
        prepared = None
        if key not in summary["cohorts"]:
            # Capture never reads prices, including when freezing a verified historical edition.
            rows = cohort.pending_rows(plan)
            prepared = prepare_evaluation(root, summary, plan, rows, plan["cutoff"])
        if not prior_contract:
            write_once(contract_path, contract)
        if not summary["cohorts"]:
            # Initialize the empty commit and mirrors before staging the first input.
            # Any missing mirror is recoverable only while this empty witness remains.
            replace_summary(root / COMMITTED_SUMMARY, committed_raw)
            promote(root, summary, committed_raw, committed_raw)
        if new_input:
            write_once(path, dict(plan=plan, sha256=cohort.identity(plan), contract_hash=contract_hash))
        preserve_late_evidence(root, key, events, stamp(plan["cutoff"]), observed_through)
        if prepared is not None:
            save_evaluation(root, summary, committed_raw, *prepared)
        else:
            promote(root, summary, committed_raw, committed_raw)
        return plan["status"]


def verify_input(original, contract_hash, committed_input):
    if (original["contract_hash"] != contract_hash or original["sha256"] != cohort.identity(original["plan"])
            or (committed_input is not None and original["sha256"] != committed_input["input_hash"])):
        raise ValueError("RESEARCH_INPUT_INTEGRITY")


def evaluate(root, market, session, load_prices, now):
    key = safe_key(market, session)
    with locked(root):
        contract_hash = cohort.identity(cohort.contract())
        if core.digest((root / "contract.json").read_bytes()) != contract_hash:
            raise ValueError("RESEARCH_CONTRACT_CHANGED")
        summary, committed_raw = load_summary(root, contract_hash)
        committed_input = summary["cohorts"].get(key)
        if committed_input is None:
            raise ValueError("RESEARCH_SUMMARY_RECOVERY_REQUIRED")
        path = root / "inputs" / (key + ".json")
        if not path.is_file():
            raise ValueError("RESEARCH_INPUT_INTEGRITY")
        original = json.loads(path.read_bytes())
        verify_input(original, contract_hash, committed_input)
        plan = original["plan"]
        if safe_key(plan["market"], plan["session"]) != key:
            raise ValueError("RESEARCH_INPUT_IDENTITY")
        old = previous_revision(root, committed_input)
        rows = cohort.evaluate(plan, load_prices, now, price_seals(old))
        save_evaluation(root, summary, committed_raw, *prepare_evaluation(root, summary, plan, rows, now))
        return rows


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    freeze = commands.add_parser("capture")
    freeze.add_argument("--repo", type=Path, required=True)
    freeze.add_argument("--evidence", type=Path, required=True)
    review = commands.add_parser("evaluate")
    review.add_argument("--market", choices=core.TRACKS, required=True)
    review.add_argument("--session", required=True)
    review.add_argument("--data", type=Path, required=True)
    for command in (freeze, review):
        command.add_argument("--output-root", type=Path, required=True)
    args = parser.parse_args(argv)
    if os.getenv("PORTFOLIO_COHORTS_ENABLED", "").lower() != "true":
        print("Portfolio cohort research is OFF.")
        return
    root = args.output_root / ROOT
    now = datetime.now(timezone.utc)
    if args.command == "capture":
        status = capture(root, args.repo, json.loads(args.evidence.read_bytes()), now)
        print("Cohort capture:", status)
    else:
        rows = evaluate(root, args.market, args.session, lambda m, t: cached_prices(args.data, m, t), now)
        print("Cohort evaluations:", ", ".join(row["status"] for row in rows))


if __name__ == "__main__":
    main()
