"""US provider adapter used only in the observation worker process."""
from contextlib import contextmanager
from pathlib import Path
import pickle
import shutil

import pandas as pd
from . import trend_watchlist as core


@contextmanager
def measured_downloads(metrics):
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
        return original(attempt, *args, **kwargs)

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
                with measured_downloads(metrics):
                    results = core.fetch_us_histories(missing, years, cfg)
                for ticker, frame in results.items():
                    out[ticker] = core.trim_incomplete_bar(frame, "US", True).loc[start:target]
            finally:
                core.US_HISTORY_CACHE_DIR = original
        metrics["price_missing_or_stale"] += sum(
            t not in out or out[t].empty or out[t].index[-1] != pd.Timestamp(target) for t in symbols)
        return out
