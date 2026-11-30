"""Walk-forward run persistence (scheduled, regime-spanning)."""

from __future__ import annotations

from typing import Union

from alembic import op

revision: str = "0027_walkforward_runs"
down_revision: Union[str, None] = "0026_regime"


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS walkforward_runs (
            id BIGSERIAL PRIMARY KEY,
            symbol VARCHAR(16) NOT NULL,
            interval VARCHAR(8) NOT NULL,
            folds INT NOT NULL,
            results JSONB NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute("CREATE INDEX IF NOT EXISTS ix_wf_symbol ON walkforward_runs (symbol, created_at DESC)")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS walkforward_runs")
