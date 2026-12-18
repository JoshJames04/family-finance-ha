"""Optional what-if settings. Existing one-off changes stay intact."""
import sqlalchemy as sa
from alembic import op

revision = "0084_scenario_options"
down_revision = "0083_merge_bill_occurrence"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("scenario_op", sa.Column("options", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.execute("DELETE FROM scenario_op WHERE options IS NOT NULL AND options != 'null'")
    op.drop_column("scenario_op", "options")
