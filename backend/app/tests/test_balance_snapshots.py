"""Balance snapshot routes (GitHub #571): ``/accounts/{id}/balances`` for every
account type that tracks a balance, the unexplained difference on a check, and the
Review Queue item for two balances on one date."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from app.db.session import SessionLocal
from app.models import SavingsBalance, Transaction
from app.services import balance_service


def _hdr(uid: str, name: str) -> dict[str, str]:
    return {"X-Remote-User-Id": uid, "X-Remote-User-Display-Name": name}


def _member(client, uid: str, name: str) -> int:
    client.get("/api/users/me", headers=_hdr(uid, name))
    uid_row = next(u["id"] for u in client.get("/api/users").json() if u["external_id"] == uid)
    client.patch(f"/api/users/{uid_row}", json={"role": "member", "status": "approved"})
    return uid_row


def _account(client, account_type="cash", headers=None) -> int:
    r = client.post("/api/accounts", json={"name": f"My {account_type}", "account_type": account_type}, headers=headers)
    assert r.status_code == 200
    return r.json()["id"]


def _record(client, account_id, as_of, balance, headers=None):
    return client.post(
        f"/api/accounts/{account_id}/balances", json={"as_of_date": as_of, "balance": balance}, headers=headers
    )


def _txn(account_id, on, amount) -> None:
    amt = Decimal(amount)
    with SessionLocal() as db:
        db.add(Transaction(
            account_id=account_id, transaction_date=on, description_raw="ROW", amount=amt, currency="GBP",
            direction="debit" if amt < 0 else "credit", base_amount=amt,
        ))
        db.commit()


def _balance(client, account_id) -> Decimal:
    account = next(a for a in client.get("/api/accounts").json() if a["id"] == account_id)
    return Decimal(account["balance"]["amount"])


def _open_items(client, account_id) -> list[dict]:
    items = client.get("/api/review", params={"status": "open", "item_type": "account"}).json()
    return [i for i in items if i["item_id"] == account_id]


def test_types_without_a_balance_are_rejected(client):
    for account_type in ("credit_card", "loan", "mortgage", "investment", "pension"):
        aid = _account(client, account_type)
        assert _record(client, aid, "2026-11-30", "50.00").status_code == 400
        assert client.get(f"/api/accounts/{aid}/balances").status_code == 400
    for account_type in ("current_account", "debit_card", "cash", "savings", "other"):
        assert _record(client, _account(client, account_type), "2026-11-30", "50.00").status_code == 201


def test_hidden_and_unknown_accounts_404(client):
    client.get("/api/users/me")  # headerless: the local owner
    _member(client, "ha-alice", "Alice")
    _member(client, "ha-bob", "Bob")
    bob = _hdr("ha-bob", "Bob")
    private = _account(client, headers=bob)  # a member's new account is private to them
    snap_id = _record(client, private, "2026-11-30", "50.00", headers=bob).json()["id"]

    alice = _hdr("ha-alice", "Alice")
    assert client.get(f"/api/accounts/{private}/balances", headers=alice).status_code == 404
    assert _record(client, private, "2026-12-01", "1.00", headers=alice).status_code == 404
    assert client.delete(f"/api/accounts/{private}/balances/{snap_id}", headers=alice).status_code == 404
    assert client.post(f"/api/accounts/{private}/balances/{snap_id}/keep", headers=alice).status_code == 404
    assert client.get("/api/accounts/99999/balances").status_code == 404

    # A snapshot id only resolves under its own account.
    other = _account(client)
    assert client.delete(f"/api/accounts/{other}/balances/{snap_id}").status_code == 404
    assert len(client.get(f"/api/accounts/{private}/balances", headers=bob).json()) == 1


def test_savings_snapshots_404_for_a_member_blocked_from_savings(client):
    client.get("/api/users/me")  # headerless: the local owner
    alice = _member(client, "ha-alice", "Alice")
    client.patch(f"/api/users/{alice}", json={"blocked_nav_keys": ["savings"]})
    pot, cash = _account(client, "savings"), _account(client, "cash")
    hdr = _hdr("ha-alice", "Alice")
    assert client.get(f"/api/accounts/{pot}/balances", headers=hdr).status_code == 404
    assert _record(client, pot, "2026-11-30", "50.00", headers=hdr).status_code == 404
    assert _record(client, cash, "2026-11-30", "50.00", headers=hdr).status_code == 201


def test_delete_falls_back_to_the_previous_anchor(client):
    aid = _account(client, "current_account")
    _record(client, aid, "2026-10-31", "1000.00")
    check = _record(client, aid, "2026-11-30", "800.00").json()["id"]
    _txn(aid, date(2026, 11, 10), "-30.00")
    _txn(aid, date(2026, 12, 2), "-10.00")
    assert _balance(client, aid) == Decimal("790.00")

    assert client.delete(f"/api/accounts/{aid}/balances/{check}").status_code == 200
    assert _balance(client, aid) == Decimal("960.00")  # start + both transactions


def test_difference_on_a_check_clears_once_the_missing_transaction_is_added(client):
    aid = _account(client, "current_account")
    start = _record(client, aid, "2026-10-31", "100.00").json()
    check = _record(client, aid, "2026-11-30", "70.00").json()
    assert start["difference"] is None  # the starting balance has nothing to differ from
    assert Decimal(check["difference"]) == Decimal("-30.00")

    _txn(aid, date(2026, 11, 10), "-20.00")
    _txn(aid, date(2026, 11, 20), "-10.00")
    listed = client.get(f"/api/accounts/{aid}/balances").json()
    assert [s["as_of_date"] for s in listed] == ["2026-10-31", "2026-11-30"]
    assert Decimal(listed[1]["difference"]) == Decimal("0.00")
    assert _balance(client, aid) == Decimal("70.00")  # the check wins either way


def test_second_balance_on_a_date_files_one_review_item_without_amounts(client):
    aid = _account(client)
    _record(client, aid, "2026-11-30", "123.45")
    assert _open_items(client, aid) == []
    _record(client, aid, "2026-11-30", "678.90")
    _record(client, aid, "2026-11-30", "246.80")
    _record(client, aid, "2026-12-01", "135.79")  # a different date: no pair

    items = _open_items(client, aid)
    assert len(items) == 1
    text = f"{items[0]['reason']} {items[0]['suggested_action']}"
    assert "30 Nov 2026" in text
    for amount in ("123", "678", "246", "135"):
        assert amount not in text
    assert _balance(client, aid) == Decimal("135.79")


def test_keeping_one_deletes_the_other_and_resolves_the_item(client):
    aid = _account(client)
    first = _record(client, aid, "2026-11-30", "123.45").json()["id"]
    _record(client, aid, "2026-11-30", "678.90")
    assert _balance(client, aid) == Decimal("678.90")  # the one entered last counts meanwhile

    r = client.post(f"/api/accounts/{aid}/balances/{first}/keep")
    assert r.status_code == 200
    assert r.json() == {"kept": first, "deleted": 1}
    assert [s["id"] for s in client.get(f"/api/accounts/{aid}/balances").json()] == [first]
    assert _balance(client, aid) == Decimal("123.45")
    assert _open_items(client, aid) == []


def test_deleting_one_by_hand_resolves_the_item(client):
    aid = _account(client)
    _record(client, aid, "2026-11-30", "123.45")
    second = _record(client, aid, "2026-11-30", "678.90").json()["id"]
    assert len(_open_items(client, aid)) == 1

    assert client.delete(f"/api/accounts/{aid}/balances/{second}").status_code == 200
    assert _open_items(client, aid) == []
    assert _balance(client, aid) == Decimal("123.45")


def _carry_forward(account_id, on, balance) -> int:
    """A snapshot as a retention purge writes it."""
    with SessionLocal() as db:
        row = SavingsBalance(
            account_id=account_id, as_of_date=on, balance=Decimal(balance), currency="GBP",
            note=balance_service.CARRIED_FORWARD_NOTE,
        )
        db.add(row)
        db.commit()
        return row.id


def test_a_carry_forward_cant_be_deleted_or_kept(client):
    aid = _account(client, "current_account")
    _record(client, aid, "2026-10-31", "100.00")
    carried = _carry_forward(aid, date(2026, 11, 30), "80.00")

    for r in (
        client.delete(f"/api/accounts/{aid}/balances/{carried}"),
        client.post(f"/api/accounts/{aid}/balances/{carried}/keep"),
    ):
        assert r.status_code == 409
    listed = client.get(f"/api/accounts/{aid}/balances").json()
    assert [(s["id"], s["carried_forward"]) for s in listed][-1] == (carried, True)
    assert listed[0]["carried_forward"] is False
    assert _balance(client, aid) == Decimal("80.00")


def test_a_check_on_a_carry_forwards_date_counts_instead_of_it_and_files_no_item(client):
    aid = _account(client, "current_account")
    _record(client, aid, "2026-10-31", "100.00")
    carried = _carry_forward(aid, date(2026, 11, 30), "80.00")
    check = _record(client, aid, "2026-11-30", "75.00").json()
    assert check["difference"] is None  # the transactions behind it were purged
    assert _open_items(client, aid) == []
    assert _balance(client, aid) == Decimal("75.00")

    # A second check on that date is a real pair: it files the item, and keeping
    # the first deletes only the other check.
    _record(client, aid, "2026-11-30", "70.00")
    assert len(_open_items(client, aid)) == 1
    assert client.post(f"/api/accounts/{aid}/balances/{check['id']}/keep").json()["deleted"] == 1
    assert _open_items(client, aid) == []
    assert [s["id"] for s in client.get(f"/api/accounts/{aid}/balances").json()][1:] == [carried, check["id"]]
    assert _balance(client, aid) == Decimal("75.00")

    # Deleting the check leaves the carry-forward as the anchor.
    assert client.delete(f"/api/accounts/{aid}/balances/{check['id']}").status_code == 200
    assert _balance(client, aid) == Decimal("80.00")


def test_the_carry_forward_note_is_refused(client):
    reserved = balance_service.CARRIED_FORWARD_NOTE
    cash, pot = _account(client, "cash"), _account(client, "savings")
    body = {"as_of_date": "2026-11-30", "balance": "50.00", "note": reserved}
    assert client.post(f"/api/accounts/{cash}/balances", json=body).status_code == 422
    assert client.post(f"/api/savings/accounts/{pot}/balances", json=body).status_code == 422
    adjust = {"amount": "5.00", "direction": "deposit", "note": reserved}
    assert client.post(f"/api/savings/accounts/{pot}/adjust", json=adjust).status_code == 422
    assert client.get(f"/api/accounts/{cash}/balances").json() == []
    ok = client.post(f"/api/accounts/{cash}/balances", json={**body, "note": "Counted the wallet"})
    assert ok.status_code == 201


def test_accounts_list_shows_the_difference_on_the_latest_check(client):
    aid = _account(client, "current_account")

    def difference():
        account = next(a for a in client.get("/api/accounts").json() if a["id"] == aid)
        return account["balance"]["difference"]

    _record(client, aid, "2026-10-31", "100.00")
    assert difference() is None  # a starting balance has nothing to differ from
    _record(client, aid, "2026-11-30", "70.00")
    assert Decimal(difference()) == Decimal("-30.00")
    _txn(aid, date(2026, 11, 10), "-30.00")
    assert Decimal(difference()) == Decimal("0.00")
    _carry_forward(aid, date(2026, 11, 30), "70.00")
    assert difference() is None  # the transactions behind it may have been purged
