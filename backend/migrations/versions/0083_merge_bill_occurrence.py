"""Join the bill occurrence and statement/energy migration branches."""

revision: str = "0083_merge_bill_occurrence"
down_revision: tuple[str, str] = ("0077_bill_occurrence_origin", "0082_merge_statement_energy")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
