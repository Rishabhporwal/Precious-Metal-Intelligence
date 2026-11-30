"""Plan-level alert tracking: which levels already fired."""

from __future__ import annotations

from typing import Union

from alembic import op

revision: str = "0025_plan_alerts"
down_revision: Union[str, None] = "0024_audit_score"


def upgrade() -> None:
    op.execute("ALTER TABLE prediction_audit ADD COLUMN IF NOT EXISTS touches_notified TEXT")


def downgrade() -> None:
    op.execute("ALTER TABLE prediction_audit DROP COLUMN IF EXISTS touches_notified")
