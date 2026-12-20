"""Remember the exact pre-upgrade multiplier only while double time is active."""

from alembic import op
from sqlalchemy import Column, Integer, text

revision = "0088_overtime_rate"
down_revision = "0087_overtime_month"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("overtime_entry", Column("original_multiplier_bps", Integer(), nullable=True))


def downgrade() -> None:
    if op.get_bind().scalar(
        text("SELECT 1 FROM overtime_entry WHERE original_multiplier_bps IS NOT NULL LIMIT 1")
    ):
        raise RuntimeError("Restore overridden overtime rates before downgrading.")
    op.drop_column("overtime_entry", "original_multiplier_bps")
