import json
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from watchlist import sp400_members as members
from watchlist import sp400_observation as observation
from watchlist import sp400_prices
from watchlist import trend_watchlist as core


def at(day):
    return datetime.fromisoformat(day + "T23:00:00+00:00")


def html(symbols, change="November 20, 2025"):
    return ("<table id=changes><tr><td>" + change + "</td></tr></table>"
            "<table id=constituents><tr><th>Symbol</th><th>Security</th><th>GICS Sector</th>"
            "<th>GICS Sub-Industry</th></tr>" + "".join(
                f"<tr><td>{s}</td><td>Example</td><td>Industrials</td><td>Machinery</td></tr>"
                for s in symbols) + "</table>")


@pytest.mark.parametrize("fault", ["partial", "duplicate", "future", "turnover", "invalid", "offline"])
def test_constituents_fail_closed_and_preserve_good_bytes(tmp_path, fault):
    symbols = ["ex.a", *[f"T{i}" for i in range(399)]]
    day = "2025-11-24"
    path = tmp_path / "members.json"
    good, _ = members.constituents(path, day, at(day), lambda: html(symbols))
    assert good["members"][0]["ticker"] == "EX-A"
    assert good["effective_date"] == "2025-11-20" and good["retrieved_at"] == at(day).isoformat()
    before = path.read_bytes()
    def broken():
        if fault == "offline":
            raise members.requests.Timeout()
        values = {"partial": symbols[:-1], "duplicate": ["EX-A", "ex.a", *symbols[2:]],
                  "turnover": [f"Q{i}" for i in range(400)], "invalid": ["../X", *symbols[1:]]}
        return html(values.get(fault, symbols), "December 1, 2025" if fault == "future" else "November 20, 2025")
    fallback, health = members.constituents(path, day, at(day), broken)
    assert health["stale"] and fallback == good and path.read_bytes() == before
    with pytest.raises((ValueError, members.requests.Timeout)):
        members.constituents(tmp_path / "new.json", day, at(day), broken if fault != "turnover" else lambda: html([]))


def bars(day, rate=.001, market="US", periods=320):
    cal = core.get_calendar(market)
    idx = cal.sessions[cal.sessions <= pd.Timestamp(day)][-periods:]
    close = 100 * np.exp(np.arange(len(idx)) * rate)
    return pd.DataFrame(dict(Open=close*.998, Close=close, High=close*1.006, Low=close*.994,
                             Volume=4e7, Turnover=1e12, _session_confirmed=True,
                             _base_price_basis="yfinance:auto_adjust=True"), index=idx)


class SyntheticPrices:
    def __init__(self):
        self.calls = []
        self.lag = set()

    def caps(self, tickers, health):
        return {t: 2e9 if t == "LOW" else 20e9 for t in tickers if t != "UNKNOWN"}

    def histories(self, tickers, target, metrics):
        self.calls.append(tuple(tickers))
        result = {}
        for t in tickers:
            h = bars(target, .0001 if t == "IJH" else .003 if t == "LOW" else .001)
            if t in self.lag:
                h = h.iloc[:-1]
            if t == "THIN":
                h["Volume"] = 2
            result[t] = h
        return result


def synthetic_members(path, target, now):
    return dict(source=members.SOURCE, source_type="secondary_index_constituents", effective_date=target,
                retrieved_at=now.isoformat(), members=[
                    dict(ticker=t, name=t, gics_sector="Industrials", industry="Machinery")
                    for t in ("LOW", "LARGE", "THIN", "UNKNOWN")]), {"stale": False}


def test_calendar_cadence_daily_refresh_reuse_staleness_and_failure(tmp_path):
    prices = SyntheticPrices()
    cfg = deepcopy(core.DEFAULT_CONFIG)
    def run(day, supplier=synthetic_members):
        return observation.observe(tmp_path, True, at(day), cfg, prices, supplier)
    full = run("2025-11-24")
    assert full["status"] == "ok", full
    assert full["scan"]["stages"] == dict(members=4, valid_cap=3, current_price=3, price_floor=3,
        history=3, liquidity=2, features=2, technical_pass=1, tracked=1)
    assert full["scan"]["with_sp500_floor"]["valid_cap"] == 2
    assert full["scan"]["with_sp500_floor"]["features"] == 1
    assert [r["ticker"] for r in full["candidates"]] == ["LOW"]
    assert len(prices.calls) == 1
    daily = run("2025-11-25")
    assert daily["mode"] == "tracked" and daily["scan"] == full["scan"]
    assert daily["price_as_of"] == "2025-11-25" and prices.calls[-1] == ("LOW",)
    assert run("2025-11-25") == daily and len(prices.calls) == 2
    again = run("2025-11-26")
    assert again["scan"]["full_scan_date"] == "2025-11-26"
    assert run("2025-11-27") == again and len(prices.calls) == 3  # Thanksgiving
    prices.lag.add("LOW")
    daily = run("2025-11-28")
    assert daily["status"] == "stale" and daily["price_as_of"] == "2025-11-26"
    assert observation.latest_session(pd.Timestamp("2025-11-28T18:04:59Z")) == "2025-11-26"
    assert observation.latest_session(pd.Timestamp("2025-11-28T18:05:00Z")) == "2025-11-28"
    def failed(*_):
        raise ValueError("invalid constituents")
    prices.lag.clear()
    failed_doc = run("2025-12-01", failed)
    assert failed_doc["status"] == "failed" and failed_doc["scan"] == again["scan"]
    assert failed_doc["price_as_of"] == "2025-12-01"
    off = observation.observe(tmp_path, False, at("2025-12-01"), cfg, None)
    assert off["status"] == "off" and "candidates" not in off


def test_readthrough_finality_misses_batch_and_retries(tmp_path, monkeypatch):
    import yfinance
    cfg = deepcopy(core.DEFAULT_CONFIG)
    state = tmp_path / "sp"
    data = tmp_path / "core"
    today = observation.latest_session(datetime.now(timezone.utc))
    h = bars(today, periods=550)
    path = data / "us_history_cache" / "TEST.pkl"
    path.parent.mkdir(parents=True)
    h.to_pickle(path)
    before = path.read_bytes()
    # Real adapter and retry_call, deterministic one failed batch then success.
    attempts = []
    def download(tickers, **kwargs):
        attempts.append(tickers)
        assert kwargs["auto_adjust"] and tickers == ["MISS"]
        if len(attempts) == 1:
            raise TimeoutError()
        return h
    monkeypatch.setattr(yfinance, "download", download)
    metrics = dict(price_targets=0, price_cache_hits=0, price_cache_misses=0,
                   download_batch_calls=0, download_batch_retries=0, price_missing_or_stale=0)
    p = sp400_prices.Prices(cfg, data, state)
    result = p.histories(["TEST", "TEST", "MISS"], today, metrics)
    assert set(result) == {"TEST", "MISS"} and metrics["price_targets"] == 2
    assert metrics["price_cache_hits"] == 1 and metrics["download_batch_retries"] == 1
    assert metrics["download_batch_calls"] == 2 and path.read_bytes() == before
    assert not (path.parent / "MISS.pkl").exists()
    p.histories(["MISS"], today, metrics)
    assert len(attempts) == 2
    h.loc[h.index[-1], "_session_confirmed"] = False
    h.to_pickle(path)
    assert sp400_prices.cached(path, today, h.index[0]).index[-1] == h.index[-2]


def test_core_results_and_official_publication_unchanged(tmp_path, monkeypatch):
    day = "2025-11-24"
    cfg = deepcopy(core.DEFAULT_CONFIG)
    cfg["runtime"]["request_pause_seconds"] = 0
    kr = pd.DataFrame([dict(ticker=f"{i:06d}", sub_market=track, name=f"K{i}", market_cap=2e12,
                            sector="S", macro_theme="M") for i, track in enumerate(["KOSPI","KOSDAQ"]*2, 1)])
    us = pd.DataFrame([dict(ticker=f"U{i}", name=f"U{i}", in_sp500=True, in_nasdaq100=i%2==0,
                            sector="S", macro_theme="M") for i in range(4)])
    def kr_bars(ticker, *a, is_index=False, **kw):
        h = bars(day, .0001 if is_index else .0005*int(ticker), "KR")
        h[["Open","High","Low","Close"]] *= 100
        return h
    monkeypatch.setattr(core, "get_kr_universe", lambda *_: kr)
    monkeypatch.setattr(core, "bulk_sync_kr_recent_ohlcv", lambda *_: {})
    monkeypatch.setattr(core, "prefetch_histories", lambda ts,*a,**kw: {t:kr_bars(t) for t in ts})
    monkeypatch.setattr(core, "fetch_kr_history", kr_bars)
    monkeypatch.setattr(core, "get_us_universe", lambda *_: us)
    monkeypatch.setattr(core, "get_us_market_caps", lambda *a,**kw: ({t:2e10 for t in us.ticker},{},{},{}))
    monkeypatch.setattr(core, "fetch_us_histories", lambda ts,*a,**kw: {
        t:bars(day, .0001 if t in ("SPY","QQQ") else .001*(1+int(t[1:]))) for t in ts})
    monkeypatch.setattr(core, "fetch_us_earnings_dates", lambda *_: {})
    for name in ("KR_HISTORY_CACHE_DIR", "US_HISTORY_CACHE_DIR", "REPORT_DIR"):
        monkeypatch.setattr(core, name, tmp_path / name)
    def official(folder):
        kr_res, kr_all, _, kr_reg, kr_meta = core.run_kr_tracks(cfg, {}, {}, evaluated_at=at(day))
        us_res, us_all, _, us_reg, us_meta = core.run_us_tracks(cfg, {}, {}, evaluated_at=at(day))
        tracks, regimes = kr_res | us_res, kr_reg | us_reg
        assert all(not frame.empty for frame in tracks.values())
        _, action, allocation = core.build_action_table(tracks, regimes, cfg)
        meta = {f"{m}_{k}": v for m, data in (("kr", kr_meta), ("us", us_meta)) for k,v in data.items()}
        out = core.publish_artifacts(day, tracks, kr_all | us_all, regimes, meta,
                                     pd.DataFrame(), pd.DataFrame(), cfg, base_dir=folder)
        assert out and not core.validate_published_dir(out)
        manifest = json.loads((out/"manifest.json").read_bytes())
        assert set(manifest["as_of"]) == set(tracks)
        assert not action.empty
        official_history = []
        for name in ("signals.csv", "signal_outcomes.csv", "sector_power.csv", "regime.csv"):
            frame = pd.read_csv(folder/"history"/name, dtype=str)
            assert not frame.empty
            # These timestamps/identifiers are assigned by each independent publication.
            official_history.append(frame.drop(columns=["generated_at","published_at","run_id","signal_run_id",
                "signal_published_at","signal_generated_at","workflow_run_id"], errors="ignore").to_csv(index=False))
        # Publisher timestamp/run_id are intentionally fresh per run.
        return ([frame.to_csv(index=False) for frame in [*tracks.values(), *kr_all.values(), *us_all.values(),
                 kr_meta["sub_df"], us_meta["sub_df"], kr_meta["macro_df"], us_meta["macro_df"], action]],
                core._json_safe(regimes), core._json_safe(allocation), official_history,
                [(out/name).read_bytes() for name in ("watchlist.csv","candidates.csv","sectors.csv")])
    baseline = tmp_path/"off"
    observation.observe(baseline/"sp400-observation", False, at(day), cfg, None)
    expected = official(baseline)
    for enabled_state in ("on","failed"):
        root = tmp_path/enabled_state
        def fail(*a):
            raise TimeoutError()
        doc = observation.observe(root/"sp400-observation", True, at(day), cfg, SyntheticPrices(),
                                  synthetic_members if enabled_state == "on" else fail)
        assert doc["status"] == ("ok" if enabled_state == "on" else "failed")
        assert official(root) == expected
        signals = root/"history"/"signals.csv"
        assert not signals.exists() or "LOW" not in set(pd.read_csv(signals).ticker)


def test_bounded_replacement_and_independent_percentiles():
    cfg = deepcopy(core.DEFAULT_CONFIG)
    day = "2025-11-24"
    members = [dict(ticker=f"T{i}", name="Example", gics_sector="Industrials", industry="Machinery")
               for i in range(80)]
    caps = {m["ticker"]: 5e9 for m in members}
    histories = {m["ticker"]: bars(day,.0005+i*.00004) for i,m in enumerate(members)}
    histories["IJH"] = bars(day,.0001)
    scan, rows = observation.scan(cfg, members, histories, caps, day, at(day))
    assert scan["stages"]["technical_pass"] > 20 and len(rows) == 20
    assert scan["with_sp500_floor"]["technical_pass"] == 0
    assert [r["ticker"] for r in rows] == [f"T{i}" for i in range(79,59,-1)]
    assert all(set(r) == {"ticker","name","sector","rs_score","last_close","as_of"} for r in rows)
    # Removal from constituents excludes a previous leader at the next full scan.
    _, next_rows = observation.scan(cfg, members[:-1], histories, {k:v for k,v in caps.items() if k!="T79"}, day, at(day))
    assert next_rows[0]["ticker"] == "T78" and "T79" not in {r["ticker"] for r in next_rows}


def test_workflow_dependency_and_write_scope():
    root = Path(__file__).resolve().parents[1]
    workflows = root / ".github" / "workflows"
    if not workflows.exists():
        workflows = root / "tests" / "fixtures" / "workflows"
    core_workflow = (workflows / "watchlist.yml").read_text()
    worker = (workflows / "sp400_observation.yml").read_text()
    assert "sp400" not in core_workflow.lower()
    assert "workflow_run:" in worker and "workflows: [watchlist]" in worker and "workflow_dispatch:" not in worker
    assert "vars.SP400_OBSERVATION_ENABLED" in worker and "head_repository.full_name == github.repository" in worker
    assert "git add -- watchlist/published/sp400-observation" in worker
    assert "path: watchlist/sp400-cache" in worker and "actions/cache/restore@" in worker



@pytest.mark.parametrize("missing", ["LOW", "LARGE"])
def test_partial_full_scan_keeps_ranks_and_individual_price_dates(tmp_path, missing):
    prices = SyntheticPrices()
    cfg = deepcopy(core.DEFAULT_CONFIG)
    def run(day):
        return observation.observe(tmp_path, True, at(day), cfg, prices, synthetic_members)
    previous = run("2025-11-24")
    daily = run("2025-11-25")
    prices.lag.add(missing)
    report = run("2025-11-26")
    assert report["status"] == "failed" and report["scan"] == previous["scan"]
    assert report["metrics"]["full_scan_missing_prices"] == 1
    assert report["metrics"]["full_scan_price_gaps"] == {
        missing: {"reason": "session_mismatch", "last_bar": "2025-11-25"}
    }
    assert report["metrics"]["http_requests"] is None
    row = report["candidates"][0]
    assert row["ticker"] == "LOW" and row["rs_score"] == previous["candidates"][0]["rs_score"]
    assert row["as_of"] == (daily["price_as_of"] if missing == "LOW" else report["session"])
    assert row["stale"] == (missing == "LOW")
    assert run("2025-11-26") == report and len(prices.calls) == 3


def test_chart_history_uses_only_confirmed_bars_and_matches_price():
    day = "2025-11-24"
    history = bars(day)
    history["_raw_ohlc_valid"] = True
    row = dict(ticker="SYN", as_of=day, last_close=history.Close.iloc[-1])
    charts = observation.candidate_charts([row], {"SYN": history}, {})
    chart = charts["SYN"]
    assert len(chart["d"]) == 130 and chart["d"][-1] == day
    assert chart["s200"][-1] == pytest.approx(history.Close.tail(200).mean())
    assert chart["v"][-1] == history.Volume.iloc[-1]
    previous = core._json_safe(charts)
    assert observation.candidate_charts([row], {}, previous) == previous
    assert not observation.candidate_charts([dict(row, as_of="2025-11-25")], {}, previous)
    history.iloc[-4, history.columns.get_loc("_raw_ohlc_valid")] = False
    assert len(observation.candidate_charts([row], {"SYN": history}, {})["SYN"]["d"]) == 3
    history.iloc[-1, history.columns.get_loc("_session_confirmed")] = False
    assert not observation.candidate_charts([row], {"SYN": history}, {})


def test_full_scan_price_gaps_and_recovery(tmp_path, monkeypatch):
    prices = SyntheticPrices()
    original = prices.histories

    def incomplete(tickers, target, metrics):
        frames = original(tickers, target, metrics)
        del frames["LOW"]
        frames["LARGE"].iloc[-1, frames["LARGE"].columns.get_loc("Close")] = np.nan
        return frames

    def run(day):
        return observation.observe(tmp_path, True, at(day), deepcopy(core.DEFAULT_CONFIG),
                                   prices, synthetic_members)

    monkeypatch.setattr(prices, "histories", incomplete)
    failed = run("2025-11-24")
    assert failed["status"] == "failed"
    assert failed["metrics"]["full_scan_price_gaps"] == {
        "LOW": {"reason": "no_history", "last_bar": None},
        "LARGE": {"reason": "invalid_close", "last_bar": "2025-11-24"},
    }
    assert run("2025-11-24") == failed and len(prices.calls) == 1
    monkeypatch.setattr(prices, "histories", original)
    recovered = run("2025-11-25")
    assert recovered["status"] == "ok"
    assert recovered["metrics"]["full_scan_price_gaps"] == {}
    assert recovered["scan"]["full_scan_date"] == "2025-11-25"


def test_recover_confirmed_boundary_without_second_download(tmp_path, monkeypatch):
    import yfinance
    day = observation.latest_session(datetime.now(timezone.utc))
    full = core.tag_raw_price_quality(bars(day, periods=270))
    old = full.iloc[:-10].copy()
    data = tmp_path / "core"
    state = tmp_path / "observer"
    path = state / "us_history_cache" / "TEST.pkl"
    path.parent.mkdir(parents=True)
    old.to_pickle(path)
    before = path.read_bytes()
    raw = full.drop(old.index[-1])[["Open", "High", "Low", "Close", "Volume"]]
    batch = pd.concat({"TEST": raw, "OTHER": raw}, axis=1)
    calls = []
    def download(tickers, **kwargs):
        calls.append(tickers)
        return batch
    monkeypatch.setattr(yfinance, "download", download)
    metrics = dict(price_targets=0, price_cache_hits=0, price_cache_misses=0,
                   download_batch_calls=0, download_batch_retries=0, price_missing_or_stale=0)
    adapter = sp400_prices.Prices(deepcopy(core.DEFAULT_CONFIG), data, state)
    frames = adapter.histories(["TEST", "OTHER"], day, metrics)
    assert metrics["boundary_recovery"] == {"TEST": "retained_confirmed_boundary"}
    assert frames["TEST"].index.equals(full.index)
    assert frames["TEST"].Close.equals(full.Close)
    assert metrics["price_missing_or_stale"] == 0
    assert path.read_bytes() == before and not data.exists()
    assert calls == [["OTHER", "TEST"]]


@pytest.mark.parametrize("fault", ["adjustment", "gap", "invalid", "unconfirmed", "basis",
                                   "present", "lag", "duplicate", "zero_volume", "identity", "split"])
def test_boundary_must_fail_closed(fault):
    day = "2025-11-26"
    full = core.tag_raw_price_quality(bars(day))
    saved = full.iloc[:-10].copy()
    fresh = full.drop(saved.index[-1])
    if fault == "adjustment":
        fresh.loc[saved.index[-2], "Open"] *= 1.004
    elif fault == "gap":
        fresh = fresh.drop(fresh.index[-2])
    elif fault == "invalid":
        fresh.loc[fresh.index[-1], "Low"] = 1e9
    elif fault == "unconfirmed":
        saved.loc[saved.index[-1], "_session_confirmed"] = False
    elif fault == "basis":
        saved.loc[saved.index[-1], "_base_price_basis"] = "unknown"
    elif fault == "present":
        fresh = full
    elif fault == "lag":
        fresh = fresh.iloc[:-1]
    elif fault == "duplicate":
        fresh = pd.concat([fresh, fresh.tail(1)])
    elif fault == "zero_volume":
        fresh.loc[fresh.index[-1], "Volume"] = 0
    elif fault == "split":
        fresh.loc[fresh.index[-2], "Stock Splits"] = 2
    elif fault == "identity":
        fresh = pd.concat({"OTHER": fresh}, axis=1)
    with pytest.raises((KeyError, ValueError)):
        sp400_prices._recover_boundary(saved, fresh, "TEST", day)
