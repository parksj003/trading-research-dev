"""Dated, validated S&P 400 constituent snapshots (secondary source)."""
import json
import re
from datetime import date, datetime
from pathlib import Path

import requests
from bs4 import BeautifulSoup
from .sp400_status import atomic_json

SOURCE = "https://en.wikipedia.org/wiki/List_of_S%26P_400_companies"
SYMBOL = re.compile(r"[A-Z][A-Z0-9]{0,5}(?:-[A-Z0-9]{1,2})?")




def validate(snapshot, target, previous=None):
    members = snapshot["members"]
    symbols = [r["ticker"] for r in members]
    # Reject incomplete responses, including a single missing constituent.
    if len(symbols) != 400 or len(set(symbols)) != 400:
        raise ValueError("constituent_count_or_duplicate")
    if not all(SYMBOL.fullmatch(r["ticker"]) and r["name"] and r["gics_sector"] for r in members):
        raise ValueError("invalid_constituent")
    effective = date.fromisoformat(snapshot["effective_date"])
    if effective > date.fromisoformat(target):
        raise ValueError("future_membership")
    if previous:
        if snapshot["effective_date"] < previous["effective_date"]:
            raise ValueError("membership_date_regressed")
        if len(set(symbols) - {r["ticker"] for r in previous["members"]}) > 20:
            raise ValueError("unexpected_constituent_turnover")


def parse(html, now):
    page = BeautifulSoup(html, "html.parser")
    table = page.select_one("table#constituents")
    changes = page.select_one("table#changes tr td")
    if table is None or changes is None:
        raise ValueError("missing_constituent_or_changes_table")
    # The source dates the most recent index change; page retrieval is a separate clock.
    effective = datetime.strptime(changes.get_text(strip=True), "%B %d, %Y").date()
    rows = table.select("tr")
    labels = [c.get_text(" ", strip=True) for c in rows[0].select("th")]
    fields = [labels.index(k) for k in ("Symbol", "Security", "GICS Sector", "GICS Sub-Industry")]
    members = []
    for row in rows[1:]:
        cells = row.select("td")
        ticker, name, sector, industry = [cells[i].get_text(" ", strip=True) for i in fields]
        members.append(dict(ticker=ticker.strip().upper().replace(".", "-"), name=name,
                            gics_sector=sector, industry=industry))
    return dict(source=SOURCE, source_type="secondary_index_constituents",
                effective_date=effective.isoformat(), retrieved_at=now.isoformat(), members=members)


def fetch():
    response = requests.get(SOURCE, timeout=(5, 25), headers={"User-Agent": "TradingResearch/1.0 (S&P index research)"})
    response.raise_for_status()
    return response.content


def constituents(path: Path, target, now, download=fetch):
    previous = None
    if path.exists():
        try:
            cached = json.loads(path.read_bytes())
            validate(cached, target)
            previous = cached
        except (ValueError, TypeError, KeyError):
            # A damaged cache is never eligible as fallback. Try the live source.
            pass
    try:
        snapshot = parse(download(), now)
        validate(snapshot, target, previous)
    except (requests.RequestException, ValueError, IndexError, KeyError) as exc:
        if previous is None:
            raise
        return previous, {"stale": True, "failure": type(exc).__name__, "attempted_at": now.isoformat()}
    atomic_json(path, snapshot)
    return snapshot, {"stale": False}
