"""Running account balances (GitHub #571): one test per rule in the design.

A balance is the latest balance snapshot plus the counted transactions dated
after it, worked out when read. Snapshots are seeded straight into
``savings_balances`` here; the routes that record them for every balance type
come in a later pull request.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal

from sqlalchemy import delete, select

from app.db.session import SessionLocal
from app.models import Account, SavingsBalance, Transaction
from app.schemas.accounts import ACCOUNT_TYPES
from app.services import balance_service, fx_service, retention_service

# "£50, counting from 1 Dec" is stored as the balance at the end of 30 Nov.
START = date(2026, 11, 30)
DEC_1 = date(2026, 12, 1)


def _hdr(uid: str, name: str) -> dict[str, str]:
    return {"X-Remote-User-Id": uid, "X-Remote-User-Display-Name": name}


def _member(client, uid: str, name: str) -> int:
    client.get("/api/users/me", headers=_hdr(uid, name))
    uid_row = next(u["id"] for u in client.get("/api/users").json() if u["external_id"] == uid)
    client.patch(f"/api/users/{uid_row}", json={"role": "member", "status": "approved"})
    return uid_row


def _account(db, name="Wallet", account_type="cash", currency="GBP", **kw) -> int:
    account = Account(name=name, account_type=account_type, currency=currency, **kw)
    db.add(account)
    db.flush()
    return account.id


def _snap(db, account_id, on, balance, currency="GBP") -> None:
    db.add(SavingsBalance(account_id=account_id, as_of_date=on, balance=Decimal(balance), currency=currency))
    db.flush()  # ids follow entry order, which decides a shared date


def _txn(db, account_id, on, amount, *, currency="GBP", base_amount=None, **flags) -> Transaction:
    """A transaction in a GBP-based household. A foreign row without a
    ``base_amount`` has no rate yet (``needs_rate``)."""
    amt = Decimal(amount)
    if currency == "GBP":
        base = amt
    else:
        base = Decimal(base_amount) if base_amount is not None else None
    row = Transaction(
        account_id=account_id, transaction_date=on, description_raw="ROW", amount=amt,
        currency=currency, direction="debit" if amt < 0 else "credit",
        base_amount=base, needs_rate=base is None, **flags,
    )
    db.add(row)
    db.flush()
    return row


def _balance(client, account_id, headers=None) -> dict | None:
    accounts = client.get("/api/accounts", headers=headers).json()
    return next(a for a in accounts if a["id"] == account_id)["balance"]


def _amount(client, account_id, headers=None) -> Decimal:
    return Decimal(_balance(client, account_id, headers)["amount"])


def test_no_snapshot_gives_no_balance(client):
    with SessionLocal() as db:
        cash = _account(db)
        _txn(db, cash, DEC_1, "-4.50")
        db.commit()
    assert _balance(client, cash) is None  # "no balance yet", never £0


def test_only_v1_types_get_a_balance(client):
    with SessionLocal() as db:
        ids = {t: _account(db, name=t, account_type=t) for t in sorted(ACCOUNT_TYPES)}
        for aid in ids.values():
            _snap(db, aid, START, "100.00")
        db.commit()
    with_balance = {t for t, aid in ids.items() if _balance(client, aid) is not None}
    assert with_balance == {"current_account", "debit_card", "cash", "savings", "other"}


def test_same_day_purchase_counted(client):
    """#571: a purchase added on the day the starting balance counts from reduces
    it. A row dated the snapshot's own day is already inside that end-of-day figure."""
    with SessionLocal() as db:
        cash = _account(db)
        _snap(db, cash, START, "50.00")
        _txn(db, cash, START, "-9.99")
        _txn(db, cash, DEC_1, "-4.50")
        db.commit()
    bal = _balance(client, cash)
    assert Decimal(bal["amount"]) == Decimal("45.50")
    assert bal["as_of"] == "2026-12-01"
    assert bal["approximate"] is False
    assert bal["incomplete"] is False


def test_rows_on_or_before_the_latest_snapshot_do_not_count(client):
    """A later check wins over start + transactions and becomes the anchor, so rows
    before the start, or imported later but dated inside the checked span, leave
    today's balance alone."""
    with SessionLocal() as db:
        acct = _account(db, account_type="current_account")
        _snap(db, acct, date(2026, 10, 31), "1000.00")
        _snap(db, acct, START, "800.00")
        _txn(db, acct, date(2026, 10, 1), "-50.00")
        _txn(db, acct, date(2026, 11, 15), "-25.00")
        _txn(db, acct, date(2026, 12, 2), "-10.00")
        db.commit()
    assert _amount(client, acct) == Decimal("790.00")


def test_last_entered_snapshot_wins_on_a_shared_date(client):
    with SessionLocal() as db:
        cash = _account(db)
        _snap(db, cash, START, "100.00")
        _snap(db, cash, START, "80.00")  # entered last, so it is the anchor
        _snap(db, cash, date(2026, 11, 1), "500.00")  # entered later but for an earlier date
        _txn(db, cash, DEC_1, "-5.00")
        db.commit()
    assert _amount(client, cash) == Decimal("75.00")


def test_duplicates_and_rows_without_an_account_do_not_count(client):
    with SessionLocal() as db:
        cash = _account(db)
        _snap(db, cash, START, "50.00")
        _txn(db, cash, DEC_1, "-4.50")
        _txn(db, cash, DEC_1, "-4.50", is_duplicate=True)
        _txn(db, None, DEC_1, "-20.00")
        db.commit()
    assert _amount(client, cash) == Decimal("45.50")


def test_archived_rows_and_transfers_count(client):
    with SessionLocal() as db:
        cash = _account(db)
        _snap(db, cash, START, "50.00")
        _txn(db, cash, DEC_1, "-4.50", archived_at=datetime(2027, 1, 1))
        _txn(db, cash, date(2026, 12, 2), "100.00", is_transfer=True)
        db.commit()
    assert _amount(client, cash) == Decimal("145.50")


def test_deleting_a_transaction_applies_at_once(client):
    with SessionLocal() as db:
        cash = _account(db)
        _snap(db, cash, START, "50.00")
        txn_id = _txn(db, cash, DEC_1, "-4.50").id
        db.commit()
    assert _amount(client, cash) == Decimal("45.50")
    assert client.delete(f"/api/transactions/{txn_id}").status_code == 204
    assert _amount(client, cash) == Decimal("50.00")


def test_base_account_counts_foreign_rows_at_base_amount_and_flags_missing_rates(client):
    with SessionLocal() as db:
        cash = _account(db)
        _snap(db, cash, START, "50.00")
        _txn(db, cash, DEC_1, "-10.00", currency="EUR", base_amount="-8.50")
        db.commit()
    bal = _balance(client, cash)
    assert Decimal(bal["amount"]) == Decimal("41.50")
    assert bal["approximate"] is False
    assert bal["incomplete"] is False

    with SessionLocal() as db:
        _txn(db, cash, date(2026, 12, 2), "-5.00", currency="USD")  # no rate yet
        db.commit()
    bal = _balance(client, cash)
    assert Decimal(bal["amount"]) == Decimal("41.50")  # left out, not added 1:1
    assert bal["incomplete"] is True


def test_foreign_account_converts_other_rows_at_cached_rate_as_approximate(client):
    with SessionLocal() as db:
        fx_service.set_manual_rate(db, DEC_1, "GBP", "EUR", Decimal("0.85"))  # £0.85 per €1
        euro = _account(db, name="Euro cash", currency="EUR")
        _snap(db, euro, START, "100.00", currency="EUR")
        _txn(db, euro, DEC_1, "-5.00", currency="EUR")
        _txn(db, euro, DEC_1, "-8.50")  # GBP: €10.00 at the 1 Dec rate
        db.commit()
    bal = _balance(client, euro)
    assert Decimal(bal["amount"]) == Decimal("85.00")
    assert bal["approximate"] is True
    assert bal["incomplete"] is False

    with SessionLocal() as db:
        _txn(db, euro, date(2026, 12, 3), "-1.00")  # GBP, but no rate cached for 3 Dec
        db.commit()
    bal = _balance(client, euro)
    assert Decimal(bal["amount"]) == Decimal("85.00")
    assert bal["incomplete"] is True


def test_foreign_account_converts_a_third_currency_through_its_base_amount(client):
    """A USD row in a EUR account, with GBP as base: the cache holds GBP pairs, not
    USD to EUR, so the row's GBP base amount is converted into euros."""
    with SessionLocal() as db:
        fx_service.set_manual_rate(db, DEC_1, "GBP", "EUR", Decimal("0.85"))  # £0.85 per €1
        euro = _account(db, name="Euro cash", currency="EUR")
        _snap(db, euro, START, "100.00", currency="EUR")
        _txn(db, euro, DEC_1, "-12.00", currency="USD", base_amount="-8.50")  # €10.00 at the 1 Dec rate
        db.commit()
    bal = _balance(client, euro)
    assert Decimal(bal["amount"]) == Decimal("90.00")
    assert bal["approximate"] is True
    assert bal["incomplete"] is False

    with SessionLocal() as db:
        _txn(db, euro, DEC_1, "-3.00", currency="USD")  # no rate yet
        db.commit()
    bal = _balance(client, euro)
    assert Decimal(bal["amount"]) == Decimal("90.00")
    assert bal["incomplete"] is True


def test_snapshot_only_savings_balance_is_unchanged(client):
    aid = client.post("/api/savings/accounts", json={"name": "ISA"}).json()["id"]
    for as_of, amount in (("2026-10-31", "1000"), ("2026-11-30", "1200")):
        client.post(f"/api/savings/accounts/{aid}/balances", json={"as_of_date": as_of, "balance": amount})
    savings = client.get("/api/savings/summary").json()["accounts"][0]
    bal = _balance(client, aid)
    assert Decimal(bal["amount"]) == Decimal(savings["latest_balance"]) == Decimal("1200")
    assert bal["as_of"] == "2026-11-30"


def test_private_account_balance_hidden_from_other_members(client):
    client.get("/api/users/me")  # headerless: the local owner
    _member(client, "ha-alice", "Alice")
    bob = _member(client, "ha-bob", "Bob")
    with SessionLocal() as db:
        private = _account(db, name="Bob Cash", owner_user_id=bob, is_shared=False)
        _snap(db, private, START, "50.00")
        db.commit()
    alice_sees = {a["id"] for a in client.get("/api/accounts", headers=_hdr("ha-alice", "Alice")).json()}
    assert private not in alice_sees
    assert _amount(client, private, _hdr("ha-bob", "Bob")) == Decimal("50.00")


def test_savings_balances_hidden_from_a_member_blocked_from_savings(client):
    """A member the owner blocked from the Savings page (#108) doesn't get savings
    balances through Accounts either."""
    client.get("/api/users/me")  # headerless: the local owner
    alice = _member(client, "ha-alice", "Alice")
    client.patch(f"/api/users/{alice}", json={"blocked_nav_keys": ["savings"]})
    with SessionLocal() as db:
        pot = _account(db, name="Pot", account_type="savings")
        cash = _account(db)
        _snap(db, pot, START, "50.00")
        _snap(db, cash, START, "50.00")
        db.commit()
    hdr = _hdr("ha-alice", "Alice")
    assert _balance(client, pot, hdr) is None
    assert _amount(client, cash, hdr) == Decimal("50.00")
    assert _amount(client, pot) == Decimal("50.00")  # the owner is never blocked


def test_balance_on_a_past_date_starts_from_the_snapshot_on_or_before_it(db):
    acct = _account(db, account_type="current_account")
    _snap(db, acct, date(2026, 10, 31), "1000.00")
    _snap(db, acct, START, "800.00")
    _txn(db, acct, date(2026, 11, 10), "-30.00")
    _txn(db, acct, date(2026, 12, 10), "-20.00")
    db.commit()
    account = db.get(Account, acct)

    def on(day: date):
        return balance_service.balances(db, [account], on=day).get(acct)

    assert on(date(2026, 10, 30)) is None  # before the starting balance
    assert on(date(2026, 11, 10)).amount == Decimal("970.00")
    assert on(START).amount == Decimal("800.00")
    assert on(date(2026, 12, 9)).amount == Decimal("800.00")
    assert on(date(2026, 12, 31)).amount == Decimal("780.00")


def test_retention_purge_leaves_balances_identical(db):
    """A purge first writes a carried-forward snapshot wherever deleted rows count,
    so balances, and the difference on a check after the cutoff, read the same
    afterwards. Snapshots on or before the carry-forward lose their differences,
    because the transactions behind them are gone."""
    today = date.today()

    def ago(days: int) -> date:
        return today - timedelta(days=days)

    cash = _account(db)  # started before the cutoff, with rows on both sides of it
    _snap(db, cash, ago(500), "100.00")
    _txn(db, cash, ago(450), "-10.00")
    _txn(db, cash, ago(400), "-5.00", is_duplicate=True)
    _txn(db, cash, ago(30), "-20.00")
    checked = _account(db, name="Checked", account_type="current_account")  # a check after the cutoff
    _snap(db, checked, ago(500), "1000.00")
    _txn(db, checked, ago(450), "-50.00")
    _snap(db, checked, ago(100), "900.00")
    _txn(db, checked, ago(10), "-1.00")
    old = _account(db, name="Old", account_type="current_account")  # a check before the cutoff
    _snap(db, old, ago(600), "1000.00")
    _txn(db, old, ago(550), "-50.00")
    _snap(db, old, ago(500), "950.00")
    fresh = _account(db, name="Fresh")  # started after the cutoff
    _snap(db, fresh, ago(60), "5.00")
    _txn(db, fresh, ago(400), "-3.00")
    db.commit()
    accounts = list(db.scalars(select(Account)).all())

    def amounts() -> dict[int, Decimal]:
        return {aid: b.amount for aid, b in balance_service.balances(db, accounts).items()}

    def differences(account_id: int) -> dict[date, Decimal | None]:
        return {row.as_of_date: diff for row, diff in balance_service.snapshots(db, db.get(Account, account_id))}

    before = amounts()
    assert before == {
        cash: Decimal("70.00"), checked: Decimal("899.00"), old: Decimal("950.00"), fresh: Decimal("5.00"),
    }
    assert differences(checked)[ago(100)] == Decimal("-50.00")
    assert differences(old)[ago(500)] == Decimal("0.00")

    retention_service.save_policy(db, retention_service.validate_policy({"transactions": {"purge_after_days": 365}}))
    result = retention_service.run(db, actor="owner", purge_mode="all")
    assert result["counts"]["transactions"]["purged"] == 5

    assert amounts() == before
    assert differences(checked)[ago(100)] == Decimal("-50.00")
    carried = db.scalars(
        select(SavingsBalance).where(SavingsBalance.note == balance_service.CARRIED_FORWARD_NOTE)
    ).all()
    assert {c.account_id for c in carried} == {cash, checked, old}  # nothing of Fresh's counted
    for account_id in (cash, checked, old):
        cutoff = next(c.as_of_date for c in carried if c.account_id == account_id)
        assert all(diff is None for day, diff in differences(account_id).items() if day <= cutoff)


def test_purge_carries_forward_beside_a_users_balance_on_the_cutoff_day(db):
    """The carry-forward marks how far the purge went, so it is written even when
    the user entered balances for the cutoff day. Without it the earlier check
    would show a difference over months whose transactions are gone. The user's
    balance stays the anchor on that day whatever the ids, so keeping the one
    entered first still counts, and deleting it falls back to the transactions."""
    cutoff = date(2026, 1, 1)
    acct = _account(db, account_type="current_account")
    _snap(db, acct, date(2025, 1, 1), "1000.00")  # starting balance
    _txn(db, acct, date(2025, 3, 1), "-50.00")
    _snap(db, acct, date(2025, 6, 30), "950.00")  # a check that agrees
    _txn(db, acct, date(2025, 9, 1), "-20.00")
    _snap(db, acct, date(2025, 12, 31), "900.00")  # two checks on the cutoff day
    _snap(db, acct, date(2025, 12, 31), "910.00")
    _txn(db, acct, date(2026, 2, 1), "-5.00")
    db.commit()
    account = db.get(Account, acct)
    assert balance_service.balances(db, [account])[acct].amount == Decimal("905.00")

    assert balance_service.carry_forward(db, cutoff) == 1
    db.execute(delete(Transaction).where(Transaction.transaction_date < cutoff))
    db.commit()

    assert balance_service.balances(db, [account])[acct].amount == Decimal("905.00")
    listed = balance_service.snapshots(db, account)
    assert [(row.as_of_date, balance_service.is_carried_forward(row)) for row, _diff in listed] == [
        (date(2025, 1, 1), False),
        (date(2025, 6, 30), False),
        (date(2025, 12, 31), True),  # a user's balance comes after it on a shared date
        (date(2025, 12, 31), False),
        (date(2025, 12, 31), False),
    ]
    assert all(diff is None for _row, diff in listed)

    first_check = next(row for row, _diff in listed if row.balance == Decimal("900.00"))
    assert balance_service.keep_snapshot(db, first_check) == 1  # the carry-forward stays
    assert balance_service.balances(db, [account])[acct].amount == Decimal("895.00")

    # The carry-forward holds what the transactions made (950 - 20), not a copy of
    # a check, so deleting the check gives the balance it would have before the purge.
    balance_service.delete_snapshot(db, first_check)
    assert balance_service.balances(db, [account])[acct].amount == Decimal("925.00")
