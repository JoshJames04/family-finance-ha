"""Keep existing overtime pay unchanged until an employer opts in."""

from alembic import op
from sqlalchemy import Column, String, text

revision = "0089_overtime_rounding"
down_revision = "0088_overtime_rate"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "employment",
        Column("overtime_rounding", String(16), server_default="per_entry", nullable=False),
    )


def downgrade() -> None:
    if op.get_bind().scalar(
        text("SELECT 1 FROM employment WHERE overtime_rounding != 'per_entry' LIMIT 1")
    ):
        raise RuntimeError("Restore per-entry overtime rounding before downgrading.")
    op.drop_column("employment", "overtime_rounding")
