"""Watchdog state: transition-only staleness alerts."""

from __future__ import annotations

from typing import Union

from alembic import op

revision: str = "0028_watchdog_state"
down_revision: Union[str, None] = "0027_walkforward_runs"


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS watchdog_state (
            key TEXT PRIMARY KEY,
            alerted_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS watchdog_state")
