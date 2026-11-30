"""Plan-level alerts: when a pending prediction-audit plan's entry / stop /
T1 / T2 level is touched by real candles, notify Telegram — once per level.

The trader-panel point: a plan that only exists while you stare at the screen
is decorative. November's waterfall hit plan targets at hours the owner was
away; this closes that gap using the same candles the grader uses.
"""

from __future__ import annotations

import logging

from app.db import get_pool
from providers.telegram import send_message

logger = logging.getLogger("plan_alerts")

LEVELS = (
    ("stop", "STOP HIT — exit/invalidation level touched"),
    ("t1", "TARGET 1 reached"),
    ("t2", "TARGET 2 reached"),
    ("entry", "Entry zone touched — plan is now live"),
)


def check_and_alert(symbol: str = "XAUUSD") -> int:
    """Grade pending plans against recent 1h candles; alert on first touch."""
    symbol = symbol.upper()
    sent = 0
    with get_pool().connection() as conn:
        plans = conn.execute(
            """
            SELECT id, direction, entry_low, entry_high, stop, t1, t2, created_at, touches_notified
            FROM prediction_audit
            WHERE symbol = %s AND status = 'pending'
            ORDER BY created_at DESC
            """,
            (symbol,),
        ).fetchall()
        inst = conn.execute("SELECT id FROM instruments WHERE symbol = %s", (symbol,)).fetchone()
        if inst is None:
            return 0
        candles = conn.execute(
            """
            SELECT market_ts, high, low, close FROM market_candles
            WHERE instrument_id = %s AND interval = '1h'
              AND market_ts >= now() - interval '3 hours'
            ORDER BY market_ts DESC LIMIT 3
            """,
            (inst["id"],),
        ).fetchall()
    if not candles:
        return 0
    newest = candles[0]
    hi, lo = float(newest["high"]), float(newest["low"])
    for plan in plans:
        notified = plan["touches_notified"] or ""
        new_tags = []
        for key, label in LEVELS:
            if key in notified:
                continue
            if key == "entry":
                el, eh = plan["entry_low"], plan["entry_high"]
                if el is None or eh is None:
                    continue
                touched = lo <= float(eh) and hi >= float(el)
                value = f"{float(el):.2f}-{float(eh):.2f}"
            else:
                lvl = plan[key]
                if lvl is None:
                    continue
                touched = lo <= float(lvl) <= hi
                value = f"{float(lvl):.2f}"
            if not touched:
                continue
            new_tags.append(key)
            direction = (plan["direction"] or "").upper()
            ok, err = send_message(
                f"⚠️ Aurex {symbol} plan #{plan['id']} ({direction}): "
                f"{label} @ {value} "
                f"(candle {newest['market_ts'].strftime('%d %b %H:%M')} UTC)"
            )
            if ok:
                sent += 1
            else:
                logger.warning("plan alert send failed: %s", err)
        if new_tags:
            with get_pool().connection() as conn:
                conn.execute(
                    "UPDATE prediction_audit SET touches_notified = %s WHERE id = %s",
                    (",".join(filter(None, [notified, *new_tags])), plan["id"]),
                )
    if sent:
        logger.info("plan alerts sent: %s", sent)
    return sent
