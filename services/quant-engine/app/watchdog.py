"""Staleness watchdog: fail LOUD when a feed freezes.

The platform runs on a laptop that sleeps (found: 16h blind during the PCE
crash). The self-heal fixes data after the fact but says nothing WHILE it was
blind — and a frozen feed during an event window means the veto silently
never fires. This compares each feed's newest timestamp against its expected
cadence and Telegram-alerts once per stale episode (transition-only).
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from app.db import get_pool
from providers.telegram import send_message

logger = logging.getLogger("watchdog")

# feed key -> (expected max age in minutes, SQL for the newest timestamp)
FEEDS = {
    "quote_1min": (12, "SELECT max(received_at) t FROM market_quotes"),
    "candles_1min": (12, "SELECT max(market_ts) t FROM market_candles c JOIN instruments i ON i.id=c.instrument_id WHERE i.symbol='XAUUSD' AND interval='1min'"),
    "candles_1h": (120, "SELECT max(market_ts) t FROM market_candles c JOIN instruments i ON i.id=c.instrument_id WHERE i.symbol='XAUUSD' AND interval='1h'"),
    "news": (360, "SELECT max(fetched_at) t FROM news_articles"),
}


def check_feeds() -> dict:
    """Returns {feed: {age_min, stale}} and alerts on ok->stale transitions."""
    now = datetime.now(UTC)
    report = {}
    with get_pool().connection() as conn:
        state = {
            r["key"]: r["alerted_at"]
            for r in conn.execute("SELECT key, alerted_at FROM watchdog_state").fetchall()
        }
        for key, (max_age_min, sql) in FEEDS.items():
            row = conn.execute(sql).fetchone()
            age_min = None
            stale = False
            if row and row["t"]:
                age_min = (now - row["t"]).total_seconds() / 60
                stale = age_min > max_age_min
            report[key] = {"age_min": round(age_min, 1) if age_min is not None else None,
                           "stale": stale, "expected_max_age_min": max_age_min}
            alerted_at = state.get(key)
            if stale and alerted_at is None:
                ok, err = send_message(
                    f"🚨 Aurex FEED STALE: {key} is {age_min:.0f}m old "
                    f"(expected < {max_age_min}m) — the platform is blind until it heals."
                )
                if ok:
                    conn.execute(
                        """
                        INSERT INTO watchdog_state (key, alerted_at)
                        VALUES (%s, %s)
                        ON CONFLICT (key) DO UPDATE SET alerted_at = EXCLUDED.alerted_at
                        """,
                        (key, now),
                    )
                else:
                    logger.warning("watchdog alert failed: %s", err)
            elif not stale and alerted_at is not None:
                # recovered — clear the flag so the next freeze alerts again
                conn.execute("DELETE FROM watchdog_state WHERE key = %s", (key,))
                logger.info("watchdog: %s recovered after %.0fm", key, age_min or -1)
    return report
