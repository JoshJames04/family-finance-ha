"""Persist meter preferences and imported reading provenance."""

import sqlalchemy as sa
from alembic import op

revision = "0081_energy_meter_link"
down_revision = "0080_classifier_origin"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("energy_config", sa.Column(
        "auto_link", sa.Boolean(), nullable=False, server_default=sa.text("1")))
    op.execute("UPDATE energy_config SET auto_link = 0 WHERE meter_entity IS NOT NULL")
    op.add_column("energy_config", sa.Column("discovery_status", sa.String(30)))
    op.add_column("energy_reading", sa.Column("meter_entity", sa.String(200)))


def downgrade() -> None:
    op.drop_column("energy_reading", "meter_entity")
    op.drop_column("energy_config", "discovery_status")
    op.drop_column("energy_config", "auto_link")
