"""Legacy imports inherit their audited source without rewriting consumption."""

from alembic import command
from sqlalchemy import create_engine, text

from app.persistence.migrate import alembic_config


def test_meter_provenance_follows_each_import_not_current_configuration(tmp_path):
    url = f"sqlite:///{tmp_path / 'legacy-energy.db'}"
    cfg = alembic_config(url)
    command.upgrade(cfg, "0080_classifier_origin")
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO household (id, name) VALUES (1, 'Synthetic')"))
        conn.execute(text("""
            INSERT INTO energy_config (household_id, meter_entity) VALUES (1, 'sensor.current')
        """))
        conn.execute(text("""
            INSERT INTO energy_reading (id, household_id, date, wh, source) VALUES
            (1, 1, '2026-11-26', 1200, 'ha_statistics'),
            (2, 1, '2026-11-27', 2300, 'ha_statistics'),
            (3, 1, '2026-11-28', 3400, 'ha_statistics'),
            (4, 1, '2026-11-29', 4500, 'manual')
        """))
        conn.execute(text("""
            INSERT INTO audit_event
                (id, household_id, actor, action, entity_type, entity_id, payload)
            VALUES
            (1, 1, 'owner', 'upsert', 'energy_config', 1, '{"meter_entity":"sensor.previous"}'),
            (2, 1, 'ha-service', 'upsert', 'energy_reading', 1,
                '{"date":"2026-11-26","source":"ha_statistics"}'),
            (3, 1, 'owner', 'upsert', 'energy_config', 1, '{"meter_entity":"sensor.current"}'),
            (4, 1, 'ha-service', 'upsert', 'energy_reading', 2,
                '{"date":"2026-11-27","source":"ha_statistics"}')
        """))
    command.upgrade(cfg, "0081_energy_meter_link")
    with engine.connect() as conn:
        config = conn.execute(text("SELECT meter_entity, auto_link FROM energy_config")).one()
        assert config == ("sensor.current", False)
        rows = conn.execute(text("SELECT wh, meter_entity FROM energy_reading ORDER BY id")).all()
        assert rows == [(1200, "sensor.previous"), (2300, "sensor.current"),
                        (3400, None), (4500, None)]
    engine.dispose()
