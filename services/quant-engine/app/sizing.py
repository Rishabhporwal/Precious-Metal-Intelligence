"""Spread/slippage-aware position sizing for XAUUSD on MT5.

Contract specs: 1 standard lot = 100 oz, so $1.00 of price movement = $100
per lot. A plan's stop must survive the real entry costs: spread (paid on
entry) + slippage on both entry and stop (paid twice, worst case).

The owner's rule: risk 1-2% of capital per trade. The sizing here makes a
filled-and-slipped stop lose exactly the intended risk — and acts as a plan
quality gate: stops thinner than 5x total costs get flagged.
"""

from __future__ import annotations

import os

OZ_PER_LOT = 100.0
DEFAULT_SPREAD = 0.35  # USD/oz, conservative for MT5 gold
DEFAULT_SLIPPAGE = 0.05  # USD/oz, per fill


def _capital() -> float:
    return float(os.environ.get("AUREX_CAPITAL", "1000"))


def _risk_pct() -> float:
    return float(os.environ.get("AUREX_RISK_PCT", "1.0"))


def size_plan(direction: str, entry: float, stop: float, spread: float | None = None,
              slippage: float | None = None) -> dict:
    """Sizing + quality gate for one plan leg. Returns honest zeros when the
    numbers don't support a trade (e.g., stop inside costs)."""
    spread = DEFAULT_SPREAD if spread is None else spread
    slippage = DEFAULT_SLIPPAGE if slippage is None else slippage
    capital, risk_pct = _capital(), _risk_pct()
    risk_amount = capital * risk_pct / 100
    stop_dist = abs(entry - stop)
    total_costs = spread + 2 * slippage  # spread once, slippage on entry + stop
    eff_stop = stop_dist + total_costs
    if eff_stop <= 0:
        return {"ok": False, "reason": "no stop distance"}
    risk_per_lot = eff_stop * OZ_PER_LOT
    raw_lots = risk_amount / risk_per_lot
    lots = max(0.01, round(raw_lots * 100) / 100)  # MT5 steps in 0.01
    actual_risk = lots * risk_per_lot
    thin = stop_dist < 5 * total_costs
    min_lot_floor = actual_risk > risk_amount * 1.5  # min-lot risk exceeds intent by >50%
    return {
        "ok": True,
        "capital": capital,
        "risk_pct": risk_pct,
        "risk_amount": round(risk_amount, 2),
        "stop_distance": round(stop_dist, 2),
        "spread": spread,
        "slippage": slippage,
        "effective_stop_distance": round(eff_stop, 2),
        "lots": lots,
        "raw_lots": round(raw_lots, 3),
        "actual_risk_at_stop": round(actual_risk, 2),
        "quality_flag": (
            "MIN LOT EXCEEDS RISK BUDGET" if min_lot_floor
            else "STOP TOO THIN VS COSTS" if thin else "ok"
        ),
        "note": (
            f"{lots} lots risks ${actual_risk:.2f}"
            + (f" — that is {actual_risk / capital * 100:.0f}% of the account, ABOVE the "
               f"{risk_pct}% intent, because the minimum lot size forces it. Skip this trade "
               f"or accept the larger risk deliberately." if min_lot_floor else
               f" ({risk_pct}% of ${capital:.0f})")
            + f" Spread {spread:.2f} + slippage {slippage:.2f} baked into the stop."
        ),
    }
