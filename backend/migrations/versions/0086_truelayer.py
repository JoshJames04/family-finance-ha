"""Extend ledger provenance for the TrueLayer UK bank and card feeds."""

from alembic import op
from sqlalchemy import Column, String, text

revision = "0086_truelayer"
down_revision = "0085_enable_banking"
branch_labels = None
depends_on = None

_PREVIOUS = (
    "'manual','starling','excel_import','file_import','system',"
    "'manual_verification','enable_banking'"
)


def _sources(values: str) -> None:
    with op.batch_alter_table("transaction") as batch:
        batch.drop_constraint("ck_transaction_source", type_="check")
        batch.create_check_constraint("ck_transaction_source", f"source IN ({values})")


def upgrade() -> None:
    op.add_column("bank_connection", Column("bank_route", String(128), nullable=True))
    _sources(_PREVIOUS + ",'truelayer'")


def downgrade() -> None:
    # Never drop history or leave enums the older version cannot read.
    used = op.get_bind().scalar(
        text("""
        SELECT EXISTS (SELECT 1 FROM bank_connection WHERE provider = 'truelayer')
            OR EXISTS (SELECT 1 FROM "transaction" WHERE source = 'truelayer')
            OR EXISTS (SELECT 1 FROM sync_cursor WHERE source = 'truelayer')
            OR EXISTS (SELECT 1 FROM sync_run WHERE source = 'truelayer')
    """)
    )
    if used:
        raise RuntimeError("Bank history requires this version. Restore a pre-upgrade backup.")
    _sources(_PREVIOUS)
    with op.batch_alter_table("bank_connection") as batch:
        batch.drop_column("bank_route")
