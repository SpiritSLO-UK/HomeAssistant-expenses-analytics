"""Transfers between own accounts (GitHub #571).

A transfer row counts on its own account and the opposite amount counts on its
target (``transfer_account_id``). There is no mirror row, so deleting or editing
the original is all it takes. Reports already leave transfers out of spending.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import select

from app.db.session import SessionLocal
from app.models import Account, SavingsBalance, Transaction
from app.services import balance_service, fx_service, retention_service

START = date(2026, 11, 30)  # starting balances count from 1 Dec
DEC_3 = date(2026, 12, 3)


def _hdr(uid: str, name: str) -> dict[str, str]:
    return {"X-Remote-User-Id": uid, "X-Remote-User-Display-Name": name}


def _member(client, uid: str, name: str) -> int:
    client.get("/api/users/me", headers=_hdr(uid, name))
    uid_row = next(u["id"] for u in client.get("/api/users").json() if u["external_id"] == uid)
    client.patch(f"/api/users/{uid_row}", json={"role": "member", "status": "approved"})
    return uid_row


def _account(
    db, name, account_type="current_account", currency="GBP", start="100.00", started=START, **kw
) -> int:
    """An account with a starting balance."""
    account = Account(name=name, account_type=account_type, currency=currency, **kw)
    db.add(account)
    db.flush()
    db.add(SavingsBalance(account_id=account.id, as_of_date=started, balance=Decimal(start), currency=currency))
    db.flush()
    return account.id


def _txn(db, account_id, amount, description="ROW", on=DEC_3, **kw) -> int:
    row = Transaction(
        account_id=account_id, transaction_date=on, description_raw=description, amount=Decimal(amount),
        currency="GBP", direction="debit" if Decimal(amount) < 0 else "credit", base_amount=Decimal(amount), **kw,
    )
    db.add(row)
    db.flush()
    return row.id


def _balance(client, account_id, headers=None) -> dict:
    accounts = client.get("/api/accounts", headers=headers).json()
    return next(a for a in accounts if a["id"] == account_id)["balance"]


def _amount(client, account_id, headers=None) -> Decimal:
    return Decimal(_balance(client, account_id, headers)["amount"])


def _spend(client) -> Decimal:
    summary = client.get("/api/dashboard/summary", params={"month": "2026-12-01"}).json()
    return Decimal(summary["spend_this_month"])


def _atm(client) -> tuple[int, int, int]:
    """A current account (£500) and a wallet (£20); £30 of groceries, then a £100
    ATM withdrawal marked as a transfer into the wallet."""
    with SessionLocal() as db:
        current = _account(db, "Current", start="500.00")
        cash = _account(db, "Cash", "cash", start="20.00")
        _txn(db, current, "-30.00", "GROCERIES", on=date(2026, 12, 2))
        db.commit()
    spend_before = _spend(client)
    with SessionLocal() as db:
        atm = _txn(db, current, "-100.00", "ATM")
        db.commit()
    r = client.patch(f"/api/transactions/{atm}", json={"transfer_account_id": cash})
    assert r.status_code == 200
    assert (r.json()["is_transfer"], r.json()["transfer_account_id"]) == (True, cash)
    assert _spend(client) == spend_before == Decimal("30.00")  # spending is unchanged
    return current, cash, atm


def test_atm_withdrawal_moves_money_into_cash_and_leaves_spending_unchanged(client):
    current, cash, _atm_id = _atm(client)
    assert _amount(client, current) == Decimal("370.00")
    assert _amount(client, cash) == Decimal("120.00")
    assert _balance(client, cash)["as_of"] == "2026-12-03"


def test_deleting_the_original_reverts_both_balances(client):
    current, cash, atm = _atm(client)
    assert client.delete(f"/api/transactions/{atm}").status_code == 204
    assert _amount(client, current) == Decimal("470.00")
    assert _amount(client, cash) == Decimal("20.00")


def test_unmarking_the_transfer_clears_its_target(client):
    current, cash, atm = _atm(client)
    r = client.patch(f"/api/transactions/{atm}", json={"is_transfer": False})
    assert (r.json()["is_transfer"], r.json()["transfer_account_id"]) == (False, None)
    assert _amount(client, current) == Decimal("370.00")  # still spent from the current account
    assert _amount(client, cash) == Decimal("20.00")


def test_clearing_the_target_keeps_the_transfer(client):
    """Both sides imported from two banks: leave the target empty, because both real
    rows already move the balances."""
    _current, cash, atm = _atm(client)
    r = client.patch(f"/api/transactions/{atm}", json={"transfer_account_id": None})
    assert (r.json()["is_transfer"], r.json()["transfer_account_id"]) == (True, None)
    assert _amount(client, cash) == Decimal("20.00")


def test_transfer_target_must_be_another_visible_balance_account(client):
    client.get("/api/users/me")  # headerless: the local owner
    _member(client, "ha-alice", "Alice")
    bob = _member(client, "ha-bob", "Bob")
    with SessionLocal() as db:
        current = _account(db, "Current")
        card = _account(db, "Card", "credit_card")
        bobs_cash = _account(db, "Bob Cash", "cash", owner_user_id=bob, is_shared=False)
        cash = _account(db, "Cash", "cash")
        atm = _txn(db, current, "-100.00", "ATM")
        db.commit()
    alice = _hdr("ha-alice", "Alice")

    def patch(body, headers=None):
        return client.patch(f"/api/transactions/{atm}", json=body, headers=headers)

    assert patch({"transfer_account_id": current}).status_code == 400  # its own account
    assert patch({"transfer_account_id": card}).status_code == 400  # no running balance
    assert patch({"transfer_account_id": 999999}).status_code == 400
    assert patch({"transfer_account_id": bobs_cash}, alice).status_code == 400  # private to Bob
    assert patch({"transfer_account_id": cash, "is_transfer": False}).status_code == 400
    with SessionLocal() as db:
        row = db.get(Transaction, atm)
        assert (row.is_transfer, row.transfer_account_id) == (False, None)  # nothing applied
    assert patch({"transfer_account_id": bobs_cash}).status_code == 200  # the owner sees every account


def test_cross_currency_transfer_converts_into_the_target_currency(client):
    with SessionLocal() as db:
        fx_service.set_manual_rate(db, DEC_3, "GBP", "EUR", Decimal("0.85"))  # £0.85 per €1
        current = _account(db, "Current", start="500.00")
        euros = _account(db, "Euro cash", "cash", currency="EUR", start="0.00")
        atm = _txn(db, current, "-85.00", "ATM")
        db.commit()
    client.patch(f"/api/transactions/{atm}", json={"transfer_account_id": euros})
    bal = _balance(client, euros)
    assert Decimal(bal["amount"]) == Decimal("100.00")
    assert bal["approximate"] is True
    assert _amount(client, current) == Decimal("415.00")


def test_transfer_from_a_private_account_counts_on_a_shared_target(client):
    client.get("/api/users/me")  # headerless: the local owner
    alice = _member(client, "ha-alice", "Alice")
    _member(client, "ha-bob", "Bob")
    with SessionLocal() as db:
        private = _account(db, "Alice Current", owner_user_id=alice, is_shared=False)
        cash = _account(db, "Cash", "cash", start="20.00")
        _txn(db, private, "-100.00", "ATM", is_transfer=True, transfer_account_id=cash)
        db.commit()
    bob = _hdr("ha-bob", "Bob")
    assert _amount(client, cash, bob) == Decimal("120.00")
    assert client.get("/api/transactions", headers=bob).json()["total"] == 0  # the row itself stays private


def test_retention_purge_leaves_a_transfer_target_balance_identical(db):
    today = date.today()
    started = today - timedelta(days=500)  # well before the purge cutoff
    current = _account(db, "Current", start="500.00", started=started)
    cash = _account(db, "Cash", "cash", start="20.00", started=started)
    _txn(db, current, "-100.00", "ATM", on=today - timedelta(days=400), is_transfer=True, transfer_account_id=cash)
    _txn(db, current, "-5.00", on=today - timedelta(days=10))
    db.commit()
    accounts = list(db.scalars(select(Account)).all())
    before = {aid: b.amount for aid, b in balance_service.balances(db, accounts).items()}
    assert before == {current: Decimal("395.00"), cash: Decimal("120.00")}

    retention_service.save_policy(db, retention_service.validate_policy({"transactions": {"purge_after_days": 365}}))
    retention_service.run(db, actor="owner", purge_mode="all")

    assert db.scalar(select(Transaction).where(Transaction.description_raw == "ATM")) is None  # purged
    assert {aid: b.amount for aid, b in balance_service.balances(db, accounts).items()} == before
