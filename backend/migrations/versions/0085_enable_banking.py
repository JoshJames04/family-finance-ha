"""Extend ledger provenance for the UK account information connector."""
from alembic import op
from sqlalchemy import text

revision = "0085_enable_banking"
down_revision = "0084_scenario_options"
branch_labels = None
depends_on = None

_PREVIOUS = "'manual','starling','excel_import','file_import','system','manual_verification'"


def _sources(values: str) -> None:
    with op.batch_alter_table("transaction") as batch:
        batch.drop_constraint("ck_transaction_source", type_="check")
        batch.create_check_constraint("ck_transaction_source", f"source IN ({values})")


def upgrade() -> None:
    _sources(_PREVIOUS + ",'enable_banking'")


def downgrade() -> None:
    # Never drop history or leave enums the older version cannot read.
    used = op.get_bind().scalar(text("""
        SELECT EXISTS (SELECT 1 FROM bank_connection WHERE provider = 'enable_banking')
            OR EXISTS (SELECT 1 FROM "transaction" WHERE source = 'enable_banking')
            OR EXISTS (SELECT 1 FROM sync_cursor WHERE source = 'enable_banking')
            OR EXISTS (SELECT 1 FROM sync_run WHERE source = 'enable_banking')
    """))
    if used:
        raise RuntimeError("Bank history requires this version. Restore a pre-upgrade backup.")
    _sources(_PREVIOUS)
