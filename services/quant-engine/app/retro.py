"""Weekly retro: what did the engine call vs what happened.

Every Monday 09:00 GST — plans issued/decided/hits, directional accuracy,
regime timeline, calibration growth. The loop that makes the verdict engine
accountable; without it the calibration stays anecdote forever.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from app.db import get_pool
from providers.telegram import send_message

logger = logging.getLogger("retro")


def build_retro() -> str:
    now = datetime.now(UTC)
    week_ago = now - timedelta(days=7)
    with get_pool().connection() as conn:
        plans = conn.execute(
            """
            SELECT direction, status, verdict_score, regime_tag, created_at::date d
            FROM prediction_audit WHERE created_at >= %s ORDER BY created_at
            """,
            (week_ago,),
        ).fetchall()
        regimes = conn.execute(
            """
            SELECT computed_at, tag FROM regime_history
            WHERE computed_at >= %s ORDER BY computed_at
            """,
            (week_ago,),
        ).fetchall()
        cal = conn.execute(
            """
            SELECT status, count(*) n FROM prediction_audit
            WHERE verdict_score IS NOT NULL
              AND status IN ('hit_t1','hit_t2','stopped','expired')
            GROUP BY 1
            """
        ).fetchall()
    decided = [p for p in plans if p["status"] in ("hit_t1", "hit_t2", "stopped", "expired")]
    hits = sum(1 for p in decided if p["status"] in ("hit_t1", "hit_t2"))
    flips = []
    for r in regimes:
        if not flips or flips[-1][1] != r["tag"]:
            flips.append((r["computed_at"].strftime("%d %b %H:%M"), r["tag"]))
    lines = [
        "📊 Aurex WEEKLY RETRO (last 7 days)",
        (f"Plans issued: {len(plans)} | decided: {len(decided)} | "
         f"targets hit: {hits}/{len(decided) or 1}"),
        ("Still pending: "
         f"{sum(1 for p in plans if p['status'] == 'pending')} | "
         f"superseded: {sum(1 for p in plans if p['status'] == 'superseded')}"),
    ]
    if flips:
        lines.append("Regime timeline: " + " → ".join(f"{t} {tag}" for t, tag in flips[-4:]))
    cal_n = sum(r["n"] for r in cal)
    if cal_n:
        lines.append(f"Calibration ledger: n={cal_n} decided (all-time)")
    lines.append("Full tables: Prediction Audit page.")
    return "\n".join(lines)


def send_retro() -> tuple[bool, str | None]:
    ok, send_err = send_message(build_retro())
    if not ok:
        logger.warning("retro send failed: %s", send_err)
    return ok, send_err
