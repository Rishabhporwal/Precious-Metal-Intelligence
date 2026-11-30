"""Regime engine persistence: history + per-plan regime tags."""

from __future__ import annotations

from typing import Union

from alembic import op

revision: str = "0026_regime"
down_revision: Union[str, None] = "0025_plan_alerts"


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS regime_history (
            id BIGSERIAL PRIMARY KEY,
            computed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            tag TEXT NOT NULL,
            components JSONB
        )
        """
    )
    op.execute("ALTER TABLE prediction_audit ADD COLUMN IF NOT EXISTS regime_tag TEXT")
    op.execute("ALTER TABLE prediction_audit ADD COLUMN IF NOT EXISTS flip_alerted BOOLEAN NOT NULL DEFAULT false")
    op.execute("CREATE INDEX IF NOT EXISTS ix_rh_ts ON regime_history (computed_at DESC)")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS regime_history")
    op.execute("ALTER TABLE prediction_audit DROP COLUMN IF EXISTS flip_alerted")
    op.execute("ALTER TABLE prediction_audit DROP COLUMN IF EXISTS regime_tag")
