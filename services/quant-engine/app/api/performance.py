"""Per-strategy performance (new spec §8): evaluate + compare — real numbers only."""

from __future__ import annotations

import json

from fastapi import APIRouter, HTTPException, Query

from app.api.backtests import run_backtest_for
from app.db import get_pool

router = APIRouter(prefix="/v1/performance", tags=["performance"])


@router.post("/evaluate")
def evaluate(
    symbol: str = Query(default="XAUUSD"),
    interval: str = Query(default="1h"),
    strategy_id: str | None = Query(default=None),
    limit: int = Query(default=1500, ge=200, le=4000),
) -> dict:
    """Backtest one strategy (or all individual strategies) and store the runs."""
    symbol = symbol.upper()
    from strategies.registry import REGISTRY

    ids = [strategy_id] if strategy_id else list(REGISTRY)
    results: list[dict] = []
    for sid in ids:
        if sid not in REGISTRY:
            raise HTTPException(status_code=404, detail=f"unknown strategy {sid}")
        try:
            res = run_backtest_for(symbol, interval, sid, limit=limit)
        except HTTPException as exc:
            results.append({"strategy_id": sid, "error": exc.detail})
            continue
        results.append({
            "strategy_id": sid,
            "run_id": res["run_id"],
            "detections_found": res["detections_found"],
            "leakage_excluded": res["leakage_excluded"],
            "trades_total": res["trades_total"],
            "skipped_no_levels": res.get("skipped_no_levels", 0),
            "metrics": res["metrics"],
            "oos_metrics": res["oos_metrics"],
        })
    return {"symbol": symbol, "interval": interval, "results": results}


@router.get("/summary")
def summary(symbol: str = Query(default="XAUUSD"), interval: str = Query(default="1h")) -> dict:
    """Latest stored backtest run per strategy — the comparison table source."""
    symbol = symbol.upper()
    from strategies.registry import REGISTRY

    registry_ids = list(REGISTRY)
    with get_pool().connection() as conn:
        # only the live registry — deleted strategies' old runs must not ghost
        # into the comparison table (found: composite_sweep_mss_fvg_ob and
        # other removed strategies still ranking here weeks after deletion)
        cur = conn.execute(
            """
            SELECT DISTINCT ON (r.strategy_id)
                r.strategy_id, r.id AS run_id, r.data_start, r.data_end,
                r.metrics, r.oos_metrics, r.leakage_excluded, r.created_at
            FROM backtest_runs r
            WHERE r.symbol = %s AND r.interval = %s
              AND r.strategy_id = ANY(%s)
            ORDER BY r.strategy_id, r.created_at DESC
            """,
            (symbol, interval.lower(), registry_ids),
        )
        rows = cur.fetchall()
    return {
        "symbol": symbol,
        "interval": interval.lower(),
        "strategies": [
            {
                "strategy_id": r["strategy_id"],
                "run_id": r["run_id"],
                "data_start": r["data_start"].isoformat()[:10] if r["data_start"] else None,
                "data_end": r["data_end"].isoformat()[:10] if r["data_end"] else None,
                "metrics": r["metrics"],
                "oos_metrics": r["oos_metrics"],
                "leakage_excluded": r["leakage_excluded"],
                "created_at": r["created_at"].isoformat() if r["created_at"] else None,
            }
            for r in rows
        ],
    }


def run_walkforward(
    symbol: str,
    interval: str = "1h",
    folds: int = 4,
    warmup: int = 100,
    limit: int = 3000,
) -> dict:
    """Core walk-forward: K sequential out-of-sample folds with FIXED default
    params (nothing fitted on any fold) — every fold is honest OOS."""
    from app.marketdata import store as md_store
    from backtesting.engine import run_backtest
    from providers.base import CandleInterval
    from strategies.registry import REGISTRY

    with get_pool().connection() as conn:
        inst = md_store.get_instrument_by_symbol(conn, symbol)
        if inst is None:
            raise HTTPException(status_code=404, detail=f"unknown instrument {symbol}")
        rows = md_store.get_candles(conn, inst["id"], CandleInterval(interval), limit=limit)
        daily = md_store.get_candles(conn, inst["id"], CandleInterval.DAY_1, limit=400)
        hourly = md_store.get_candles(conn, inst["id"], CandleInterval.HOUR_1, limit=72)

    # drop Sunday feed artifacts so folds contain real trading bars only
    rows = [r for r in rows if r["market_ts"].weekday() != 6]
    if len(rows) < folds * 150:
        raise HTTPException(status_code=409, detail=f"need >= {folds * 150} candles, have {len(rows)}")

    fold_len = len(rows) // folds
    per_strategy: dict[str, list] = {}
    for sid in REGISTRY:
        fold_results = []
        for k in range(folds):
            start = k * fold_len
            end = (k + 1) * fold_len if k < folds - 1 else len(rows)
            fold = rows[max(0, start - warmup):end]
            if len(fold) < 120:
                continue
            res = run_backtest(
                symbol, interval, sid, rows=fold, daily=daily, hourly=hourly,
                costs={"spread": 0.35, "slippage": 0.05},
                max_wait_bars=40,
                oos_fraction=round(warmup / len(fold), 4) if len(fold) > warmup else 0.0,
            )
            if "error" in res:
                fold_results.append({"fold": k + 1, "error": res["error"]})
                continue
            fold_results.append({
                "fold": k + 1,
                "window": f"{rows[start]['market_ts'].date()} .. {rows[end - 1]['market_ts'].date()}",
                "oos_metrics": res["oos_metrics"],
            })
        oos_trades = sum((f.get("oos_metrics") or {}).get("closed_trades", 0) for f in fold_results if "oos_metrics" in f)
        wins = sum((f.get("oos_metrics") or {}).get("win_rate", 0) * (f.get("oos_metrics") or {}).get("closed_trades", 0) for f in fold_results if "oos_metrics" in f)
        per_strategy[sid] = {
            "folds": fold_results,
            "total_oos_trades": oos_trades,
            "aggregate_win_rate": round(wins / oos_trades, 3) if oos_trades else None,
        }
    return {"symbol": symbol, "interval": interval, "folds": folds, "strategies": per_strategy}


def persist_walkforward(result: dict) -> int:
    with get_pool().connection() as conn:
        cur = conn.execute(
            """
            INSERT INTO walkforward_runs (symbol, interval, folds, results)
            VALUES (%s, %s, %s, %s)
            RETURNING id
            """,
            (result["symbol"], result["interval"], result["folds"],
             json.dumps(result["strategies"])),
        )
        return int(cur.fetchone()["id"])


@router.post("/walkforward")
def walkforward(
    symbol: str = Query(default="XAUUSD"),
    interval: str = Query(default="1h"),
    folds: int = Query(default=4, ge=2, le=8),
    warmup: int = Query(default=100, ge=50, le=400),
    limit: int = Query(default=3000, ge=400, le=4000),
    persist: bool = Query(default=False),
) -> dict:
    result = run_walkforward(symbol.upper(), interval, folds, warmup, limit)
    if persist:
        result["run_id"] = persist_walkforward(result)
    return result


@router.get("/walkforward/history")
def walkforward_history(symbol: str = Query(default="XAUUSD"), limit: int = Query(default=10, ge=1, le=50)) -> dict:
    with get_pool().connection() as conn:
        rows = conn.execute(
            """
            SELECT id, interval, folds, results, created_at FROM walkforward_runs
            WHERE symbol = %s ORDER BY created_at DESC LIMIT %s
            """,
            (symbol.upper(), limit),
        ).fetchall()
    return {"count": len(rows), "runs": [
        {"id": r["id"], "interval": r["interval"], "folds": r["folds"],
         "results": r["results"], "created_at": r["created_at"].isoformat()} for r in rows
    ]}

