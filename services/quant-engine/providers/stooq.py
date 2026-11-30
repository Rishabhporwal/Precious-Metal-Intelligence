"""Stooq free daily CSV data (no key): silver spot for the gold/silver ratio.

Used ONLY as a slow context input (daily closes) — not a trade-data feed.
Symbol notes: xagusd = silver spot; the URL pattern is
https://stooq.com/q/d/l/?s=xagusd&i=d (CSV: Date,Open,High,Low,Close,Volume)
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

import httpx

logger = logging.getLogger("stooq")

BASE = "https://stooq.com/q/d/l/"


def fetch_daily_close(symbol: str = "xagusd", days: int = 400) -> list[tuple[str, float]]:
    """Return ascending [(date_iso, close)] for the symbol; empty on failure."""
    start = (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%d")
    end = datetime.now(UTC).strftime("%Y-%m-%d")
    try:
        r = httpx.get(BASE, params={"s": symbol, "i": "d", "d1": start, "d2": end}, timeout=20)
        r.raise_for_status()
    except Exception as exc:  # noqa: BLE001 — caller degrades gracefully
        logger.warning("stooq %s failed: %s", symbol, exc)
        return []
    out: list[tuple[str, float]] = []
    lines = r.text.strip().splitlines()
    for line in lines[1:]:  # skip header
        parts = line.split(",")
        if len(parts) < 5:
            continue
        try:
            close = float(parts[4])
            out.append((parts[0], close))
        except ValueError:
            continue
    out.sort(key=lambda x: x[0])
    return out
