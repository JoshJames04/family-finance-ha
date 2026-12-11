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
    # A household may have changed meters. Use the configuration recorded at
    # the import, and leave readings without audit evidence protected.
    op.execute("""
        UPDATE energy_reading AS reading
        SET meter_entity = (
            SELECT json_extract(
                CASE WHEN json_valid(config_event.payload) THEN config_event.payload END,
                '$.meter_entity'
            )
            FROM audit_event AS config_event
            WHERE config_event.household_id = reading.household_id
              AND config_event.entity_type = 'energy_config'
              AND config_event.action = 'upsert'
              AND config_event.id < (
                  SELECT max(import_event.id)
                  FROM audit_event AS import_event
                  WHERE import_event.household_id = reading.household_id
                    AND import_event.entity_type = 'energy_reading'
                    AND import_event.action = 'upsert'
                    AND import_event.entity_id = reading.id
                    AND json_extract(
                        CASE WHEN json_valid(import_event.payload) THEN import_event.payload END,
                        '$.date'
                    ) = reading.date
              )
            ORDER BY config_event.id DESC
            LIMIT 1
        )
        WHERE reading.source = 'ha_statistics'
    """)


def downgrade() -> None:
    op.drop_column("energy_reading", "meter_entity")
    op.drop_column("energy_config", "discovery_status")
    op.drop_column("energy_config", "auto_link")
