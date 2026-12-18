"""Keep an explicit payroll month separate from the overtime work date."""

from alembic import op
from sqlalchemy import Column, Date, text

revision = "0087_overtime_month"
down_revision = "0086_truelayer"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("overtime_entry", Column("deferred_to", Date(), nullable=True))


def downgrade() -> None:
    if op.get_bind().scalar(
        text("SELECT 1 FROM overtime_entry WHERE deferred_to IS NOT NULL LIMIT 1")
    ):
        raise RuntimeError("Cannot discard deferred overtime. Restore a pre-upgrade backup.")
    op.drop_column("overtime_entry", "deferred_to")
