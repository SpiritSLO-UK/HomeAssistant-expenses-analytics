"""Accounts management API — shared vs private (Stage 12-B2; #66/#82)."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.db.base import Base
from app.db.session import SessionLocal
from app.models import (
    Account,
    AccountValue,
    AuditLog,
    CurveFundingLink,
    Holding,
    Household,
    ReviewItem,
    SavingsBalance,
    SavingsGoal,
    Statement,
    Transaction,
    User,
)
from app.services import account_service, balance_service, review_service


def _hdr(uid: str, name: str | None = None) -> dict[str, str]:
    return {"X-Remote-User-Id": uid, "X-Remote-User-Display-Name": name or uid}


def _member(client, uid: str, name: str) -> int:
    client.get("/api/users/me", headers=_hdr(uid, name))
    uid_row = next(u["id"] for u in client.get("/api/users").json() if u["external_id"] == uid)
    client.patch(f"/api/users/{uid_row}", json={"role": "member", "status": "approved"})
    return uid_row


def _setup(client) -> dict:
    client.get("/api/users/me")  # local owner
    alice = _member(client, "ha-alice", "Alice")
    bob = _member(client, "ha-bob", "Bob")
    with SessionLocal() as db:
        shared = Account(name="Shared", account_type="current_account", currency="GBP")
        bobs = Account(name="Bobs Card", account_type="credit_card", currency="GBP")
        db.add_all([shared, bobs])
        db.flush()
        db.add(Transaction(account_id=bobs.id, transaction_date=date(2026, 5, 2),
                           description_raw="SECRET", amount=Decimal("-5.00"), currency="GBP",
                           direction="debit", base_amount=Decimal("-5.00"), fx_rate=Decimal("1")))
        ids = {"alice": alice, "bob": bob, "shared": shared.id, "bobs": bobs.id}
        db.commit()
    return ids


def _acct(client, headers, account_id: int) -> dict | None:
    rows = client.get("/api/accounts", headers=headers).json()
    return next((a for a in rows if a["id"] == account_id), None)


def test_owner_lists_all_accounts(client):
    ids = _setup(client)
    rows = client.get("/api/accounts").json()
    assert {a["id"] for a in rows} >= {ids["shared"], ids["bobs"]}
    assert all(a["owner_user_id"] is None for a in rows)  # unowned by default


def test_owner_assigns_owner_making_account_private(client):
    ids = _setup(client)
    r = client.patch(f"/api/accounts/{ids['bobs']}", json={"owner_user_id": ids["bob"], "is_shared": False})
    assert r.status_code == 200
    assert r.json()["is_private"] is True
    assert r.json()["owner_name"] == "Bob"
    # Alice no longer sees the account or its transactions; the owner still does.
    assert _acct(client, _hdr("ha-alice", "Alice"), ids["bobs"]) is None
    assert _acct(client, None, ids["bobs"]) is not None
    alice_txns = client.get("/api/transactions", headers=_hdr("ha-alice", "Alice")).json()["items"]
    assert all(t["description_raw"] != "SECRET" for t in alice_txns)


def test_member_can_toggle_is_shared_on_own_account(client):
    ids = _setup(client)
    client.patch(f"/api/accounts/{ids['bobs']}", json={"owner_user_id": ids["bob"], "is_shared": False})
    # Bob re-shares his own account → Alice can see it again.
    bob = _hdr("ha-bob", "Bob")
    assert client.patch(f"/api/accounts/{ids['bobs']}", json={"is_shared": True}, headers=bob).status_code == 200
    assert _acct(client, _hdr("ha-alice", "Alice"), ids["bobs"]) is not None


def test_member_cannot_change_ownership(client):
    ids = _setup(client)
    client.patch(f"/api/accounts/{ids['bobs']}", json={"owner_user_id": ids["bob"]})
    bob = _hdr("ha-bob", "Bob")
    r = client.patch(f"/api/accounts/{ids['bobs']}", json={"owner_user_id": ids["alice"]}, headers=bob)
    assert r.status_code == 403


def test_member_cannot_edit_unowned_account(client):
    ids = _setup(client)
    r = client.patch(f"/api/accounts/{ids['shared']}", json={"name": "Hijack"}, headers=_hdr("ha-alice", "Alice"))
    assert r.status_code == 403


def test_member_patch_others_private_404(client):
    ids = _setup(client)
    client.patch(f"/api/accounts/{ids['bobs']}", json={"owner_user_id": ids["bob"], "is_shared": False})
    r = client.patch(f"/api/accounts/{ids['bobs']}", json={"name": "x"}, headers=_hdr("ha-alice", "Alice"))
    assert r.status_code == 404


def test_patch_invalid_account_type(client):
    ids = _setup(client)
    r = client.patch(f"/api/accounts/{ids['shared']}", json={"account_type": "bogus"})
    assert r.status_code == 400


# --- create / delete / merge (manage accounts, #112) ---


def test_create_account(client):
    _setup(client)
    r = client.post("/api/accounts", json={"name": "Savings Pot", "account_type": "savings"})
    assert r.status_code == 200
    body = r.json()
    assert body["name"] == "Savings Pot"
    assert body["account_type"] == "savings"
    assert body["currency"] == "GBP"  # default base currency
    assert body["in_use"] is False
    assert _acct(client, None, body["id"]) is not None


def test_create_account_invalid_type(client):
    _setup(client)
    r = client.post("/api/accounts", json={"name": "X", "account_type": "bogus"})
    assert r.status_code == 400


def test_create_debit_card_account(client):
    # debit_card is the natural complement to credit_card (#173 follow-up).
    _setup(client)
    r = client.post("/api/accounts", json={"name": "Everyday Debit", "account_type": "debit_card"})
    assert r.status_code == 200
    assert r.json()["account_type"] == "debit_card"


def test_member_creates_own_private_account(client):
    ids = _setup(client)
    alice = _hdr("ha-alice", "Alice")
    r = client.post("/api/accounts", json={"name": "Alice Wallet", "account_type": "cash"}, headers=alice)
    assert r.status_code == 200
    # A non-admin's new account is owned by them (private) regardless of payload.
    assert r.json()["owner_user_id"] == ids["alice"]
    assert r.json()["is_private"] is True


def test_delete_empty_account(client):
    _setup(client)
    new_id = client.post("/api/accounts", json={"name": "Temp", "account_type": "other"}).json()["id"]
    r = client.delete(f"/api/accounts/{new_id}")
    assert r.status_code == 200
    assert r.json()["deleted"] is True
    assert _acct(client, None, new_id) is None


def test_delete_account_with_data_409(client):
    ids = _setup(client)  # 'bobs' has a transaction
    r = client.delete(f"/api/accounts/{ids['bobs']}")
    assert r.status_code == 409
    assert "merge" in r.json()["detail"].lower()
    assert _acct(client, None, ids["bobs"]) is not None  # still there


def test_member_cannot_delete_account(client):
    _setup(client)
    new_id = client.post("/api/accounts", json={"name": "Temp", "account_type": "other"}).json()["id"]
    r = client.delete(f"/api/accounts/{new_id}", headers=_hdr("ha-alice", "Alice"))
    assert r.status_code == 403  # owner-only


def test_merge_account_repoints_transactions(client):
    ids = _setup(client)  # 'bobs' has the SECRET transaction; 'shared' is empty
    r = client.post(f"/api/accounts/{ids['bobs']}/merge", json={"target_id": ids["shared"]})
    assert r.status_code == 200
    assert r.json()["id"] == ids["shared"]
    assert r.json()["in_use"] is True  # the transaction moved onto the target
    assert _acct(client, None, ids["bobs"]) is None  # source deleted
    with SessionLocal() as db:
        txn = db.query(Transaction).filter(Transaction.description_raw == "SECRET").one()
        assert txn.account_id == ids["shared"]


def test_merge_route_audits_the_real_caller_not_system(client):
    """The merge route must forward the authenticated owner as the audit actor,
    not fall back to the service default of ``"system"`` (#388 follow-up)."""
    ids = _setup(client)
    caller = client.get("/api/users/me").json()  # the local owner performing the merge
    r = client.post(f"/api/accounts/{ids['bobs']}/merge", json={"target_id": ids["shared"]})
    assert r.status_code == 200
    with SessionLocal() as db:
        row = db.scalars(select(AuditLog).where(AuditLog.action == "account.merge")).one()
    assert row.actor == caller["display_name"]
    assert row.actor != "system"


def test_merge_into_itself_400(client):
    ids = _setup(client)
    r = client.post(f"/api/accounts/{ids['shared']}/merge", json={"target_id": ids["shared"]})
    assert r.status_code == 400


def test_merge_unknown_account_404(client):
    ids = _setup(client)
    r = client.post(f"/api/accounts/{ids['shared']}/merge", json={"target_id": 999999})
    assert r.status_code == 404


# --- merge scope / audit / FK-coverage (SR-E10) ---


def _seed_all_refs(db, account_id: int, household_id: int) -> None:
    """Create exactly one row for every column that references ``accounts.id`` so a
    merge can be proven to re-point all of them."""
    elsewhere = Account(household_id=household_id, name="Elsewhere", account_type="cash", currency="GBP")
    db.add(elsewhere)
    db.flush()
    db.add_all([
        Transaction(account_id=account_id, transaction_date=date(2026, 5, 2),
                    description_raw="X", amount=Decimal("-5.00"), currency="GBP",
                    direction="debit", base_amount=Decimal("-5.00"), fx_rate=Decimal("1")),
        Transaction(account_id=elsewhere.id, transfer_account_id=account_id, is_transfer=True,
                    transaction_date=date(2026, 5, 2), description_raw="TRANSFER", amount=Decimal("-5.00"),
                    currency="GBP", direction="debit", base_amount=Decimal("-5.00"), fx_rate=Decimal("1")),
        Statement(account_id=account_id, source_type="manual_upload"),
        SavingsBalance(account_id=account_id, as_of_date=date(2026, 5, 2), balance=Decimal("100.00")),
        SavingsGoal(account_id=account_id, name="Goal", target_amount=Decimal("500.00"),
                    household_id=household_id),
        AccountValue(account_id=account_id, as_of_date=date(2026, 5, 2), value=Decimal("100.00")),
        Holding(account_id=account_id, symbol="VWRL", units=Decimal("1")),
        CurveFundingLink(account_id=account_id, label="Card 1006", household_id=household_id),
    ])
    db.flush()


def _count_refs_for(db, account_id: int) -> dict[str, int]:
    return {
        label: (db.scalar(select(func.count()).select_from(model).where(col == account_id)) or 0)
        for label, model, col in account_service._ACCOUNT_REFS
    }


def test_merge_repoints_every_referencing_table(db):
    """A normal same-scope merge re-points a row in EVERY account-FK table, not just
    the six that were hand-listed before."""
    hh = Household(name="H")
    db.add(hh)
    db.flush()
    source = Account(household_id=hh.id, name="Src", account_type="current_account", currency="GBP")
    target = Account(household_id=hh.id, name="Dst", account_type="current_account", currency="GBP")
    db.add_all([source, target])
    db.flush()
    _seed_all_refs(db, source.id, hh.id)
    db.commit()
    src_id, dst_id = source.id, target.id

    result = account_service.merge_account(db, src_id, dst_id, actor="tester")

    assert result is not None and result.id == dst_id
    assert db.get(Account, src_id) is None  # source deleted
    # Every referencing table now points at the target and none at the source.
    assert all(v == 0 for v in _count_refs_for(db, src_id).values())
    moved = _count_refs_for(db, dst_id)
    assert all(v == 1 for v in moved.values()), moved
    assert set(moved) == {label for label, _m, _c in account_service._ACCOUNT_REFS}


def test_merge_is_audited(db):
    hh = Household(name="H")
    db.add(hh)
    db.flush()
    source = Account(household_id=hh.id, name="Src", account_type="current_account", currency="GBP")
    target = Account(household_id=hh.id, name="Dst", account_type="current_account", currency="GBP")
    db.add_all([source, target])
    db.flush()
    _seed_all_refs(db, source.id, hh.id)
    db.commit()
    src_id, dst_id = source.id, target.id

    account_service.merge_account(db, src_id, dst_id, actor="tester")

    row = db.scalars(select(AuditLog).where(AuditLog.action == "account.merge")).one()
    assert row.actor == "tester"
    assert row.entity_id == dst_id
    details = json.loads(row.details_json)
    assert details["source_id"] == src_id and details["target_id"] == dst_id
    assert details["repointed"]["transactions"] == 1
    assert details["repointed"]["curve_funding_links"] == 1


def test_merge_across_households_refused(db):
    h1 = Household(name="One")
    h2 = Household(name="Two")
    db.add_all([h1, h2])
    db.flush()
    source = Account(household_id=h1.id, name="Src", account_type="current_account", currency="GBP")
    target = Account(household_id=h2.id, name="Dst", account_type="current_account", currency="GBP")
    db.add_all([source, target])
    db.commit()
    with pytest.raises(ValueError, match="across households"):
        account_service.merge_account(db, source.id, target.id)
    # Refused before any mutation: source still present, no audit row.
    assert db.get(Account, source.id) is not None
    assert db.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action == "account.merge")) == 0


def test_merge_private_into_shared_refused_then_allowed(db):
    hh = Household(name="H")
    db.add(hh)
    db.flush()
    owner = User(household_id=hh.id, display_name="Owner", role="member")
    db.add(owner)
    db.flush()
    source = Account(household_id=hh.id, name="Private", account_type="current_account",
                     currency="GBP", owner_user_id=owner.id, is_shared=False)
    target = Account(household_id=hh.id, name="Shared", account_type="current_account",
                     currency="GBP", is_shared=True)
    db.add_all([source, target])
    db.flush()
    _seed_all_refs(db, source.id, hh.id)
    db.commit()
    src_id, dst_id = source.id, target.id

    with pytest.raises(ValueError, match="private"):
        account_service.merge_account(db, src_id, dst_id)
    assert db.get(Account, src_id) is not None  # not merged

    # Explicit opt-in performs the merge.
    result = account_service.merge_account(db, src_id, dst_id, actor="tester", allow_cross_scope=True)
    assert result is not None and result.id == dst_id
    assert db.get(Account, src_id) is None


def test_account_refs_cover_all_fks():
    """Fails if a new foreign key to ``accounts.id`` is added without extending
    ``_ACCOUNT_REFS`` — otherwise a merge would orphan or CASCADE-drop those rows.
    Compares (table, column) pairs, so a second account column on a table that is
    already listed (``transactions.transfer_account_id``) can't pass unnoticed."""
    covered = {(model.__tablename__, col.key) for _label, model, col in account_service._ACCOUNT_REFS}
    referencing = {
        (table.name, fk.parent.name)
        for table in Base.metadata.tables.values()
        for fk in table.foreign_keys
        if fk.column.table.name == "accounts" and fk.column.name == "id"
    }
    missing = referencing - covered
    assert not missing, f"account FKs missing from _ACCOUNT_REFS: {missing}"


# --- transfers between own accounts and same-date review items (#571) ---


def _transfer(account_id: int, into: int | None, amount: str = "-100.00") -> Transaction:
    return Transaction(account_id=account_id, transfer_account_id=into, is_transfer=True,
                       transaction_date=date(2026, 12, 3), description_raw="ATM", amount=Decimal(amount),
                       currency="GBP", direction="debit", base_amount=Decimal(amount), fx_rate=Decimal("1"))


def _open_items(db, account_id: int) -> set[str]:
    return set(db.scalars(select(ReviewItem.reason).where(
        ReviewItem.item_type == "account", ReviewItem.item_id == account_id, ReviewItem.status == "open",
    )))


def test_merge_repoints_transfer_targets_and_clears_transfers_into_their_own_account(db):
    src = Account(name="Src", account_type="cash", currency="GBP")
    dst = Account(name="Dst", account_type="cash", currency="GBP")
    other = Account(name="Current", account_type="current_account", currency="GBP")
    db.add_all([src, dst, other])
    db.flush()
    rows = [_transfer(other.id, src.id), _transfer(dst.id, src.id), _transfer(src.id, dst.id)]
    db.add_all(rows)
    db.commit()
    src_id, dst_id, ids = src.id, dst.id, [r.id for r in rows]

    account_service.merge_account(db, src_id, dst_id, actor="tester")

    db.expire_all()
    into_src, dst_to_src, src_to_dst = (db.get(Transaction, i) for i in ids)
    assert into_src.transfer_account_id == dst_id  # re-pointed, not nulled by ON DELETE SET NULL
    for row in (dst_to_src, src_to_dst):  # now inside one account: the target goes, the flag stays
        assert (row.account_id, row.transfer_account_id, row.is_transfer) == (dst_id, None, True)


def test_an_account_that_only_receives_transfers_is_in_use_and_not_deleted_as_empty(client):
    _setup(client)
    cash = client.post("/api/accounts", json={"name": "Cash", "account_type": "cash"}).json()["id"]
    current = client.post("/api/accounts", json={"name": "Current", "account_type": "current_account"}).json()["id"]
    with SessionLocal() as db:
        db.add(_transfer(current, cash))
        db.commit()
    assert _acct(client, None, cash)["in_use"] is True
    r = client.delete(f"/api/accounts/{cash}")
    assert r.status_code == 409
    assert "transfers in" in r.json()["detail"]
    with SessionLocal() as db:
        link = db.scalar(select(Transaction.transfer_account_id).where(Transaction.description_raw == "ATM"))
    assert link == cash  # ON DELETE SET NULL never ran


def test_merge_moves_same_date_review_items_to_the_target(db):
    src = Account(name="Src", account_type="cash", currency="GBP")
    dst = Account(name="Dst", account_type="cash", currency="GBP")
    db.add_all([src, dst])
    db.commit()
    src_id, dst_id = src.id, dst.id
    nov_30, dec_31 = date(2026, 11, 30), date(2026, 12, 31)
    balance_service.record_snapshot(db, src, as_of=nov_30, balance=Decimal("10"))
    balance_service.record_snapshot(db, src, as_of=nov_30, balance=Decimal("12"))  # files an item on Src
    balance_service.record_snapshot(db, src, as_of=dec_31, balance=Decimal("20"))
    balance_service.record_snapshot(db, dst, as_of=dec_31, balance=Decimal("25"))  # one each: no item yet
    assert _open_items(db, src_id) == {"same_date_balances:2026-11-30"}

    account_service.merge_account(db, src_id, dst_id, actor="tester")

    assert _open_items(db, src_id) == set()
    assert _open_items(db, dst_id) == {"same_date_balances:2026-11-30", "same_date_balances:2026-12-31"}
    # Keeping one of the moved pair finds and resolves the item on the target.
    kept = db.scalars(select(SavingsBalance).where(
        SavingsBalance.account_id == dst_id, SavingsBalance.as_of_date == nov_30,
    )).first()
    balance_service.keep_snapshot(db, kept)
    assert _open_items(db, dst_id) == {"same_date_balances:2026-12-31"}


def test_delete_account_resolves_its_open_review_items(db):
    """Deleting a snapshot resolves its item, but an item re-opened from the Review
    Queue afterwards could outlive its (now empty) account."""
    acct = Account(name="Empty", account_type="cash", currency="GBP")
    db.add(acct)
    db.commit()
    acct_id = acct.id
    review_service.add(db, item_type="account", item_id=acct_id, reason="same_date_balances:2026-11-30")
    db.commit()

    account_service.delete_account(db, acct_id)

    assert _open_items(db, acct_id) == set()
