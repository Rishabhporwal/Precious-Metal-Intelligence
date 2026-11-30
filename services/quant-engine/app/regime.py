"""Rules-based market-regime engine — transparent, debuggable, no ML.

Every verdict and plan is tagged with the regime it was issued in, and the
regime-flip alerter compares current regime against a live plan's regime.
November 2026 lesson: all platform statistics were earned in ONE regime
(waterfall + squeeze); this module makes the regime a first-class input.

Inputs (all free): stored daily gold candles (realized vol), FRED macro
observations (DGS10/DFII10 rates, GVZCLS vol index, DTWEXBGS dollar),
Stooq silver closes (gold/silver ratio). Every component degrades to
"unknown" honestly when its source is unavailable.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from app.db import get_pool
from providers import stooq

logger = logging.getLogger("regime")


def _pctile(values: list[float], x: float) -> float | None:
    """Percentile of x within values (0-100); None when insufficient data."""
    if len(values) < 30:
        return None
    return round(100 * sum(1 for v in values if v <= x) / len(values))


def _series_obs(series_id: str, days: int = 400) -> list[tuple[str, float]]:
    with get_pool().connection() as conn:
        rows = conn.execute(
            """
            SELECT as_of_date, value FROM macro_observations
            WHERE series_id = %s AND value IS NOT NULL
            ORDER BY as_of_date DESC LIMIT %s
            """,
            (series_id, days),
        ).fetchall()
    out = [(str(r["as_of_date"]), float(r["value"])) for r in rows if r["value"] is not None]
    out.sort(key=lambda x: x[0])
    return out


def _rates_state() -> tuple[str | None, dict]:
    """Rates-trending vs rates-chop: 20d absolute change of DGS10 and DFII10
    vs their own trailing noise. Both must agree; one series = unknown."""
    d10 = _series_obs("DGS10")
    r10 = _series_obs("DFII10")
    detail = {}
    states = []
    for name, series in (("nominal", d10), ("real", r10)):
        if len(series) < 40:
            states.append(None)
            detail[name] = "insufficient"
            continue
        window = series[-21:]
        change = abs(window[-1][1] - window[0][1])
        path = [v for _, v in window]
        noise = max(path) - min(path)
        if noise <= 0:
            states.append(None)
            continue
        detail[name] = {"change_20d": round(window[-1][1] - window[0][1], 3), "range_20d": round(noise, 3)}
        if change >= 0.30:  # 30bp+ move in 20 sessions = a real rates move
            direction = "up" if window[-1][1] > window[0][1] else "down"
            states.append(f"trending-{direction}")
        else:
            states.append("chop")
    valid = [s for s in states if s]
    if not valid:
        return None, detail
    if len(set(valid)) > 1:  # nominal and real disagree — mixed
        return "mixed", detail
    return valid[0], detail


def compute_regime(gold_daily: list[dict] | None = None) -> dict:
    """Return the current regime: {tag, vol_state, gvz_pct, rates_state,
    auag_pct, dxy_state, computed_at, components}."""
    now = datetime.now(UTC)
    out: dict = {"computed_at": now.isoformat(), "tag": "unknown"}

    # -- realized vol bucket from daily gold closes
    if gold_daily is None:
        with get_pool().connection() as conn:
            inst = conn.execute("SELECT id FROM instruments WHERE symbol='XAUUSD'").fetchone()
            gold_daily = []
            if inst:
                gold_daily = conn.execute(
                    """
                    SELECT market_ts, close FROM market_candles
                    WHERE instrument_id = %s AND interval = '1day'
                    ORDER BY market_ts DESC LIMIT 300
                    """,
                    (inst["id"],),
                ).fetchall()
    closes = [float(r["close"]) for r in gold_daily][::-1]
    vol_state = None
    gvz_pct = None
    if len(closes) >= 260:
        rets = [closes[i] / closes[i - 1] - 1 for i in range(1, len(closes))]
        # 20d realized vol series (annualized %)
        vols = []
        for i in range(20, len(rets) + 1):
            w = rets[i - 20:i]
            mean = sum(w) / 20
            var = sum((x - mean) ** 2 for x in w) / 19
            vols.append((var ** 0.5) * (252 ** 0.5) * 100)
        current = vols[-1]
        pct = _pctile(vols, current)
        vol_state = "extreme" if pct is not None and pct >= 90 else (
            "high" if pct is not None and pct >= 70 else (
                "low" if pct is not None and pct <= 30 else "normal"))
        out["vol_state"] = vol_state
        out["vol_pct"] = pct
        out["realized_vol_annual_pct"] = round(current, 1)

    # -- GVZ percentile (FRED GVZCLS)
    gvz = _series_obs("GVZCLS")
    if len(gvz) >= 60:
        values = [v for _, v in gvz]
        gvz_pct = _pctile(values, values[-1])
        out["gvz_pct"] = gvz_pct
        if vol_state is None and gvz_pct is not None:
            vol_state = "extreme" if gvz_pct >= 90 else ("high" if gvz_pct >= 70 else ("low" if gvz_pct <= 30 else "normal"))
            out["vol_state"] = vol_state

    # -- rates state
    rates_state, rates_detail = _rates_state()
    out["rates_state"] = rates_state or "unknown"
    out["rates_detail"] = rates_detail

    # -- dollar proxy trend (DTWEXBGS, 20d direction)
    dxy = _series_obs("DTWEXBGS")
    if len(dxy) >= 25:
        w = dxy[-21:]
        chg = (w[-1][1] / w[0][1] - 1) * 100
        out["dxy_state"] = ("rising" if chg > 0.5 else "falling" if chg < -0.5 else "flat")
        out["dxy_chg_20d_pct"] = round(chg, 2)
    else:
        out["dxy_state"] = "unknown"

    # -- gold/silver ratio percentile (stooq silver + gold closes)
    try:
        silver = stooq.fetch_daily_close("xagusd", days=400)
        if len(silver) >= 60 and len(closes) >= 60:
            gold_by_date = {str(r["market_ts"])[:10]: float(r["close"]) for r in gold_daily}
            ratios = []
            for d, sc in silver:
                gc = gold_by_date.get(d)
                if gc and sc > 0:
                    ratios.append(gc / sc)
            if len(ratios) >= 60:
                pct = _pctile(ratios, ratios[-1])
                out["auag_ratio"] = round(ratios[-1], 1)
                out["auag_pct"] = pct
    except Exception as exc:  # noqa: BLE001 — context, not critical
        logger.debug("gold/silver ratio failed: %s", exc)

    # -- tag: vol word + rates word
    vol_word = out.get("vol_state") or "unknown"
    rates_word = out.get("rates_state") or "unknown"
    out["tag"] = f"{vol_word}/{rates_word}"
    return out


def regime_history_recent(limit: int = 6) -> list[dict]:
    with get_pool().connection() as conn:
        rows = conn.execute(
            "SELECT computed_at, tag FROM regime_history ORDER BY computed_at DESC LIMIT %s",
            (limit,),
        ).fetchall()
    return [{"computed_at": r["computed_at"].isoformat(), "tag": r["tag"]} for r in rows]


def record_regime(regime: dict) -> bool:
    """Insert into regime_history only when the tag CHANGED (hysteresis source).
    Returns True when a flip was recorded."""
    with get_pool().connection() as conn:
        last = conn.execute(
            "SELECT tag FROM regime_history ORDER BY computed_at DESC LIMIT 1"
        ).fetchone()
        if last and last["tag"] == regime.get("tag"):
            return False
        conn.execute(
            """
            INSERT INTO regime_history (computed_at, tag, components)
            VALUES (%s, %s, %s)
            """,
            (datetime.now(UTC), regime.get("tag"),
             __import__("json").dumps({k: v for k, v in regime.items() if k != "tag"}, default=str)),
        )
        return True


def macro_alignment(direction: str) -> dict:
    """Is the verdict direction macro-confirmed or counter-macro?

    Gold's primary valuation anchor is the real yield: falling real yields +
    falling dollar = macro-bullish for gold; rising = macro-bearish. Uses
    LAGGED series (previous completed daily observation) so a plan generated
    before an observation never leaks same-day information.
    """
    d = "bullish" in direction or direction == "LONG" or direction == "long"
    dxy = _series_obs("DTWEXBGS")
    real = _series_obs("DFII10")
    out = {"alignment": "unknown", "components": {}}
    if len(dxy) >= 26:
        w = dxy[-27:-1]  # lagged: exclude the latest observation
        chg = (w[-1][1] / w[0][1] - 1) * 100
        out["components"]["dxy_20d_chg_pct"] = round(chg, 2)
        dxy_macro = "bearish" if chg > 0 else "bullish" if chg < 0 else None  # dollar up = gold bearish
        out["components"]["dxy_macro"] = dxy_macro
    if len(real) >= 26:
        w = real[-27:-1]
        chg = w[-1][1] - w[0][1]
        out["components"]["real_yield_20d_chg"] = round(chg, 3)
        real_macro = "bearish" if chg > 0.05 else "bullish" if chg < -0.05 else None  # real yields up = gold bearish
        out["components"]["real_yield_macro"] = real_macro
    macros = [v for v in out["components"].values() if isinstance(v, str)]
    if not macros:
        return out
    if all(m == "bullish" for m in macros):
        macro = "bullish"
    elif all(m == "bearish" for m in macros):
        macro = "bearish"
    else:
        out["alignment"] = "neutral"
        return out
    if macro == ("bullish" if d else "bearish"):
        out["alignment"] = "macro-confirmed"
    else:
        out["alignment"] = "counter-macro"
    return out
