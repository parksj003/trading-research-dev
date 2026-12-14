import hashlib
import json
from unittest.mock import Mock

import pytest
from requests import Response

import portfolio_cohort_source as source

BASE = "https://api.github.com/repos/test/phase1a-summary"
TAG = BASE + "/releases/tags/portfolio-cohorts-v1"
ASSET = BASE + "/releases/assets/100"
SIGNED = "https://release-assets.githubusercontent.com/download?signature=synthetic"
PAYLOAD = b'{"synthetic": true}'
PRIVATE = {"private": True, "visibility": "private", "full_name": "test/phase1a-summary"}
SUMMARY = {"id": 100, "name": "summary.json", "state": "uploaded", "size": len(PAYLOAD),
           "digest": "sha256:" + hashlib.sha256(PAYLOAD).hexdigest()}


def response(status, body=b"", **headers):
    result = Response()
    result.status_code = status
    result.headers.update(headers)
    result._content = body if isinstance(body, bytes) else json.dumps(body).encode()
    result._content_consumed = True
    return result


def release(*assets):
    return response(200, {"tag_name": "portfolio-cohorts-v1", "draft": False, "assets": assets})


@pytest.fixture
def settings(monkeypatch):
    settings = {
        "COHORT_RESEARCH_REPO": "test/phase1a-summary",
        "COHORT_RESEARCH_TOKEN": "phase1a-test-token",
        "DATA_REPO": "test/official",
        "GITHUB_TOKEN": "official-test-token",
    }
    monkeypatch.setattr(source, "setting", lambda key: settings.get(key, ""))
    return settings


@pytest.mark.parametrize("redirect", (False, True))
def test_private_release_downloads_exactly_one_asset(settings, monkeypatch, redirect):
    responses = [response(200, PRIVATE), release(SUMMARY)]
    if redirect:
        responses.append(response(302, Location=SIGNED))
    responses.append(response(200, PAYLOAD))
    get = Mock(side_effect=responses)
    monkeypatch.setattr(source.requests, "get", get)

    assert source.read_summary() == PAYLOAD
    assert [call.args[0] for call in get.call_args_list] == [BASE, TAG, ASSET] + ([SIGNED] if redirect else [])
    for call in get.call_args_list[:3]:
        assert call.kwargs["headers"]["Authorization"] == "Bearer phase1a-test-token"
        assert call.kwargs["stream"] is True
        assert call.kwargs["allow_redirects"] is False
    assert get.call_args_list[2].kwargs["headers"]["Accept"] == "application/octet-stream"
    if redirect:
        assert "Authorization" not in get.call_args.kwargs["headers"]


@pytest.mark.parametrize("metadata", (response(401), response(404), response(200, {**PRIVATE, "private": False}),
                                      response(200, {**PRIVATE, "visibility": "internal"})))
def test_no_release_requested_without_confirmed_private_repo(settings, monkeypatch, metadata):
    get = Mock(return_value=metadata)
    monkeypatch.setattr(source.requests, "get", get)
    with pytest.raises(ValueError):
        source.read_summary()
    assert get.call_count == 1 and get.call_args.args[0] == BASE


@pytest.mark.parametrize("setting_name,value", (("COHORT_RESEARCH_REPO", "TEST/OFFICIAL"),
                                                ("COHORT_RESEARCH_TOKEN", ""),
                                                ("COHORT_RESEARCH_TOKEN", "official-test-token")))
def test_no_fallback_to_official_repo_or_token(settings, monkeypatch, setting_name, value):
    settings[setting_name] = value
    get = Mock()
    monkeypatch.setattr(source.requests, "get", get)
    with pytest.raises(ValueError):
        source.read_summary()
    get.assert_not_called()


@pytest.mark.parametrize("asset_response", (response(302, Location="https://example.test/summary.json"),
                                            response(200, PAYLOAD + b" "),
                                            response(200, b"a" * len(PAYLOAD))))
def test_invalid_redirect_size_or_digest_is_rejected(settings, monkeypatch, asset_response):
    get = Mock(side_effect=[response(200, PRIVATE), release(SUMMARY), asset_response])
    monkeypatch.setattr(source.requests, "get", get)
    with pytest.raises(ValueError):
        source.read_summary()
    assert get.call_count == 3 and get.call_args.args[0] == ASSET


def test_missing_summary_and_summary_only_release(settings, monkeypatch):
    unexpected = {**SUMMARY, "name": "inputs.json", "id": 101}
    get = Mock(side_effect=[response(200, PRIVATE), release(SUMMARY, unexpected)])
    monkeypatch.setattr(source.requests, "get", get)
    with pytest.raises(ValueError):
        source.read_summary()
    assert get.call_count == 2

    get.side_effect = [response(200, PRIVATE), response(404)]
    assert source.read_summary() is None

    get.side_effect = [response(200, PRIVATE), release(SUMMARY), response(404)]
    assert source.read_summary() is None


def test_source_caps_download_before_completion(settings, monkeypatch):
    get = Mock(side_effect=[response(200, PRIVATE), release(SUMMARY), response(200, PAYLOAD * 8)])
    monkeypatch.setattr(source.requests, "get", get)
    monkeypatch.setattr(source, "MAX_SUMMARY_BYTES", len(PAYLOAD) * 2)
    with pytest.raises(ValueError, match="size limit"):
        source.read_summary()
