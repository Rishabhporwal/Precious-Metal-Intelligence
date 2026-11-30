"""Scheduler service: macro/calendar/CFTC/news polling on fixed intervals.

Runs as its own compose service (same quant image):
    python -m scheduler

Intervals (seconds, env-overridable):
- FRED macro observations: every 6h
- FRED release calendar:   every 12h
- CFTC positioning:        every 12h (reports are weekly, Fri data)
- News RSS:                every 30 min
Failures log and never crash the loop; nothing is fabricated.
"""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import UTC, datetime

from app.db import get_pool
from app.macrodata import (
    insert_economic_events,
    insert_macro_observations,
    insert_news,
)
from providers.cftc import CftcProvider
from providers.fred import RELEASE_WATCHLIST, FredProvider
from providers.news_rss import fetch_all_news

logging.basicConfig(
    level=logging.getLevelNamesMapping().get(os.environ.get("LOG_LEVEL", "INFO").upper(), logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("scheduler")
_last_brief_date = None
logging.getLogger("httpx").setLevel(logging.WARNING)

MACRO_INTERVAL = int(os.environ.get("MACRO_INTERVAL_SECONDS", str(6 * 3600)))
CALENDAR_INTERVAL = int(os.environ.get("CALENDAR_INTERVAL_SECONDS", str(12 * 3600)))
CFTC_INTERVAL = int(os.environ.get("CFTC_INTERVAL_SECONDS", str(12 * 3600)))
NEWS_INTERVAL = int(os.environ.get("NEWS_INTERVAL_SECONDS", "1800"))
ANALYSIS_INTERVAL = int(os.environ.get("ANALYSIS_INTERVAL_SECONDS", str(12 * 3600)))
DAILY_BRIEF_HOUR_NOTE = "brief fires once per day at 08:00 IST"
GLD_SYNC_INTERVAL = int(os.environ.get("GLD_SYNC_INTERVAL_SECONDS", str(6 * 3600)))
VERDICT_INTERVAL = int(os.environ.get("VERDICT_INTERVAL_SECONDS", str(6 * 3600)))
STRATEGY_VERDICT_INTERVAL = int(os.environ.get("STRATEGY_VERDICT_INTERVAL_SECONDS", str(15 * 60)))
SIGNAL_INTERVAL = int(os.environ.get("SIGNAL_INTERVAL_SECONDS", str(15 * 60)))


def sync_macro(fred: FredProvider) -> None:
    if not fred.api_key:
        logger.warning("FRED_API_KEY not set — macro sync skipped (no data is fabricated)")
        return
    rows = fred.fetch_all_observations()
    written = insert_macro_observations(rows)
    logger.info("FRED sync: %d observations fetched, %d new rows", len(rows), written)


# Official FOMC decision dates (statement = day 2 of the meeting, 2pm EST).
# 2026 verified from federalreserve.gov/monetarypolicy/fomccalendars.htm and
# chicagofed.org (both agree); 2027 derived from the Fed's published blackout
# calendar (blackout ends the Thursday after the meeting).
FOMC_SEED: list[str] = [
    "2026-12-09",
    "2027-01-27", "2027-03-17", "2027-04-28", "2027-06-09",
    "2027-07-28", "2027-09-15", "2027-10-27", "2027-12-08",
]


def sync_fomc_seed() -> None:
    """Seed scheduled FOMC decisions — the veto's HIGH_IMPACT matcher keys on
    'fomc', so a seeded row automatically stands the engine down 48h ahead."""
    events = [
        {"source": "fomc_schedule", "release_name": "FOMC Decision",
         "series_id": None, "event_date": d, "actual_value": None, "units": None}
        for d in FOMC_SEED
    ]
    written = insert_economic_events(events)
    logger.info("FOMC seed: %d dates upserted (%d written)", len(events), written)


def sync_calendar(fred: FredProvider) -> None:
    if not fred.api_key:
        return
    events = []
    for release_id, name in RELEASE_WATCHLIST.items():
        try:
            for d in fred.release_dates(release_id, limit=6):
                events.append({
                    "source": "fred_release",
                    "release_name": name,
                    "series_id": None,
                    "event_date": d["date"],
                    "actual_value": None,
                    "units": None,
                })
        except Exception as exc:  # noqa: BLE001
            logger.warning("release %s failed: %s", release_id, exc)
    written = insert_economic_events(events)
    logger.info("calendar sync: %d release dates, %d new rows", len(events), written)


def sync_cftc(cftc: CftcProvider) -> None:
    rows = cftc.fetch_all_positioning()
    written = insert_macro_observations(rows)
    logger.info("CFTC sync: %d rows fetched, %d new rows", len(rows), written)


def sync_news() -> None:
    articles = fetch_all_news()
    written = insert_news(articles)
    logger.info("news sync: %d articles fetched, %d new rows", len(articles), written)


def sync_regime() -> dict:
    """Compute the current regime, record flips, and alert stale plans.

    Hysteresis: a flip only alerts once the NEW tag has been recorded twice
    (two consecutive computations agree) — wiggle-proofing."""
    from app import regime as regime_mod
    from providers.telegram import send_message

    regime = regime_mod.compute_regime()
    regime_mod.record_regime(regime)
    tag = regime.get("tag", "unknown")

    # how many consecutive identical new tags? need 2 before alerting
    history = regime_mod.regime_history_recent(3)
    stable = len(history) >= 2 and all(h["tag"] == tag for h in history[:2])

    # pending plans issued under a different regime
    with get_pool().connection() as conn:
        plans = conn.execute(
            """
            SELECT id, direction, regime_tag, flip_alerted, stop, t1
            FROM prediction_audit WHERE symbol = 'XAUUSD' AND status = 'pending'
            """
        ).fetchall()
    stale = [
        p for p in plans
        if p["regime_tag"] and p["regime_tag"] != tag and not p["flip_alerted"]
    ]
    if stale and stable:
        ids = ", ".join(f"#{p['id']}" for p in stale)
        ok, err = send_message(
            f"⚠️ Aurex REGIME FLIP: now '{tag}' — "
            f"plans {ids} were issued under '{stale[0]['regime_tag']}'. "
            f"Those plans are stale: stand down or re-issue."
        )
        if ok:
            with get_pool().connection() as conn:
                for p in stale:
                    conn.execute(
                        "UPDATE prediction_audit SET flip_alerted = true WHERE id = %s",
                        (p["id"],),
                    )
            logger.info("regime-flip alert sent for %s", ids)
        else:
            logger.warning("regime-flip alert failed: %s", err)
    return regime


_crypto_last = {"candles": 0.0, "deriv": 0.0, "crosscheck": 0.0}
CRYPTO_CANDLES_SECONDS = int(os.environ.get("CRYPTO_CANDLES_SECONDS", "900"))   # 15 min, 3w
CRYPTO_DERIV_SECONDS = int(os.environ.get("CRYPTO_DERIV_SECONDS", "1800"))      # 30 min, 9w
CROSSCHECK_SECONDS = int(os.environ.get("CROSSCHECK_SECONDS", "1800"))          # 30 min


def sync_crypto() -> None:
    """BTC/ETH/SOL + price cross-check on the free-tier cadence."""
    import time as _t

    from ingestion import crypto
    from ingestion.worker import _cross_source_price_check

    now = _t.monotonic()
    if now - _crypto_last["crosscheck"] >= CROSSCHECK_SECONDS:
        _crypto_last["crosscheck"] = now
        _cross_source_price_check()
    if now - _crypto_last["candles"] >= CRYPTO_CANDLES_SECONDS:
        _crypto_last["candles"] = now
        crypto.sync_candles()
    if now - _crypto_last["deriv"] >= CRYPTO_DERIV_SECONDS:
        _crypto_last["deriv"] = now
        crypto.sync_deriv()


def sync_watchdog() -> None:
    from app.watchdog import check_feeds

    check_feeds()


def sync_snapshot() -> None:
    from app.snapshot import snapshot

    res = snapshot()
    logger.info("nightly snapshot: %s", res)


def sync_retro() -> None:
    from app.retro import send_retro

    ok, _send_err = send_retro()
    if ok:
        logger.info("weekly retro sent")


def sync_walkforward() -> None:
    """Daily walk-forward persistence: 1h tactical folds + DEEP daily folds.

    The daily interval spans 19 years of stored candles — every regime
    (2008, 2011 top, 2013 crash, 2020 covid, 2022 rates, the Nov-2026
    waterfall) — which is the multi-regime evidence the verdict weights
    have never had."""
    from app.api.backtests import persist_walkforward, run_walkforward

    tactical = run_walkforward("XAUUSD", "1h", folds=4, warmup=100, limit=3000)
    persist_walkforward(tactical)
    deep = run_walkforward("XAUUSD", "1day", folds=5, warmup=60, limit=4500)
    deep["run_id"] = persist_walkforward(deep)
    for sid, v in deep["strategies"].items():
        logger.info(
            "walk-forward daily %s: %s OOS trades, win rate %s",
            sid, v["total_oos_trades"], v["aggregate_win_rate"],
        )


def sync_plan_alerts() -> None:
    """Notify Telegram when a live plan's entry/stop/target level is touched."""
    from app.plan_alerts import check_and_alert

    n = check_and_alert("XAUUSD")
    if n:
        logger.info("plan-level alerts sent: %s", n)


def sync_news_backlog() -> None:
    """Classify the unclassified news backlog until it is under control.

    The 12h analysis cycle (limit 30) cannot keep up with feed inflow — found
    76 unclassified vs 20 classified in 48h, and the verdict's news vote went
    silent on the stale minority. Runs every 6h: ~4-8 extra LLM calls/day.
    """
    import asyncio

    from app.api.analyst import classify_news
    from app.db import get_pool

    with get_pool().connection() as conn:
        row = conn.execute(
            "SELECT count(*) FROM news_articles WHERE classified = false AND fetched_at > now() - interval '7 days'"
        ).fetchone()
    backlog = row["count"] if row else 0
    if backlog < 10:
        logger.info("news backlog ok (%s unclassified)", backlog)
        return
    limit = min(80, backlog)
    cls = asyncio.run(classify_news(limit=limit))
    logger.info("news catch-up: %s of %s classified", str(cls)[:60], backlog)


def sync_analysis() -> None:
    """Daily AI analyst run + news classification (LLM, cached)."""
    import asyncio

    from ai import graph as analyst_graph

    async def _run():
        result = await analyst_graph.run_analysis("XAUUSD", "1day")
        logger.info("analysis: status=%s cache=%s", result.get("status"),
                    (result.get("llm_meta") or {}).get("cache_hit"))
        try:
            from app.api.analyst import classify_news

            cls = await classify_news(limit=30)
            logger.info("news classification: %s", cls)
            from news.clustering import cluster_events
            from providers.llm import LLMConfig

            if LLMConfig().configured:
                clu = await cluster_events(LLMConfig())
                logger.info("news clustering: %s", clu)
        except Exception as exc:  # noqa: BLE001
            logger.warning("news classification skipped: %s", exc)

    asyncio.run(_run())


def sync_verdict() -> None:
    """Daily Verdict: fuse everything into one call (deterministic + LLM narrative)."""
    import urllib.request

    req = urllib.request.Request(
        "http://localhost:8001/v1/verdict/generate?symbol=XAUUSD", method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=600) as resp:
            body = json.loads(resp.read())
        logger.info(
            "verdict: %s (%s) plan=%s llm=%s",
            body.get("direction"), body.get("confidence"),
            bool(body.get("plan")), bool(body.get("narrative")),
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("verdict generation failed: %s", exc)


def sync_strategy_verdicts() -> None:
    """Independent per-strategy verdicts (new spec §5), persisted snapshots."""
    import urllib.request

    req = urllib.request.Request(
        "http://localhost:8001/v1/strategy-verdicts/evaluate?symbol=XAUUSD&interval=1h",
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            body = json.loads(resp.read())
        logger.info("strategy verdicts: %s", body.get("counts"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("strategy verdict evaluation failed: %s", exc)


def sync_signals() -> None:
    """Trading signals (enhancement spec §2): 9-state decision layer."""
    import urllib.request

    req = urllib.request.Request(
        "http://localhost:8001/v1/signals/generate?symbol=XAUUSD&interval=1h",
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=600) as resp:
            body = json.loads(resp.read())
        logger.info("signal: %s (score %s, veto %s)", body.get("signal_type"),
                    body.get("score"), body.get("event_veto"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("signal generation failed: %s", exc)


def sync_daily_brief() -> None:
    """Send the morning Gold Brief (deterministic, no LLM) — once per day."""
    import datetime as _dt

    from app import briefs

    global _last_brief_date
    if briefs.due_for_brief(_last_brief_date):
        ok, err = briefs.send_daily_brief("XAUUSD")
        if ok:
            _last_brief_date = _dt.datetime.now(_dt.UTC).date()
            logger.info("daily brief sent")
        else:
            logger.warning("daily brief not sent: %s", err)



def sync_predictions() -> None:
    """Grade pending prediction audits against actual candles."""
    import httpx

    r = httpx.post("http://localhost:8001/v1/predictions/grade", timeout=120)
    if r.status_code == 200:
        logger.info("prediction audit: %s graded", r.json().get("graded", 0))


def sync_gld() -> None:
    """Daily GLD ETF tonnage (physical demand) — SPDR archive, no key needed."""

    from app.macrodata import gld_holdings_summary, upsert_gld_holdings
    from providers.gld import fetch_gld_holdings

    rows = fetch_gld_holdings(max_rows=70)
    written = upsert_gld_holdings(rows)
    summary = gld_holdings_summary(30)
    logger.info(
        "gld sync: %s rows stored | latest %.1ft on %s (30d delta %s t)",
        written, (summary or {}).get("tonnes", 0) or 0,
        (summary or {}).get("date", "?"), (summary or {}).get("delta_tonnes", "?"),
    )

def run() -> None:
    logger.info("scheduler starting (macro %ss / calendar %ss / cftc %ss / news %ss)",
                MACRO_INTERVAL, CALENDAR_INTERVAL, CFTC_INTERVAL, NEWS_INTERVAL)
    fred = FredProvider(api_key=os.environ.get("FRED_API_KEY") or None)
    cftc = CftcProvider()
    get_pool()  # open pool eagerly

    last = {"macro": 0.0, "calendar": 0.0, "cftc": 0.0, "news": 0.0, "gld": 0.0}

    # initial syncs
    sync_macro(fred)
    last["macro"] = time.monotonic()
    sync_calendar(fred); sync_fomc_seed()
    last["calendar"] = time.monotonic()
    sync_cftc(cftc)
    last["cftc"] = time.monotonic()
    sync_news()
    last["news"] = time.monotonic()

    sync_analysis()
    sync_verdict()
    sync_strategy_verdicts()
    sync_signals()
    try:
        sync_gld()
    except Exception as exc:  # noqa: BLE001 — a failed archive fetch must not kill boot
        logger.warning("gld boot sync failed: %s", exc)
    try:
        sync_predictions()
    except Exception as exc:  # noqa: BLE001
        logger.warning("prediction grading failed: %s", exc)

    last_snapshot_date = None
    last_retro_date = None
    while True:
        time.sleep(30)
        now = time.monotonic()
        try:
            if now - last["macro"] >= MACRO_INTERVAL:
                sync_macro(fred)
                last["macro"] = now
            if now - last["calendar"] >= CALENDAR_INTERVAL:
                sync_calendar(fred); sync_fomc_seed()
                last["calendar"] = now
            if now - last["cftc"] >= CFTC_INTERVAL:
                sync_cftc(cftc)
                last["cftc"] = now
            try:
                sync_watchdog()
            except Exception as exc:  # noqa: BLE001 — watchdog must not kill the cycle
                logger.warning("watchdog failed: %s", exc)
            try:
                sync_crypto()
            except Exception as exc:  # noqa: BLE001 — crypto must never break gold ingestion
                logger.warning("crypto sync failed: %s", exc)
            try:
                sync_regime()
            except Exception as exc:  # noqa: BLE001 — regime is context, never critical
                logger.warning("regime sync failed: %s", exc)
            try:
                now_gst_hour = datetime.now(UTC).hour
                today = datetime.now(UTC).date().isoformat()
                if now_gst_hour == 0 and last_snapshot_date != today:
                    sync_snapshot()
                    last_snapshot_date = today
                if datetime.now(UTC).weekday() == 0 and now_gst_hour in (4, 5) and last_retro_date != today:
                    sync_retro()  # Monday ~08:00-09:00 GST, once
                    last_retro_date = today
                sync_walkforward()
            except Exception as exc:  # noqa: BLE001 — validation must not kill the cycle
                logger.warning("walk-forward/snapshot failed: %s", exc)
            try:
                sync_plan_alerts()
            except Exception as exc:  # noqa: BLE001 — alerts must not kill the cycle
                logger.warning("plan alerts failed: %s", exc)
            try:
                sync_news_backlog()
            except Exception as exc:  # noqa: BLE001 — classification must not kill the cycle
                logger.warning("news backlog catch-up failed: %s", exc)
            if now - last["news"] >= NEWS_INTERVAL:
                sync_news()
                last["news"] = now
            if now - last.get("analysis", 0) >= ANALYSIS_INTERVAL:
                sync_analysis()
                last["analysis"] = now
            if now - last.get("verdict", 0) >= VERDICT_INTERVAL:
                sync_verdict()
                last["verdict"] = now
            if now - last.get("strategy_verdicts", 0) >= STRATEGY_VERDICT_INTERVAL:
                sync_strategy_verdicts()
                last["strategy_verdicts"] = now
            if now - last.get("signals", 0) >= SIGNAL_INTERVAL:
                sync_signals()
                last["signals"] = now
            if now - last.get("gld", 0) >= GLD_SYNC_INTERVAL:
                try:
                    sync_gld()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("gld sync failed: %s", exc)
                last["gld"] = now
            sync_daily_brief()
        except Exception:
            logger.exception("scheduler cycle failed")


if __name__ == "__main__":
    run()
