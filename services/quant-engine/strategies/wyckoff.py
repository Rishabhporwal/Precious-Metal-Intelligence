"""Wyckoff P0 events: Spring and Upthrust (basic event detection, no phase claims)."""

from __future__ import annotations

from strategies.base import ALGO_VERSION, CandleContext, Detection, Strategy


# Sunday candles are thin-liquidity feed artifacts (spot gold barely trades
# before ~22:00 UTC) — the Nov 29 feed printed carry-over candles all day and
# a 3704 wick at the open; a "spring" read off either is noise
def _in_weekend_open_window(ts) -> bool:
    return ts.weekday() == 6 or (ts.weekday() == 0 and ts.hour < 1)


class WyckoffSpringStrategy(Strategy):
    strategy_id = "wyckoff_spring"
    name = "Wyckoff Spring"
    description = (
        "After a consolidation (N bars with range inside a support band), a break below "
        "support that is reclaimed within M bars — a spring. Price-only; no volume or "
        "phase claims. Weekend-open wick candles and >4xATR spike candles are ignored."
    )
    default_params = {"consolidation_bars": 20, "range_atr": 2.0, "reclaim_bars": 3}

    def detect(self, ctx: CandleContext) -> list[Detection]:
        p = {**self.default_params, **ctx.params}
        n = len(ctx.closes)
        out: list[Detection] = []
        i = p["consolidation_bars"]
        while i < n - p["reclaim_bars"] - 1:
            atrv = ctx.atr_at(i)
            if atrv is None:
                i += 1
                continue
            window_lo = min(ctx.lows[i - p["consolidation_bars"] : i])
            window_hi = max(ctx.highs[i - p["consolidation_bars"] : i])
            in_range = (window_hi - window_lo) <= p["range_atr"] * atrv
            if in_range:
                support = window_lo
                # spring: break below support then reclaim within M bars
                for j in range(i, min(n, i + p["reclaim_bars"] + 1)):
                    # ignore anchor candles that are weekly-open wicks or
                    # volatility spikes (>4xATR range) — a "reclaim close" off
                    # such a candle is noise, not a spring (found: the Nov 29
                    # 23:00 Sunday-open candle 3654->3704->3694 faked a spring)
                    if _in_weekend_open_window(ctx.times[j]):
                        continue
                    if (ctx.highs[j] - ctx.lows[j]) > 4 * atrv:
                        continue
                    if ctx.lows[j] < support and ctx.closes[j] > support:
                        out.append(
                            Detection(
                                strategy_id=self.strategy_id,
                                algo_version=ALGO_VERSION,
                                symbol=ctx.symbol,
                                interval=ctx.interval,
                                direction="bullish",
                                anchor_time=ctx.times[j],
                                levels={"support": support, "spring_low": ctx.lows[j], "range_high": window_hi},
                                evidence=[
                                    f"consolidation {p['consolidation_bars']} bars ({window_lo:.4f}-{window_hi:.4f})",
                                    f"break below support {support:.4f} at bar {j} (low {ctx.lows[j]:.4f})",
                                    f"reclaimed close {ctx.closes[j]:.4f}",
                                ],
                                params=p,
                            )
                        )
                        i = j + 1
                        break
                else:
                    i += 1
            else:
                i += 1
        return out[-6:]

