"""Prediction audit calibration: store the verdict score with each plan so
score buckets can be calibrated against realized outcomes."""

from __future__ import annotations

from typing import Union

from alembic import op

revision: str = "0024_audit_score"
down_revision: Union[str, None] = "0023_crypto_flow"


def upgrade() -> None:
    op.execute("ALTER TABLE prediction_audit ADD COLUMN IF NOT EXISTS verdict_score NUMERIC(8,2)")
    op.execute(
        """
        UPDATE prediction_audit pa
        SET verdict_score = v.score
        FROM daily_verdicts v
        WHERE pa.verdict_id = v.id AND pa.verdict_score IS NULL AND v.score IS NOT NULL
        """
    )


def downgrade() -> None:
    op.execute("ALTER TABLE prediction_audit DROP COLUMN IF EXISTS verdict_score")
