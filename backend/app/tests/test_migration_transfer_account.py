"""The ``transactions.transfer_account_id`` migration (GitHub #571), up and down.

Builds a database file through the real migration chain to the revision before,
adds accounts, a transaction and its splits, then upgrades, downgrades and
upgrades again. Foreign keys are on, as in the app, so a table rebuild that
cascaded into the child tables would show up here as lost splits.
"""

from __future__ import annotations

from alembic import command
from sqlalchemy import create_engine, event, inspect, text

from app.db.migrations_runner import _alembic_config

REVISION = "b3c4d5e6f7a8"
PREVIOUS = "a1c2e3d4f5b6"


def _engine(path):
    engine = create_engine(f"sqlite:///{path}")

    @event.listens_for(engine, "connect")
    def _foreign_keys_on(dbapi_connection, _record):
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    return engine


def _migrate(engine, step, revision: str) -> None:
    """Run an Alembic command on this engine, as ``migrations_runner`` does."""
    config = _alembic_config()
    with engine.connect() as connection:
        config.attributes["connection"] = connection
        step(config, revision)


def _columns(engine) -> set[str]:
    return {c["name"] for c in inspect(engine).get_columns("transactions")}


def test_transfer_account_migration_up_and_down(tmp_path):
    engine = _engine(tmp_path / "upgrade.db")
    _migrate(engine, command.upgrade, PREVIOUS)
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO accounts (id, name, account_type, currency, is_shared, is_active) "
            "VALUES (1, 'Current', 'current_account', 'GBP', 0, 1), (2, 'Cash', 'cash', 'GBP', 0, 1)"
        ))
        conn.execute(text(
            "INSERT INTO transactions (id, account_id, transaction_date, description_raw, amount, currency, "
            "direction, is_split, is_transfer, is_income, is_duplicate, needs_review) "
            "VALUES (10, 1, '2026-12-03', 'ATM', -100, 'GBP', 'debit', 1, 1, 0, 0, 0)"
        ))
        conn.execute(text("INSERT INTO transaction_splits (transaction_id, amount) VALUES (10, -60), (10, -40)"))
    assert "transfer_account_id" not in _columns(engine)

    _migrate(engine, command.upgrade, REVISION)
    assert "transfer_account_id" in _columns(engine)
    assert "ix_transactions_transfer_account_id" in {i["name"] for i in inspect(engine).get_indexes("transactions")}
    with engine.begin() as conn:
        # PRAGMA foreign_key_list rows: (id, seq, table, from, to, on_update, on_delete, match)
        fks = {row[3]: row for row in conn.execute(text("PRAGMA foreign_key_list(transactions)"))}
        assert fks["transfer_account_id"][2] == "accounts"
        assert fks["transfer_account_id"][6] == "SET NULL"
        assert conn.execute(text("SELECT transfer_account_id FROM transactions")).scalar_one() is None
        conn.execute(text("UPDATE transactions SET transfer_account_id = 2 WHERE id = 10"))
        # Deleting the target clears the link and keeps the row.
        conn.execute(text("DELETE FROM accounts WHERE id = 2"))
        assert conn.execute(text("SELECT transfer_account_id FROM transactions WHERE id = 10")).scalar_one() is None
        conn.execute(text("INSERT INTO accounts (id, name, account_type, currency, is_shared, is_active) "
                          "VALUES (2, 'Cash', 'cash', 'GBP', 0, 1)"))
        conn.execute(text("UPDATE transactions SET transfer_account_id = 2 WHERE id = 10"))

    _migrate(engine, command.downgrade, PREVIOUS)
    assert "transfer_account_id" not in _columns(engine)
    with engine.begin() as conn:
        # Only the transfer target is lost: the row, its splits and the FK checks survive.
        assert conn.execute(text("SELECT account_id, amount FROM transactions")).one() == (1, -100)
        assert conn.execute(text("SELECT count(*) FROM transaction_splits")).scalar_one() == 2
        assert conn.execute(text("PRAGMA foreign_key_check")).all() == []

    _migrate(engine, command.upgrade, REVISION)
    assert "transfer_account_id" in _columns(engine)
    engine.dispose()
