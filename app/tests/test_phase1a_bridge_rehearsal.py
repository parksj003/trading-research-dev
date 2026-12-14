"""Exercise the real operational entry point with an engine-generated fixture."""
import hashlib
import json
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from streamlit.testing.v1 import AppTest

import app
import portfolio_cohort_source as source
from portfolio_cohort_source import SUMMARY_PATH
from test_portfolio_cohort_source import ASSET, BASE, PRIVATE, SUMMARY, TAG, release, response

FIXTURE = Path(__file__).parent / "fixtures" / "portfolio_cohorts_synthetic.json"
USER_EMAIL = "research@example.test"


class ResearchUser(dict):
    def __init__(self, email=USER_EMAIL, *, logged_in=True, verified=True):
        super().__init__(email=email, email_verified=verified)
        self.is_logged_in = logged_in


@pytest.fixture
def operational_route(monkeypatch, tmp_path):
    raw = FIXTURE.read_bytes()
    root = tmp_path / "research"
    path = root / SUMMARY_PATH
    path.parent.mkdir(parents=True)
    path.write_bytes(raw)
    for name in ("PORTFOLIO_COHORTS_ENABLED", "COHORT_RESEARCH_REPO", "COHORT_RESEARCH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("COHORT_RESEARCH_DIR", str(root))
    monkeypatch.setenv("COHORT_RESEARCH_CONTRACT_SHA256", json.loads(raw)["body"]["contract_hash"])
    monkeypatch.setenv("PORTFOLIO_ALLOWED_EMAILS", USER_EMAIL)

    reads = []
    original = Path.open

    def open_file(target, *args, **kwargs):
        if target.is_relative_to(root):
            reads.append(target.relative_to(root))
        return original(target, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_file)
    at = AppTest.from_string("from app import main\nmain()", default_timeout=15)
    at.session_state["main_page"] = "🧪 4. 실전 검증"
    with (
        patch.object(app, "get_source", return_value={"mode": "local", "dir": "synthetic"}),
        patch.object(app, "fetch_manifest", return_value={"run_id": "synthetic"}),
        patch.object(app, "load_bundle", return_value=app.Bundle(man={}, summ={})),
        patch.object(app, "render_banner"),
        patch.object(app, "load_exit_publication", return_value=(None, None)),
        patch.object(app, "render_exit_experiments") as exits,
        patch.object(app, "render_tracking") as tracking,
        patch.object(app.st, "user", ResearchUser()),
    ):
        yield at, path, reads, exits, tracking


def test_default_off_retains_validation_choices_and_reads_no_research(operational_route):
    at, _, reads, exits, tracking = operational_route
    at.run()
    assert not at.exception
    assert not at.checkbox
    assert any("10일 모의 검증 자료" in item.value for item in at.info)
    tracking.assert_called_once()
    exits.assert_called_once()
    assert not reads


def test_enabled_requires_selection_and_reads_only_engine_summary(operational_route, monkeypatch):
    at, _, reads, _, _ = operational_route
    monkeypatch.setenv("PORTFOLIO_COHORTS_ENABLED", "true")
    at.run()
    assert not at.exception and not reads
    at.checkbox(key="portfolio_cohort_view").check().run()
    at.radio(key="portfolio_cohort_market").set_value("US").run()
    assert not at.exception
    assert at.radio(key="portfolio_cohort_horizon").value == 10
    assert reads and set(reads) == {SUMMARY_PATH}
    assert at.dataframe[0].value["전략별 완료"].tolist() == [1, 1]
    assert at.dataframe[0].value["공통 완료"].tolist() == [1, 1]
    assert any("실제 계좌의 체결" in caption.value for caption in at.caption)


@pytest.mark.parametrize("user", (ResearchUser(logged_in=False),
                                   ResearchUser(verified=False),
                                   ResearchUser("other@example.test")))
def test_selected_by_unauthorized_user_has_no_research_reads(operational_route, monkeypatch, user):
    at, _, reads, _, _ = operational_route
    monkeypatch.setenv("PORTFOLIO_COHORTS_ENABLED", "true")
    with patch.object(app.st, "user", user):
        at.run()
        at.checkbox(key="portfolio_cohort_view").check().run()
    assert not at.exception and not reads
    assert any("10일 모의 검증 자료" in item.value for item in at.info)
    assert any("허용된 계정" in message.value for message in at.info)


@pytest.mark.parametrize("problem", ("missing", "damaged", "invalid_pin", "wrong_pin", "version", "bad_rows", "overflow"))
def test_unavailable_summary_falls_back_to_existing_ui(operational_route, monkeypatch, problem):
    at, path, reads, exits, _ = operational_route
    monkeypatch.setenv("PORTFOLIO_COHORTS_ENABLED", "true")
    if problem == "missing":
        path.unlink()
    elif problem == "damaged":
        path.write_bytes(b"{bad summary")
    elif problem == "invalid_pin":
        monkeypatch.delenv("COHORT_RESEARCH_CONTRACT_SHA256")
    elif problem == "wrong_pin":
        monkeypatch.setenv("COHORT_RESEARCH_CONTRACT_SHA256", "b" * 64)
    else:
        envelope = json.loads(path.read_bytes())
        body = envelope["body"]
        if problem == "version":
            body["version"] = "v2"
        elif problem == "bad_rows":
            body["cohorts"]["US/2026-10-30"]["rows"][0]["filled"] = []
        else:
            body["cohorts"]["US/2026-10-30"]["rows"][0]["return_pct"] = 10**500
        canonical = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        envelope["sha256"] = hashlib.sha256(canonical).hexdigest()
        path.write_text(json.dumps(envelope), encoding="utf-8")
    reads.clear()
    at.run()
    at.checkbox(key="portfolio_cohort_view").check().run()
    assert not at.exception and not at.metric
    assert any("10일 모의 검증 자료" in item.value for item in at.info)
    assert exits.call_count == 2
    if problem == "missing":
        assert any("아직 조회할 코호트 연구 결과" in message.value for message in at.info)
    else:
        assert any("코호트 결과를 검증할 수 없어" in message.value for message in at.warning)
    assert set(reads) == (set() if problem in {"missing", "invalid_pin"} else {SUMMARY_PATH})


@pytest.mark.parametrize("problem", [
    "negative_positions", "fills_exceed_plan", "equal10_exceeds_ten",
    "nonfills_counted_twice", "gain_without_allocation",
])
def test_checksums_cannot_make_inconsistent_orders_valid(operational_route, monkeypatch, problem):
    at, _, reads, exits, _ = operational_route
    monkeypatch.setenv("PORTFOLIO_COHORTS_ENABLED", "true")
    monkeypatch.delenv("COHORT_RESEARCH_DIR")
    monkeypatch.setenv("COHORT_RESEARCH_REPO", PRIVATE["full_name"])
    monkeypatch.setenv("COHORT_RESEARCH_TOKEN", "phase1a-synthetic-token")
    envelope = json.loads(FIXTURE.read_bytes())
    body = envelope["body"]
    row = next(row for row in body["cohorts"]["US/2026-10-30"]["rows"]
               if row["horizon"] == 10 and row["strategy"] == "equal10")
    assert row["status"] == "complete"
    assert row["planned"]["positions"] == row["filled"]["positions"] == 2
    if problem == "negative_positions":
        row["filled"]["positions"] = -0.25
    elif problem == "fills_exceed_plan":
        row["filled"]["positions"] = 3
    elif problem == "equal10_exceeds_ten":
        row["planned"]["positions"] = row["filled"]["positions"] = 11
    elif problem == "nonfills_counted_twice":
        row["nonfills"] = 2
    else:
        for field in ("planned", "filled"):
            row[field].update(positions=0, exposure_pct=0, cash_pct=100, risk_pct=0, risk_use_pct=0,
                              top3_pct_invested=None, sector_max_pct=0, theme_max_pct=0)
        row.update(reasons=["NO_ALLOCATION"], costs_pct=0, return_pct=7)
    canonical = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    envelope["sha256"] = hashlib.sha256(canonical).hexdigest()
    raw = json.dumps(envelope).encode()
    asset = {**SUMMARY, "size": len(raw), "digest": "sha256:" + hashlib.sha256(raw).hexdigest()}
    # Repeated reads keep the reproduction valid if the faulty view renders and reruns on US selection.
    replies = [lambda: response(200, PRIVATE), lambda: release(asset), lambda: response(200, raw)]
    get = Mock(side_effect=lambda url, **kwargs: replies[[BASE, TAG, ASSET].index(url)]())
    monkeypatch.setattr(source.requests, "get", get)

    at.run()
    assert not get.called
    at.checkbox(key="portfolio_cohort_view").check().run()
    market = next((radio for radio in at.radio if radio.key == "portfolio_cohort_market"), None)
    if market is not None:
        market.set_value("US").run()
        displayed = at.dataframe[0].value
        assert not at.metric, displayed[["공통 완료", "모의 체결 편입 종목 수"]].to_dict("records")
    assert not at.exception and not reads and not at.metric
    assert [call.args[0] for call in get.call_args_list] == [BASE, TAG, ASSET]
    assert any("10일 모의 검증 자료" in item.value for item in at.info)
    assert any("코호트 결과를 검증할 수 없어" in message.value for message in at.warning)
    assert exits.call_count == 2
