"""Identify local classifier suggestions so later passes may refresh them."""

import sqlalchemy as sa
from alembic import op

revision: str = "0080_classifier_origin"
down_revision: str = "0079_alternate_contribution_evidence"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("transaction", sa.Column(
        "classifier_suggestion", sa.Boolean(), nullable=False, server_default=sa.text("0")))


def downgrade() -> None:
    op.drop_column("transaction", "classifier_suggestion")
