"""Nightly logical snapshots of the critical tables to a mounted volume.

The calibration ledger is the most valuable asset in the system and it lives
on one disk that sleeps. Pure-psycopg dumps (no pg_dump dependency in the
python images), gzipped JSON, keep the newest 7.
"""

from __future__ import annotations

import gzip
import json
import logging
import os
from datetime import UTC, datetime
from pathlib import Path

from app.db import get_pool

logger = logging.getLogger("snapshot")

BACKUP_DIR = Path(os.environ.get("BACKUP_DIR", "/backups"))
TABLES = (
    "prediction_audit",
    "daily_verdicts",
    "walkforward_runs",
    "regime_history",
    "watchdog_state",
    "economic_events",
    "news_articles",
    "macro_observations",
    "strategy_detections",
    "backtest_runs",
)
KEEP = 7


def snapshot() -> dict:
    target = Path(os.environ.get("BACKUP_DIR", str(BACKUP_DIR)))
    target.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M")
    out_path = target / f"aurex_snapshot_{stamp}.json.gz"
    data: dict = {}
    with get_pool().connection() as conn:
        for table in TABLES:
            rows = conn.execute(f"SELECT * FROM {table}").fetchall()
            data[table] = [
                {k: (str(v) if not isinstance(v, (int, float, bool, type(None))) else v)
                 for k, v in r.items()}
                for r in rows
            ]
    blob = json.dumps(data, default=str)
    with gzip.open(out_path, "wt") as f:
        f.write(blob)
    size_mb = out_path.stat().st_size / 1e6
    # rotation: keep newest KEEP
    old = sorted(target.glob("aurex_snapshot_*.json.gz"))[:-KEEP]
    removed = 0
    for f in old:
        f.unlink()
        removed += 1
    logger.info("snapshot written: %s (%.1f MB, %d old removed)", out_path.name, size_mb, removed)
    return {"file": str(out_path), "size_mb": round(size_mb, 2), "rotated": removed,
            "tables": len(data), "rows": sum(len(v) for v in data.values())}
