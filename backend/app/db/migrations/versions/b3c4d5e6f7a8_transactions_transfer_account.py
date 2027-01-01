"""transactions.transfer_account_id (transfers between own accounts, GitHub #571)

A nullable foreign key to the other account in a transfer, such as Cash for an
ATM withdrawal, so a running balance can count the opposite amount there. NULL
for every existing row, so no backfill. A downgrade loses only transfer targets.

Plain ALTER TABLE rather than a batch rebuild: SQLite accepts an inline
REFERENCES on ADD COLUMN when the default is NULL, and DROP COLUMN removes it
again. A rebuild would drop and recreate ``transactions`` with foreign keys on,
which cascades into its child tables (splits, tags, receipt matches).

Revision ID: b3c4d5e6f7a8
Revises: a1c2e3d4f5b6
Create Date: 2027-01-01 12:00:00.000000
"""
from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'b3c4d5e6f7a8'
down_revision: str | None = 'a1c2e3d4f5b6'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE transactions ADD COLUMN transfer_account_id INTEGER "
        "REFERENCES accounts (id) ON DELETE SET NULL"
    )
    op.create_index('ix_transactions_transfer_account_id', 'transactions', ['transfer_account_id'])


def downgrade() -> None:
    op.drop_index('ix_transactions_transfer_account_id', table_name='transactions')
    op.drop_column('transactions', 'transfer_account_id')
