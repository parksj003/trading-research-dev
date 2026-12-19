import copy
import pandas as pd
import pytest
from watchlist import blue_dot as b
from watchlist import trend_watchlist as w

CAL = w.get_calendar("US")
DATES = CAL.sessions_in_range("2025-01-02", "2026-06-30")
DAY = str(DATES[251].date())


def prices():
    return pd.DataFrame(dict(Open=100., Close=101., High=105., Low=97., Volume=1000.,
                             _session_confirmed=True, _raw_open_valid=True, _raw_ohlc_valid=True,
                             IsHalt=False, **{"Stock Splits": 0.}), index=DATES)


def test_observation_requires_exact_benchmark_and_calendar():
    h = prices().iloc[:252]
    feat = dict(rs_blue_dot=True, volume_observed=True, as_of=DAY)
    assert b.grade(h, h, feat, CAL) == "dot"
    assert b.grade(h, h.drop(h.index[100]), feat, CAL) == "unknown"
    assert b.grade(h, h.iloc[:-1], feat, CAL) == "late"
    assert b.grade(h.iloc[-179:], h, feat, CAL) == "unknown"
    assert b.grade(h, h, dict(feat, rs_blue_dot=False), CAL) == "off"
    assert b.grade(h, h, dict(feat, volume_observed=False), CAL) == "unknown"


def test_lifecycle_revision_gap_and_conversion():
    state = {}
    def run(i, status, passed=False):
        data = {"X": dict(status=status, name="Example", reason="" if passed else "RS", close=101.)}
        official = {"X": (True, False)} if passed else {}
        day = str(DATES[251+i].date())
        return b.advance(state, day, data, official, CAL, day+"T22:00:00Z", lambda _: prices())
    assert run(0,"dot")[0]["state"] == "new"
    assert run(1,"unknown")[0]["state"] == "unknown"
    assert run(2,"dot")[0]["state"] == "continued"
    assert run(2,"off")[0]["state"] == "ended"
    assert run(2,"dot",True)[0]["state"] == "continued"
    previous = copy.deepcopy(state)
    run(2,"dot",True)
    assert state == previous
    with pytest.raises(ValueError):
        run(1,"dot")
    assert state == previous
    for i in range(3, 6):
        run(i,"off",True)
    signal = state["signals"][0]
    assert signal["lead"] is None and signal["gap_at"] == 1
    assert signal["results"]["5"]["return"] == 1
    assert signal["results"]["5"]["mae"] == -3 and signal["results"]["5"]["mfe"] == 5
    assert "10" not in signal["results"]


def test_incomplete_or_revised_price_path():
    h = prices()
    path = h.iloc[251:257]
    assert b.metrics(path, 101., CAL, 5)["return"] == 1
    assert b.metrics(path, 100., CAL, 5) is None
    assert b.metrics(path.drop(path.index[3]), 101., CAL, 5) is None
    assert b.metrics(path.assign(IsHalt=True), 101., CAL, 5) is None


def test_real_publication_isolation_and_recovery(tmp_path, monkeypatch):
    import gzip
    import json
    from test_base_count_publish import install_engine_fixture, engine_inputs, cached

    cfg, _, _ = install_engine_fixture(tmp_path, monkeypatch)
    cfg.pop("base_count")
    date, tracks, regimes = engine_inputs(cached())
    for track in b.TRACKS:
        regimes.setdefault(track, dict(regimes["SP500"]))
    scans = {t: {} for t in b.TRACKS}
    scans["SP500"]["SYNTH"] = dict(name="Synthetic", status="dot", reason="", close=101.)
    scans["NASDAQ100"]["SYNTH"] = dict(name="Synthetic", status="dot", reason="RS", close=101.)

    def publish(folder):
        return w.publish_artifacts(date, tracks, tracks, regimes, {"blue_dot": scans},
                                   pd.DataFrame(), pd.DataFrame(), cfg, base_dir=tmp_path/folder)

    monkeypatch.delenv("BLUE_DOT_OBSERVE", raising=False)
    assert w._blue_scan("US") is None
    old = publish("off")
    assert old and not (old.parent/"blue_dot").exists()
    monkeypatch.setenv("BLUE_DOT_OBSERVE", "true")
    current = publish("on")
    assert current
    for p in old.iterdir():
        assert p.read_bytes() == (current/p.name).read_bytes(), p.name
    for name in ["signals.csv", "signal_outcomes.csv", "candidates_daily.csv", "regime.csv"]:
        assert (old.parent/"history"/name).read_bytes() == (current.parent/"history"/name).read_bytes()
    pointer = current.parent/"blue_dot/latest.json.gz"
    result = json.loads(gzip.decompress(pointer.read_bytes()))["body"]["tracks"]
    assert result["SP500"]["rows"][0]["selected"]
    assert not result["NASDAQ100"]["rows"][0]["passed"]
    pointer.write_bytes(b"bad")
    assert publish("on") and pointer.read_bytes() == b"bad"


def test_stale_universe_and_duplicate():
    scan = b.Scan("US", CAL)
    h = prices().iloc[:252]
    feat = dict(as_of=DAY, last_close=101, volume_observed=True, rs_blue_dot=True)
    scan.add("SP500", "X", "name", h, h, feat)
    regimes = {t: dict(regime_quality="ok") for t in scan.data}
    failures = {"SP500": {"X": {"drop_reason": "RS"}}, "NASDAQ100": {}}
    assert scan.finish(failures, regimes, True)["SP500"]["X"]["status"] == "late"
    scan.add("SP500", "X", "name", h, h, feat)
    assert scan.finish(failures, regimes, False) == {}


@pytest.mark.parametrize("track", list(b.TRACKS))
def test_tracks_pre_filter_do_not_change_official_selection(monkeypatch, tmp_path, track):
    from test_breadth_alignment import bars

    market = b.TRACKS[track]
    kr = market == "KR"
    tickers = [f"{i:06d}" if kr else f"SYN{i}" for i in range(5)]
    universe = pd.DataFrame([dict(ticker=t, name=t, sub_market=track, market_cap=2e12, universe_as_of="20261104",
                                  sector="S", macro_theme="T", in_nasdaq100=track=="NASDAQ100",
                                  in_sp500=track=="SP500") for t in tickers])
    h = bars("2026-11-04")
    h["_session_finality_version"] = w._SESSION_FINALITY_VERSION
    h.index = w.get_calendar(market).sessions_in_range("2025-01-01", "2026-11-04")[-len(h):]
    bench = h.copy()
    bench.iloc[-12:, bench.columns.get_loc("Close")] *= .90
    weak = h.copy()
    weak.iloc[-12:, weak.columns.get_loc("Close")] *= .96
    histories = {t: weak if i == 0 else h for i, t in enumerate(tickers)}
    if kr:
        monkeypatch.setattr(w, "get_kr_universe", lambda *a: universe.copy())
        monkeypatch.setattr(w, "bulk_sync_kr_recent_ohlcv", lambda *a: {})
        monkeypatch.setattr(w, "prefetch_histories", lambda *a, **kw: histories.copy())
        monkeypatch.setattr(w, "fetch_kr_history", lambda *a, **kw: bench)
        monkeypatch.setattr(w, "KR_HISTORY_CACHE_DIR", tmp_path)
    else:
        monkeypatch.setattr(w, "get_us_universe", lambda *a: universe.copy())
        monkeypatch.setattr(w, "get_us_market_caps", lambda *a, **kw: ({t:2e12 for t in tickers},{},{},{}))
        monkeypatch.setattr(w, "fetch_us_histories", lambda *a, **kw: dict(histories, SPY=bench, QQQ=bench))
        monkeypatch.setattr(w, "fetch_us_earnings_dates", lambda *a: {})
    run = w.run_kr_tracks if kr else w.run_us_tracks
    monkeypatch.delenv("BLUE_DOT_OBSERVE", raising=False)
    old = run(copy.deepcopy(w.DEFAULT_CONFIG), {}, {})
    monkeypatch.setenv("BLUE_DOT_OBSERVE", "true")
    new = run(copy.deepcopy(w.DEFAULT_CONFIG), {}, {})
    for index in (0, 1):
        pd.testing.assert_frame_equal(old[index][track], new[index][track])
    assert "blue_dot" not in old[4]
    record = new[4]["blue_dot"][track][tickers[0]]
    assert record["status"] == "dot" and "RS" in record["reason"]

    def broken(*args):
        raise RuntimeError("observer failed")

    monkeypatch.setattr(b.Scan, "add", broken)
    failed = run(copy.deepcopy(w.DEFAULT_CONFIG), {}, {})
    for index in (0, 1):
        pd.testing.assert_frame_equal(old[index][track], failed[index][track])
    assert failed[4]["health"] == old[4]["health"]
    assert not failed[4].get("blue_dot")


def test_observation_window_and_gap_do_not_rewrite_earlier_results():
    state = {}
    history = prices()
    for age in range(21):
        day = str(DATES[251 + age].date())
        data = {"X": dict(name="Synthetic", close=101., reason="", status="dot" if not age else "off")}
        b.advance(state, day, data, {"X":(False,False)} if age == 6 else {}, CAL,
                  day+"T23:00:00Z", lambda _:history)
        if age == 5:
            assert state["signals"][0]["lead"] is None
    signal = state["signals"][0]
    assert signal["lead"] == 6 and signal["converted"] == str(DATES[257].date())
    assert set(signal["results"]) == {"5", "10", "20"}
    assert all(result["return"] == 1 for result in signal["results"].values())


def test_later_revision_blocks_longer_path_and_preserves_five_days():
    state = {}
    history = prices()
    for age in range(11):
        day = str(DATES[251 + age].date())
        if age == 6:
            history.at[DATES[253], "Close"] = 101.01
        row = dict(status="dot", name="Synthetic", close=101., reason="RS")
        b.advance(state, day, {"X":row}, {}, CAL, day+"T23:00:00Z", lambda _:history)
    results = state["signals"][0]["results"]
    assert results["5"]["return"] == 1
    assert results["10"] is None


@pytest.mark.parametrize("as_of,status", [("20261104","dot"), ("20261103","late"),
                                          ("20261105","late"), ("-","unknown")])
def test_kr_universe_match_required_even_with_fresh_cache(as_of, status):
    scan = b.Scan("KR", w.get_calendar("KR"))
    scan.data["KOSPI"]["000001"] = dict(status="dot")
    regimes = {t: dict(regime_quality="ok", as_of="2026-11-04") for t in scan.data}
    output = w._finish_blue(scan, {t:{} for t in scan.data}, regimes,
                            dict(stale_cache=False, kr_universe_as_of=as_of))
    assert output["KOSPI"]["000001"]["status"] == status


def test_confirmed_candidate_conversion_does_not_require_a_second_dot():
    state = {}
    row = dict(name="test", reason="RS", close=101., status="dot")
    b.advance(state, DAY, {"X":row}, {}, CAL, DAY+"T23:00Z", None)
    next_day = str(DATES[252].date())
    rows = b.advance(state, next_day, {"X":dict(row,status="unknown")},
                     {"X":(False, False)}, CAL, next_day+"T23:00Z", None)
    assert rows[0]["passed"] and state["signals"][0]["lead"] == 1
    assert state["signals"][0]["gap_at"] is None


def test_retraction_is_auditable_and_screen_changes_do_not_merge(tmp_path):
    import gzip
    import json
    date = "2026-11-04"
    core = dict(as_of=dict.fromkeys(b.TRACKS, date), generated_at=date+"T23:00Z",
                config_hash="same-core-key")
    (tmp_path/"latest").mkdir()
    cfg = copy.deepcopy(w.DEFAULT_CONFIG)
    scans = {t:{} for t in b.TRACKS}
    scans["SP500"]["S"] = dict(status="dot", name="test", close=101., reason="RS")
    path = tmp_path/"blue_dot/latest.json.gz"

    def run():
        (tmp_path/"latest/manifest.json").write_text(json.dumps(core))
        b.publish(tmp_path, core, scans, pd.DataFrame(), None, w.get_calendar, cfg=cfg)
        return json.loads(gzip.decompress(path.read_bytes()))["body"]["tracks"]["SP500"]

    first = run()
    core["generated_at"] = date+"T23:02Z"
    scans["SP500"]["S"]["status"] = "off"
    next_version = run()
    assert not next_version["signals"] and not next_version["rows"]
    assert next_version["editions"][0]["revised_rows"] == first["rows"]
    assert next_version["editions"][0]["revised_signals"] == first["signals"]
    raw = path.read_bytes()
    assert run() == next_version
    cfg["screen"]["min_rs_score"] += 1
    with pytest.raises(ValueError, match="rules changed"):
        run()
    assert path.read_bytes() == raw


def test_confirmed_liquidity_exclusion_is_not_a_missing_observation():
    h = prices().iloc[:252]
    scan = b.Scan("US", CAL)
    scan.add("SP500", "X", "test", h, h, None, "거래대금 미달")
    scan.add("SP500", "Y", "test", h.iloc[:-1], h, None, "거래대금 미달")
    assert scan.data["SP500"]["X"]["status"] == "off"
    assert scan.data["SP500"]["Y"]["status"] == "late"
