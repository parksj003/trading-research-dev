"""Read the single Phase 1A summary after the view authorizes the user."""
import hashlib
import json
import re
from pathlib import Path
from urllib.parse import urlsplit

import requests

from portfolio_view import setting

MAX_SUMMARY_BYTES = 4_000_000
MAX_METADATA_BYTES = 128_000
ASSET_NAME = "summary.json"
RELEASE_TAG = "portfolio-cohorts-v1"
SUMMARY_PATH = Path("portfolio_cohorts", "v1", ASSET_NAME)
SHA256 = re.compile(r"[a-f0-9]{64}")
GITHUB_REPO = re.compile(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+")
ASSET_HOSTS = {"release-assets.githubusercontent.com", "objects.githubusercontent.com"}


def expected_contract_hash():
    value = str(setting("COHORT_RESEARCH_CONTRACT_SHA256")).strip()
    if not SHA256.fullmatch(value):
        raise ValueError("Missing or invalid Phase 1A contract pin")
    return value


def _read_local(directory):
    root = Path(directory).resolve()
    path = root / SUMMARY_PATH
    if path.resolve() != path:
        raise ValueError("Invalid summary path")
    try:
        if not path.is_file():
            return None
        with path.open("rb") as handle:
            raw = handle.read(MAX_SUMMARY_BYTES + 1)
    except FileNotFoundError:
        return None
    if len(raw) > MAX_SUMMARY_BYTES:
        raise ValueError("Phase 1A summary exceeds size limit")
    return raw


def _get(url, headers):
    return requests.get(url, headers=headers, timeout=(5, 20), stream=True, allow_redirects=False)


def _read_response(response, limit):
    if response.status_code != 200:
        raise ValueError("Phase 1A source unavailable")
    body = bytearray()
    for chunk in response.iter_content(chunk_size=65_536):
        if len(body) + len(chunk) > limit:
            raise ValueError("Phase 1A response exceeds size limit")
        body.extend(chunk)
    return bytes(body)


def _download_asset(url, headers):
    asset_headers = {**headers, "Accept": "application/octet-stream"}
    with _get(url, asset_headers) as response:
        if response.status_code == 404:
            return None
        if response.status_code != 302:
            return _read_response(response, MAX_SUMMARY_BYTES)
        redirect = response.headers.get("Location", "")
    target = urlsplit(redirect)
    if target.scheme != "https" or target.netloc not in ASSET_HOSTS:
        raise ValueError("Invalid Phase 1A asset redirect")
    # A signed asset URL needs no GitHub credential.
    with _get(redirect, {"Accept": "application/octet-stream"}) as response:
        return _read_response(response, MAX_SUMMARY_BYTES)


def _read_release(repo, token):
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    base = f"https://api.github.com/repos/{repo}"
    with _get(base, headers) as response:
        metadata = json.loads(_read_response(response, MAX_METADATA_BYTES))
    if (metadata["private"] is not True or metadata["visibility"] != "private"
            or metadata["full_name"].casefold() != repo.casefold()):
        raise ValueError("Phase 1A repository must be private")

    with _get(f"{base}/releases/tags/{RELEASE_TAG}", headers) as response:
        if response.status_code == 404:
            return None
        release = json.loads(_read_response(response, MAX_METADATA_BYTES))
    if release["tag_name"] != RELEASE_TAG or release["draft"] is not False:
        raise ValueError("Invalid Phase 1A release")
    assets = release["assets"]
    if assets == []:
        return None
    if not isinstance(assets, list) or len(assets) != 1 or assets[0]["name"] != ASSET_NAME:
        raise ValueError("Phase 1A release must contain only summary.json")
    asset = assets[0]
    asset_id, size = asset["id"], asset["size"]
    if (type(asset_id) is not int or asset_id <= 0 or type(size) is not int
            or not 0 < size <= MAX_SUMMARY_BYTES or asset["state"] != "uploaded"):
        raise ValueError("Invalid Phase 1A asset metadata")
    raw = _download_asset(f"{base}/releases/assets/{asset_id}", headers)
    if raw is not None:
        digest = asset.get("digest")
        if len(raw) != size or (digest and digest != "sha256:" + hashlib.sha256(raw).hexdigest()):
            raise ValueError("Phase 1A asset integrity check failed")
    return raw


def read_summary():
    local = str(setting("COHORT_RESEARCH_DIR")).strip()
    repo = str(setting("COHORT_RESEARCH_REPO")).strip()
    token = str(setting("COHORT_RESEARCH_TOKEN")).strip()
    if local:
        official_dir = str(setting("DATA_DIR")).strip()
        if repo or token or (official_dir and Path(local).resolve() == Path(official_dir).resolve()):
            raise ValueError("Phase 1A source must be separate from the official source")
        return _read_local(local)
    reserved_repos = {str(setting(key)).strip().casefold() for key in ("DATA_REPO", "PORTFOLIO_REPO")}
    reserved_tokens = {str(setting(key)).strip() for key in ("GITHUB_TOKEN", "PORTFOLIO_TOKEN")}
    if (not GITHUB_REPO.fullmatch(repo) or repo.endswith("/.") or repo.endswith("/..")
            or repo.casefold() in reserved_repos or not token or token in reserved_tokens):
        raise ValueError("Configure a separate private Phase 1A repository and read-only token")
    return _read_release(repo, token)
