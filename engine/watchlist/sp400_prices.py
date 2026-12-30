"""US provider adapter used only in the observation worker process."""
from contextlib import contextmanager
from pathlib import Path
import pickle
import shutil

import numpy as np
import pandas as pd
from . import trend_watchlist as core


@contextmanager
def measured_downloads(metrics, responses):
    # fetch_us_histories delegates each download batch (including seam repairs)
    # and its retries to retry_call. Count provider calls, never infer HTTP traffic.
    original = core.retry_call

    def measured(func, *args, **kwargs):
        attempts = 0

        def attempt(*args, **kwargs):
            nonlocal attempts
            metrics["download_batch_calls"] += 1
            metrics["download_batch_retries"] += int(attempts > 0)
            attempts += 1
            try:
                return func(*args, **kwargs)
            except Exception:
                metrics["download_batch_exceptions"] = metrics.get("download_batch_exceptions", 0) + 1
                raise
        frame = original(attempt, *args, **kwargs)
        # Only retain references to existing adjusted batches for this call.
        if kwargs.get("auto_adjust") is True and isinstance(frame, pd.DataFrame):
            batch = kwargs["tickers"]
            if len(batch) == 1 or isinstance(frame.columns, pd.MultiIndex):
                for ticker in batch:
                    responses[ticker] = frame
        return frame

    core.retry_call = measured
    try:
        yield
    finally:
        core.retry_call = original


def cached(path, target, start):
    if path.exists():
        try:
            frame = core.us_completed_cached_bars(path, core.normalize_index(pd.read_pickle(path)))
            if {"Open", "High", "Low", "Close", "Volume"}.issubset(frame.columns):
                return frame.loc[start:target]
        except (OSError, ValueError, EOFError, KeyError, TypeError, AttributeError, pickle.UnpicklingError):
            pass
    return pd.DataFrame()


def _recover_boundary(old, raw, ticker, target):
    """Keep one attested cached boundary bar only on a matching adjusted basis."""
    if isinstance(raw.columns, pd.MultiIndex):
        raw = raw.xs(ticker, axis=1, level=0)
    if not isinstance(raw.index, pd.DatetimeIndex) or raw.columns.has_duplicates:
        raise ValueError("ambiguous_history")
    if raw.index.has_duplicates or not raw.index.is_monotonic_increasing:
        raise ValueError("ambiguous_dates")
    if raw.index.tz is not None:
        raw = raw.tz_localize(None)
    anchor = old.index[-1]
    end = pd.Timestamp(target)
    if anchor >= end or raw.empty or raw.index[-1] < end:
        raise ValueError("provider_lag")
    if anchor in raw.index and raw.loc[anchor, ["Open", "High", "Low", "Close"]].notna().any():
        raise ValueError("boundary_present")
    calendar = core.get_calendar("US")
    begin = calendar.session_offset(anchor, -5)
    expected = calendar.sessions_in_range(begin, end)
    prior = expected[:6]
    if not prior.isin(old.index).all():
        raise ValueError("cache_gap")
    saved = old.loc[prior]
    if not (saved["_base_price_basis"].eq("yfinance:auto_adjust=True").fillna(False).all()
            and saved[["_session_confirmed", "_raw_ohlc_valid"]].eq(True).fillna(False).all().all()):
        raise ValueError("cache_provenance")
    window = raw.loc[begin:end]
    if "Stock Splits" in window and window["Stock Splits"].fillna(0).ne(0).any():
        raise ValueError("split_in_window")
    window = window.dropna(subset=["Close"])
    if not window.index.equals(expected.delete(5)):
        raise ValueError("additional_gap")
    fresh = core.tag_completed_sessions(core.tag_raw_price_quality(window), "US")
    if not (fresh["_session_confirmed"].all() and fresh["_raw_ohlc_valid"].all()):
        raise ValueError("unconfirmed_or_invalid")
    fields = ["Open", "High", "Low", "Close", "Volume"]
    for part in (saved, fresh):
        values = part[fields].to_numpy(dtype=float)
        if not np.isfinite(values).all() or (values <= 0).any():
            raise ValueError("invalid_price_or_volume")
    prices = fields[:4]
    # Match the core seam tolerance on every OHLC value, not just closes.
    if not np.allclose(saved.iloc[:5][prices].to_numpy(dtype=float),
                       fresh.iloc[:5][prices].to_numpy(dtype=float), rtol=0.002, atol=0):
        raise ValueError("adjustment_mismatch")
    extension = core.normalize_index(fresh.loc[fresh.index > anchor])
    extension["_base_price_basis"] = "yfinance:auto_adjust=True"
    return pd.concat([old, extension])


class Prices:
    def __init__(self, cfg, core_data: Path, state: Path):
        self.cfg = cfg
        self.core_data = core_data
        self.state = state

    def caps(self, symbols, health):
        # Own writable cache. Seed with newer confirmed core entries without
        # letting SP400 fundamental requests change tomorrow's official inputs.
        name = "us_caps_sectors_v15.pkl"
        dest = self.state / "universe_cache"
        dest.mkdir(parents=True, exist_ok=True)
        shared = self.core_data / "universe_cache" / name
        if shared.exists():
            existing = pd.read_pickle(dest / name) if (dest / name).exists() else {}
            for ticker, row in pd.read_pickle(shared).items():
                if ticker in symbols and row.get("ts", 0) > existing.get(ticker, {}).get("ts", 0):
                    existing[ticker] = row
            pd.to_pickle(existing, dest / name)
        original = core.UNIVERSE_CACHE_DIR
        core.UNIVERSE_CACHE_DIR = dest
        try:
            caps, *_ = core.get_us_market_caps(sorted(symbols), 0, self.cfg["runtime"]["request_pause_seconds"],
                                                cfg=self.cfg, health=health)
            return caps
        finally:
            core.UNIVERSE_CACHE_DIR = original

    def histories(self, tickers, target, metrics):
        symbols = sorted(set(tickers))
        dest = self.state / "us_history_cache"
        dest.mkdir(parents=True, exist_ok=True)
        years = self.cfg["market"]["history_years"]
        start = pd.Timestamp(target) - pd.Timedelta(days=365 * years + 30)
        out, missing = {}, []
        for t in symbols:
            name = t + ".pkl"
            own_path = dest / name
            shared_path = self.core_data / "us_history_cache" / name
            own = cached(own_path, target, start)
            shared = cached(shared_path, target, start)
            frame = own
            if not shared.empty and (own.empty or (shared.index[-1], len(shared)) >= (own.index[-1], len(own))):
                frame = shared
            covers = not frame.empty and frame.index[0] <= start + pd.Timedelta(days=15)
            if covers and frame.index[-1] == pd.Timestamp(target):
                out[t] = frame
            else:
                if frame is shared and not shared.empty:
                    shutil.copy2(shared_path, own_path)
                missing.append(t)
        metrics["price_targets"] += len(symbols)
        metrics["price_cache_hits"] += len(out)
        metrics["price_cache_misses"] += len(missing)
        if missing:
            original = core.US_HISTORY_CACHE_DIR
            core.US_HISTORY_CACHE_DIR = dest
            try:
                cfg = {**self.cfg, "runtime": {**self.cfg["runtime"], "refresh_cache": False,
                                                "history_cache_ttl_hours": 0}}
                responses = {}
                with measured_downloads(metrics, responses):
                    results = core.fetch_us_histories(missing, years, cfg)
                for ticker, frame in results.items():
                    out[ticker] = core.trim_incomplete_bar(frame, "US", True).loc[start:target]
                    old = out[ticker]
                    if (old.empty or old.index[-1] >= pd.Timestamp(target)
                            or ticker not in responses):
                        continue
                    evidence = metrics.setdefault("boundary_recovery", {})
                    try:
                        recovered = _recover_boundary(old, responses[ticker], ticker, target)
                    except (ValueError, KeyError, TypeError, IndexError) as exc:
                        reason = str(exc) if type(exc) is ValueError else ""
                        evidence[ticker] = reason if reason.isidentifier() else "invalid_input"
                        continue
                    # Read-only recovery for this independent scan; neither cache is replaced.
                    out[ticker] = recovered
                    evidence[ticker] = "retained_confirmed_boundary"
            finally:
                core.US_HISTORY_CACHE_DIR = original
        metrics["price_missing_or_stale"] += sum(
            t not in out or out[t].empty or out[t].index[-1] != pd.Timestamp(target) for t in symbols)
        return out
