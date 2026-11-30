"""Daily Verdict engine — the product's single deliverable.

Fuses every signal source the platform already produces into ONE call:
  direction (bullish / bearish / neutral) + confidence
  + an actionable plan: entry zone, stop-loss, T1, T2, key support/resistance
  + drivers (which evidence contributed, with plain-English labels)
  + invalidations (what would flip the call)

HARD RULE (spec §24.10-11): every number is computed here, deterministically,
from stored candles + strategy detections + macro/news records. The LLM may
only narrate the reasoning — it receives the computed plan and is forbidden
from producing levels. If the LLM is unavailable, the deterministic verdict
still ships with a template narrative.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from app.dataquality import freshness_flags
from indicators.oscillators import atr
from indicators.structure import full_structure_report

# direction vote weights
W_TREND_DAILY = 2.0
W_TREND_H1 = 1.0
W_STRATEGY_BIAS = 1.0
W_NEWS = 0.5
W_GLD = 0.5  # physical demand: ETF inflows = buying pressure, outflows = selling


def _atr_from_daily(daily: list[dict]) -> float | None:
    highs = [float(r["high"]) for r in daily[-20:]]
    lows = [float(r["low"]) for r in daily[-20:]]
    closes = [float(r["close"]) for r in daily[-20:]]
    if len(closes) < 15:
        return None
    vals = [v for v in atr(highs, lows, closes, 14) if v is not None]
    return vals[-1] if vals else None


def _direction_score(
    trend_daily: str,
    trend_hourly: str,
    strategy_bias: dict,
    news_net: float | None,
    gld_delta: float | None = None,
    cot_delta: float | None = None,
) -> tuple[float, list[dict]]:
    """Weighted votes -> score in roughly [-4.5, +4.5]. Positive = bullish."""
    score = 0.0
    drivers: list[dict] = []

    if trend_daily in ("up", "down"):
        v = W_TREND_DAILY if trend_daily == "up" else -W_TREND_DAILY
        score += v
        drivers.append({
            "source": "technical",
            "label": f"Daily trend is {trend_daily}",
            "plain": f"The daily chart trend is {trend_daily}.",
            "vote": v,
        })
    if trend_hourly in ("up", "down"):
        v = W_TREND_H1 if trend_hourly == "up" else -W_TREND_H1
        score += v
        drivers.append({
            "source": "technical",
            "label": f"1H trend is {trend_hourly}",
            "plain": f"The hourly chart trend is {trend_hourly}.",
            "vote": v,
        })

    b = int(strategy_bias.get("net", 0))
    if b:
        v = W_STRATEGY_BIAS if b > 0 else -W_STRATEGY_BIAS
        score += v
        n_bull = strategy_bias.get("bullish", 0)
        n_bear = strategy_bias.get("bearish", 0)
        drivers.append({
            "source": "strategies",
            "label": f"Pattern signals: {n_bull} bullish vs {n_bear} bearish (48h)",
            "plain": f"Our pattern detectors fired {n_bull} bullish and {n_bear} bearish signals in the last 48 hours.",
            "vote": v,
        })

    # news_net is driver-weighted and clipped to ±0.5 — any non-zero weighted
    # lean earns the news vote. (The old `abs() >= 1` gate was written for the
    # integer pre-driver scale and made this component permanently dead.)
    if news_net and news_net != 0:
        v = W_NEWS if news_net > 0 else -W_NEWS
        score += v
        drivers.append({
            "source": "news",
            "label": f"News sentiment net {news_net:+.2f} (driver-weighted)",
            "plain": f"Recent headlines lean {'positive' if news_net > 0 else 'negative'} for gold.",
            "vote": v,
        })

    # physical demand: GLD ETF tonnage delta over 30d. Meaningful only when the
    # flow is sizable relative to the trust (~1000t): ±5t over a month is noise.
    if gld_delta is not None and abs(gld_delta) >= 5:
        v = W_GLD if gld_delta > 0 else -W_GLD
        score += v
        drivers.append({
            "source": "physical",
            "label": f"GLD ETF holdings {'+' if gld_delta > 0 else ''}{gld_delta:.1f}t (30d)",
            "plain": (
                f"Investors {'added' if gld_delta > 0 else 'pulled'} about {abs(gld_delta):.0f} tonnes "
                f"{'into' if gld_delta > 0 else 'out of'} the biggest gold fund this month — "
                f"physical demand is {'rising' if gld_delta > 0 else 'falling'}."
            ),
            "vote": v,
        })
    # positioning: CFTC managed-money net futures position, 1-week delta.
    # Weekly data (Tuesday report); ±2k contracts over a week is noise.
    if cot_delta is not None and abs(cot_delta) >= 2000:
        v = W_GLD if cot_delta > 0 else -W_GLD
        score += v
        drivers.append({
            "source": "positioning",
            "label": f"COT managed-money net {'+' if cot_delta > 0 else ''}{cot_delta / 1000:.1f}k contracts (1w)",
            "plain": (
                f"Leveraged speculators {'added' if cot_delta > 0 else 'trimmed'} "
                f"{'longs' if cot_delta > 0 else 'exposure'} this week — "
                f"institutional positioning is {'shifting toward' if cot_delta > 0 else 'backing away from'} gold."
            ),
            "vote": v,
        })
    # evidence split: of the weighted evidence that actually voted (non-zero),
    # what share points bullish vs bearish. Honest: a vote-share, not a probability.
    bull_votes = sum(d["vote"] for d in drivers if d["vote"] > 0)
    bear_votes = -sum(d["vote"] for d in drivers if d["vote"] < 0)
    total_votes = bull_votes + bear_votes
    evidence_split = {
        "bullish_points": round(bull_votes, 2),
        "bearish_points": round(bear_votes, 2),
        "bullish_pct": round(100 * bull_votes / total_votes) if total_votes else None,
        "bearish_pct": round(100 * bear_votes / total_votes) if total_votes else None,
        "components": [
            {"label": d["label"], "points": d["vote"],
             "direction": "bullish" if d["vote"] > 0 else "bearish" if d["vote"] < 0 else "neutral"}
            for d in drivers
        ],
    }
    return round(score, 2), drivers, evidence_split


def _confidence(score: float, n_drivers: int, veto: bool) -> str:
    if veto:
        return "low"
    if abs(score) >= 3 and n_drivers >= 3:
        return "high"
    if abs(score) >= 1.5:
        return "medium"
    return "low"


def _levels_from_structure(
    price: float,
    sr: dict,
    pdh: float | None,
    pdl: float | None,
    atr_val: float | None,
    direction: str,
    recent_range: dict | None = None,
) -> dict:
    """Deterministic plan levels. Stop = structure side with an ATR floor; targets = R multiples."""
    supports = sorted((float(s["price"]) for s in sr.get("supports", [])), reverse=True)
    resistances = sorted(float(r["price"]) for r in sr.get("resistances", []))
    a = atr_val or max(price * 0.006, 5.0)  # conservative fallback

    # CONTINUATION MODE: price has broken beyond every detected structure level
    # (waterfall/ramp). The old pullback-entry plan would print targets already
    # consumed by price. Project fresh levels from the live ATR instead.
    recent = recent_range or {}
    r_high = recent.get("high")
    r_low = recent.get("low")
    if direction == "bearish" and (not supports or supports[0] > price * 1.005):
        # price below all known supports — continuation short at/near market
        stop = (r_high or price + 0.5 * a) + 0.4 * a
        entry_high = min(price + 0.15 * a, stop - 0.3 * a)
        entry_low = price - 0.15 * a
        plan = {
            "entry_low": round(entry_low, 2),
            "entry_high": round(entry_high, 2),
            "stop": round(stop, 2),
            "t1": round(price - 1.0 * a, 2),
            "t2": round(price - 2.0 * a, 2),
            "risk_per_oz": round(abs(stop - (entry_low + entry_high) / 2), 2),
            "mode": "continuation",
        }
        return plan
    if direction == "bullish" and (not resistances or resistances[-1] < price * 0.995):
        stop = (r_low or price - 0.5 * a) - 0.4 * a
        entry_high = price + 0.15 * a
        entry_low = max(price - 0.15 * a, stop + 0.3 * a)
        plan = {
            "entry_low": round(entry_low, 2),
            "entry_high": round(entry_high, 2),
            "stop": round(stop, 2),
            "t1": round(price + 1.0 * a, 2),
            "t2": round(price + 2.0 * a, 2),
            "risk_per_oz": round(abs(stop - (entry_low + entry_high) / 2), 2),
            "mode": "continuation",
        }
        return plan

    if direction == "bullish":
        entry_candidates = [s for s in supports if s < price]
        entry_low = entry_candidates[0] if entry_candidates else price - 0.5 * a
        entry_high = min(entry_low + 0.35 * a, price)
        stop = min(entry_low - 0.8 * a, (pdl or entry_low) - 0.2 * a)
        risk = entry_high - stop
        t1, t2 = entry_high + risk, entry_high + 2 * risk
    else:
        entry_candidates = [r for r in resistances if r > price]
        entry_high = entry_candidates[0] if entry_candidates else price + 0.5 * a
        entry_low = max(entry_high - 0.35 * a, price)
        stop = max(entry_high + 0.8 * a, (pdh or entry_high) + 0.2 * a)
        risk = stop - entry_low
        t1, t2 = entry_low - risk, entry_low - 2 * risk

    key_supports = [s for s in supports if s < price][:3]
    key_resistances = [r for r in resistances if r > price][:3]
    if pdl and pdl < price and pdl not in key_supports:
        key_supports.append(pdl)
    if pdh and pdh > price and pdh not in key_resistances:
        key_resistances.insert(0, pdh)

    return {
        "entry_low": round(entry_low, 2),
        "entry_high": round(entry_high, 2),
        "stop": round(stop, 2),
        "t1": round(t1, 2),
        "t2": round(t2, 2),
        "risk_per_oz": round(abs(entry_high - stop), 2),
        "supports": [round(s, 2) for s in sorted(set(key_supports), reverse=True)],
        "resistances": [round(r, 2) for r in sorted(set(key_resistances))],
        "atr14": round(a, 2),
    }


def event_veto(events: list[dict], now: datetime | None = None) -> tuple[bool, list[dict]]:
    """High-impact release within 48h (by name match) — shared by verdict + signals."""
    now = now or datetime.now(UTC)
    HIGH_IMPACT = ("cpi", "nonfarm", "non-farm", "nfp", "fomc", "federal funds", "pce")
    veto_events: list[dict] = []
    seen_events: set[tuple[str, str]] = set()
    today = now.date()
    for e in events:
        name = (e.get("release_name") or "").lower()
        if "claims" in name:  # weekly jobless claims are routine, not high-impact
            continue
        if not any(p in name for p in HIGH_IMPACT):
            continue
        try:
            raw_date = e["event_date"]
            d = raw_date if isinstance(raw_date, datetime) else datetime.fromisoformat(str(raw_date))
            d_date = d.date() if isinstance(d, datetime) else d
        except ValueError:
            continue
        if today <= d_date <= today + timedelta(days=2):
            key = (e.get("release_name") or "", str(d_date))
            if key in seen_events:
                continue
            seen_events.add(key)
            veto_events.append(e)
    return bool(veto_events), veto_events


def build_verdict(
    symbol: str,
    quote_price: float | None,
    daily: list[dict],
    hourly: list[dict],
    strategy_bias: dict,
    events: list[dict],
    news_net: float | None,
    gld_delta: float | None = None,
    cot_delta: float | None = None,
    regime: dict | None = None,
) -> dict:
    now = datetime.now(UTC)
    if quote_price is None:
        return {"error": "no live quote — cannot compute a verdict without current price"}

    # STALENESS GUARD: never present levels computed from stale candles confidently.
    fresh = freshness_flags(hourly=hourly, daily=daily)
    stale_note: str | None = None
    if fresh["stale"]:
        stale_note = "STALE INPUT DATA — " + ", ".join(fresh["stale"]) + "; levels may be outdated"

    closes = [float(r["close"]) for r in daily]
    highs = [float(r["high"]) for r in daily]
    lows = [float(r["low"]) for r in daily]
    h_closes = [float(r["close"]) for r in hourly]
    report = full_structure_report(highs, lows, closes, daily, hourly)

    # RECENT HOURLY SWINGS: the daily-scale structure report lags fast markets —
    # during the Nov-2026 waterfall it kept reporting levels the crash had
    # already broken. Merge confirmed swing highs/lows from the last 72h of
    # hourly candles so key_levels reflect current structure.
    h_highs = [float(r["high"]) for r in hourly]
    h_lows = [float(r["low"]) for r in hourly]
    if len(h_highs) >= 10:
        from indicators.structure import detect_swings

        h_swings = detect_swings(h_highs, h_lows)
        cutoff = datetime.now(UTC) - timedelta(hours=72)
        for sw in h_swings:
            ts = hourly[sw.index]["market_ts"] if sw.index < len(hourly) else None
            if ts is None:
                continue
            if getattr(ts, "tzinfo", None) is None:
                ts = ts.replace(tzinfo=UTC)
            if ts < cutoff:
                continue
            target = report.resistances if sw.kind == "high" else report.supports
            if not any(abs(float(x.get("price", 0)) - sw.price) < 1.0 for x in target):
                target.append({"price": sw.price, "source": "hourly_swing"})

    # multi-timeframe trend: reuse structure trend for daily-swing view, plus a
    # simple hourly EMA alignment for the short side
    trend_daily = report.trend
    trend_hourly = report.trend  # refined below
    if len(h_closes) >= 30:
        def _ema(vals: list[float], n: int) -> float | None:
            k = 2 / (n + 1)
            e = vals[0]
            for v in vals[1:]:
                e = v * k + e * (1 - k)
            return e
        e20, e50 = _ema(h_closes, 20), _ema(h_closes, 50)
        if e20 and e50:
            trend_hourly = "up" if e20 > e50 * 1.0005 else "down" if e20 < e50 * 0.9995 else "sideways"

    score, drivers, evidence_split = _direction_score(
        trend_daily, trend_hourly, strategy_bias, news_net, gld_delta,
        cot_delta=cot_delta)

    veto, veto_events = event_veto(events, now)

    if veto:
        direction = "neutral"
    elif score >= 1.5:
        direction = "bullish"
    elif score <= -1.5:
        direction = "bearish"
    else:
        direction = "neutral"

    confidence = _confidence(score, len(drivers), veto)
    atr_val = _atr_from_daily(daily)

    plan = None
    if direction != "neutral":
        plan = _levels_from_structure(quote_price, {
            "supports": report.supports,
            "resistances": report.resistances,
        }, report.pdh, report.pdl, atr_val, direction, recent_range={
            "high": max((float(r["high"]) for r in hourly[-24:]), default=None),
            "low": min((float(r["low"]) for r in hourly[-24:]), default=None),
        })
        # SCALP GEOMETRY: same zone, tighter stop/targets. Swing stops span the
        # whole trend (structure + 0.8×ATR); scalps risk 0.4×ATR beyond the
        # entry zone and target 1R/2R of that. Deterministic, same engine.
        if atr_val and plan.get("entry_low") is not None and plan.get("entry_high") is not None:
            scalp_r = 0.4 * atr_val
            if direction == "bullish":
                s_stop = plan["entry_low"] - scalp_r
                s_entry = (plan["entry_low"] + plan["entry_high"]) / 2
                s_t1, s_t2 = s_entry + scalp_r, s_entry + 2 * scalp_r
            else:
                s_stop = plan["entry_high"] + scalp_r
                s_entry = (plan["entry_low"] + plan["entry_high"]) / 2
                s_t1, s_t2 = s_entry - scalp_r, s_entry - 2 * scalp_r
            plan["scalp"] = {
                "entry_low": plan["entry_low"],
                "entry_high": plan["entry_high"],
                "stop": round(s_stop, 2),
                "t1": round(s_t1, 2),
                "t2": round(s_t2, 2),
                "risk_per_oz": round(abs(s_stop - s_entry), 2),
            }

    invalidations: list[str] = []
    if plan:
        invalidations.append(
            f"If gold closes beyond ${plan['stop']:,.0f} against this call, the view is wrong — the plan is void."
        )
    if veto_events:
        invalidations.append(
            "A high-impact release is due within 48h ("
            + ", ".join(e["release_name"] for e in veto_events[:3])
            + ") — expect violent moves either way; the plan stands down until it passes."
        )
    invalidations.append("If the trend flips against this call, the verdict is stale — refresh before acting.")

    if stale_note:
        confidence = "low"
        invalidations = list(invalidations) + [stale_note]
    # spread/slippage-aware sizing + quality gate (trader panel P3)
    sizing = None
    try:
        from app.sizing import size_plan

        if plan and plan.get("stop") and (plan.get("entry_low") or quote_price):
            entry_ref = (plan["entry_low"] + plan["entry_high"]) / 2 if plan.get("entry_low") else quote_price
            sizing = size_plan(direction, float(entry_ref), float(plan["stop"]))
    except Exception:  # noqa: BLE001 — sizing is advisory, never critical
        sizing = None
    macro = None
    try:
        from app.regime import macro_alignment

        macro = macro_alignment(direction)
    except Exception:  # noqa: BLE001 — context, never critical
        macro = None

    # macro confirmation: a counter-macro call is a flow/squeeze bet with
    # higher mean-reversion risk — notch confidence down one level
    if macro and macro.get("alignment") == "counter-macro" and confidence in ("high", "moderate"):
        confidence = "moderate" if confidence == "high" else "low"
        invalidations = list(invalidations) + [(
            "MACRO-COUNTER: gold is moving against the prevailing real-yield/dollar "
            "driver — this call is a flow/squeeze bet, structurally more prone to "
            "mean reversion than a macro-confirmed move."
        )]
        macro = None

    return {
        "symbol": symbol,
        "as_of": now.isoformat(),
        "price": quote_price,
        "regime": regime or {"tag": "unknown"},
        "macro_alignment": macro,
        "sizing": sizing,
        "direction": direction,
        "confidence": confidence,
        "score": score,
        "evidence_split": evidence_split,
        "data_quality": {"stale": fresh["stale"], "ok": not fresh["stale"]},
        "drivers": drivers,
        "trend_daily": trend_daily,
        "trend_hourly": trend_hourly,
        "event_risk": {
            "veto": veto,
            "events": [{"release": e["release_name"], "date": str(e["event_date"])} for e in veto_events],
        },
        "plan": plan,
        "invalidations": invalidations,
        "key_levels": {
            # nearest-to-price first: supports below price (descending),
            # resistances above price (ascending)
            "supports": sorted(
                (round(float(s["price"]), 2) for s in report.supports if float(s["price"]) < quote_price),
                reverse=True,
            )[:3],
            "resistances": sorted(
                (round(float(r["price"]), 2) for r in report.resistances if float(r["price"]) > quote_price),
            )[:3],
            "prev_day_high": round(report.pdh, 2) if report.pdh else None,
            "prev_day_low": round(report.pdl, 2) if report.pdl else None,
            "prev_week_high": round(report.pwh, 2) if report.pwh else None,
            "prev_week_low": round(report.pwl, 2) if report.pwl else None,
        },
        "method": "deterministic weighted votes; levels from stored structure + ATR; LLM narrates only",
    }
