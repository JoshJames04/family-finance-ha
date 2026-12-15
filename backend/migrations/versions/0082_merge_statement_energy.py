"""Join statement identity and energy meter migration branches."""

revision: str = "0082_merge_statement_energy"
down_revision: tuple[str, str] = ("0076_statement_bank_identity", "0081_energy_meter_link")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
