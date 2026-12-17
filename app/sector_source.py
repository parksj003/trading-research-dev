"""Read-only source labels for a single current Watchlist candidate."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import gzip
import hashlib
import io
import json
from pathlib import Path
import re
from zoneinfo import ZoneInfo

import requests
import streamlit as st

from sector_review_view import aware

PACKED_LIMIT = 8_100_000
RAW_LIMIT = 8_000_000
WINDOW = timedelta(days=7)
TRACKS = {"KR": {"KOSPI", "KOSDAQ"}, "US": {"SP500", "NASDAQ100"}}
US_SOURCES = {
    "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies": "S&P 500 구성표 (Wikipedia)",
    "https://en.wikipedia.org/wiki/Nasdaq-100": "Nasdaq-100 구성표 (Wikipedia)",
    "https://api.nasdaq.com/api/quote/list-type/nasdaq100": "Nasdaq 공식 구성표",
}
UNAVAILABLE = "원천 근거 확인 불가 · 공식 분류만 표시합니다."
MISSING = "이번 게시본에서 이 종목의 원천 업종을 확인할 수 없습니다."


@dataclass(frozen=True)
class Labels:
    note: str
    sector: str = ""
    industry: str = ""


def _read(src, ref):
    rel = f"history/sector_review/objects/{ref}.json.gz"
    if src["mode"] == "local":
        with (Path(src["dir"]) / rel).open("rb") as stream:
            data = stream.read(PACKED_LIMIT + 1)
    elif src["mode"] == "github":
        url = f"https://api.github.com/repos/{src['repo']}/contents/{src['root']}/{rel}"
        headers = {"Authorization": f"Bearer {src['token']}",
                   "Accept": "application/vnd.github.raw+json", "Accept-Encoding": "identity"}
        with requests.get(url, params={"ref": src["branch"]}, headers=headers,
                          stream=True, timeout=(5, 25)) as response:
            response.raise_for_status()
            data = response.raw.read(PACKED_LIMIT + 1)
    else:
        raise ValueError("unsupported source")
    if len(data) > PACKED_LIMIT:
        raise ValueError("compressed object too large")
    return data


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate evidence key")
    return obj


def _decode(data, ref):
    with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
        raw = stream.read(RAW_LIMIT + 1)
    if len(raw) > RAW_LIMIT or hashlib.sha256(raw).hexdigest() != ref:
        raise ValueError("invalid evidence digest or size")
    state = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    if (not isinstance(state, dict) or state.get("schema") != "sector-review-state-1"
            or not isinstance(state.get("markets"), dict)
            or not isinstance(state.get("observations"), dict)):
        raise ValueError("invalid evidence schema")
    # Decision history is irrelevant to this view.
    for key, obs in state["observations"].items():
        if not isinstance(obs, dict) or obs.get("market") not in TRACKS:
            raise ValueError("invalid observation")
        market = obs["market"]
        if key != f"{market}:{_ticker(market, obs['ticker'])}":
            raise ValueError("ambiguous identity")
    return state["markets"], state["observations"]


def _provider(market, obs):
    urls = obs["source_urls"]
    if market == "KR":
        if obs["provider"] == "KRX" and urls == ["https://data.krx.co.kr/"]:
            return "KRX"
    elif (isinstance(urls, list) and urls and urls == sorted(set(urls))
          and all(url in US_SOURCES for url in urls) and obs["provider"] == "|".join(urls)):
        return US_SOURCES[urls[0]] if len(urls) == 1 else "복수 원천 · 분류 체계 미확인"
    raise ValueError("unverified source")


def _ticker(market, value):
    code = str(value).strip().upper()
    if market == "KR" and re.fullmatch("[0-9]{1,6}", code):
        return code.zfill(6)
    if market == "US" and re.fullmatch(r"[A-Z0-9^][A-Z0-9^._-]{0,19}", code):
        return code
    raise ValueError("invalid identity")


def _label(value):
    if not isinstance(value, str) or not value.isprintable() or len(value) > 200:
        raise ValueError("invalid label")
    if re.search(r"(?i)://|www\.|<[^>]*>|[a-f0-9]{64}", value):
        raise ValueError("unexpected content in source label")
    value = value.strip()
    return "" if value.casefold() in {"nan", "none", "unknown", "kospi", "kosdaq"} else value


def _lookup(bundle, row, src, cache, now):
    doc, status = bundle.sector_review, bundle.sector_review_source
    if status.get("status") == "absent":
        return Labels("이 게시본은 원천 자료를 제공하지 않습니다.")
    if (status.get("status") != "ready" or doc["status"] != "ready"
            or status["run_id"] != bundle.man["run_id"] or doc["run_id"] != status["run_id"]
            or doc["automatic_application"] is not False or doc.get("paused", False) is not False
            or not re.fullmatch("[a-f0-9]{64}", doc["state_ref"])):
        return Labels(UNAVAILABLE)
    market = row["market"]
    if row["sub_market"] not in TRACKS[market]:
        return Labels(MISSING)
    code = _ticker(market, row["ticker"])
    # Grid deduplication and tactical filters can hide another listing with this key.
    market_rows = bundle.cand[bundle.cand["market"] == market]
    codes = market_rows["ticker"].astype(str).str.strip().str.upper()
    if market == "KR":
        codes = codes.str.zfill(6)
    matches = market_rows[codes == code]
    if len(matches) != 1 or matches.iloc[0]["sub_market"] != row["sub_market"]:
        return Labels(MISSING)
    info = doc["markets"][market]
    if info["status"] not in {"CHECKED", "BASELINE_CREATED", "NOT_DUE"}:
        return Labels("원천 자료 재확인 대기")
    checked = aware(info["checked_at"])
    generated = aware(doc["generated_at"])
    if not checked <= generated == aware(bundle.man["generated_at"]) <= now:
        return Labels(UNAVAILABLE)
    if now - checked >= WINDOW:
        return Labels("정기 점검 후 7일 경과 · 원천 자료 재확인 대기")

    ref = doc["state_ref"]
    key = (tuple(sorted((k, v) for k, v in src.items() if k != "token")), ref)
    if cache.get("key") != key:
        cache.clear()
        markets, observations = _decode(_read(src, ref), ref)
        cache.update(key=key, markets=markets, observations=observations)
    saved = cache["markets"][market]
    if (saved["checked_at"] != info["checked_at"] or saved["policy_hash"] != info["policy_hash"]
            or not re.fullmatch("[a-f0-9]{64}", info["policy_hash"])):
        return Labels(UNAVAILABLE)
    obs = cache["observations"].get(f"{market}:{code}")
    if (not obs or obs["market"] != market or not isinstance(obs["ticker"], str)
            or _ticker(market, obs["ticker"]) != code
            or not str(row["name"]).strip() or obs["name"].strip() != str(row["name"]).strip()
            or obs["source_valid"] is not True or obs["policy_hash"] != info["policy_hash"]):
        return Labels(MISSING)
    if (obs["current_macro_theme"], obs["current_sector"]) != (row["macro_theme"], row["sector"]):
        return Labels("검토 당시와 공식 분류가 달라 원천 표시를 보류합니다.")
    retrieved = aware(obs["retrieved_at"])
    if retrieved > checked:
        return Labels(UNAVAILABLE)
    provider = _provider(market, obs)
    local = retrieved.astimezone(ZoneInfo("Asia/Seoul" if market == "KR" else "America/New_York"))
    if now - retrieved >= WINDOW:
        return Labels(f"마지막 수집일 {local.date()} · 7일 경과로 원천 자료 재확인 대기")
    as_of = date.fromisoformat(obs["source_as_of"]) if obs.get("source_as_of") else None
    if as_of and as_of > local.date():
        return Labels(UNAVAILABLE)
    when = f"자료 기준일 {as_of}" if market == "KR" and as_of else f"수집일 {local.date()}"
    sector, industry = _label(obs["raw_sector"]), _label(obs["raw_sub_industry"])
    if not (sector or industry):
        return Labels(MISSING)
    return Labels(f"{provider} · {when}", sector, industry)


def lookup(bundle, row, src, cache, now):
    # Only the optional source panel may fail. Never show exception details or old labels.
    try:
        return _lookup(bundle, row, src, cache, now)
    except Exception:
        cache.clear()
        return Labels(UNAVAILABLE)


def render(bundle, row, src):
    st.caption("공식 분류 · 집계 기준")
    st.text(f"대테마  {row.get('macro_theme', '–')}    /    섹터  {row.get('sector', '–')}")
    cache = st.session_state.setdefault("_sector_source_cache", {})
    labels = lookup(bundle, row, src, cache, datetime.now(timezone.utc))
    st.caption("원천 분류 · 참고용")
    if labels.sector or labels.industry:
        st.text(f"업종  {labels.sector or '미제공'}\n세부업종  {labels.industry or '미제공'}")
        st.caption(labels.note)
        st.caption("공식 섹터는 투자 테마와 검토 결과를 반영합니다. 원천 업종은 자료 제공처의 분류입니다.")
    else:
        st.info(labels.note)
