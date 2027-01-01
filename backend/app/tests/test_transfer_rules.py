"""The ``mark_transfer`` rule's optional account (GitHub #571), so "ATM"
withdrawals land in Cash. The account is a plain id in the rule's action value,
not a foreign key, so an account merge re-points it, a delete clears it, and the
portable config export writes it as the account's name."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from sqlalchemy import delete, select

from app.db.session import SessionLocal
from app.models import Account, Rule, Transaction
from app.services import account_service, backup_service, rule_service


def _hdr(uid: str, name: str) -> dict[str, str]:
    return {"X-Remote-User-Id": uid, "X-Remote-User-Display-Name": name}


def _member(client, uid: str, name: str) -> int:
    client.get("/api/users/me", headers=_hdr(uid, name))
    uid_row = next(u["id"] for u in client.get("/api/users").json() if u["external_id"] == uid)
    client.patch(f"/api/users/{uid_row}", json={"role": "member", "status": "approved"})
    return uid_row


def _account(db, name, account_type="current_account", **kw) -> int:
    account = Account(name=name, account_type=account_type, currency="GBP", **kw)
    db.add(account)
    db.flush()
    return account.id


def _rule(db, target: int | str | None, name="ATM to cash") -> Rule:
    rule = Rule(
        name=name, condition_type="description_contains", condition_value="ATM",
        action_type="mark_transfer", action_value=None if target is None else str(target),
    )
    db.add(rule)
    db.flush()
    return rule


def _txn(db, account_id, description="ATM WITHDRAWAL", amount="-100.00", **kw) -> Transaction:
    row = Transaction(
        account_id=account_id, transaction_date=date(2026, 12, 3), description_raw=description,
        amount=Decimal(amount), currency="GBP", direction="debit", base_amount=Decimal(amount), **kw,
    )
    db.add(row)
    db.flush()
    return row


def test_a_rule_sends_matching_withdrawals_into_its_account(db):
    current, cash = _account(db, "Current"), _account(db, "Cash", "cash")
    _rule(db, cash)
    txn = _txn(db, current)

    rule_service.apply_rules(db, txn)
    assert txn.is_transfer is True
    assert txn.transfer_account_id == cash


def test_a_rule_never_targets_the_rows_own_account_or_an_unusable_one(db):
    current, cash = _account(db, "Current"), _account(db, "Cash", "cash")
    card = _account(db, "Card", "credit_card")
    _rule(db, cash)
    in_cash = _txn(db, cash)
    rule_service.apply_rules(db, in_cash)
    assert in_cash.is_transfer is True  # still marked, just with no target
    assert in_cash.transfer_account_id is None

    for target in (card, 99999, "cash"):  # no balance, gone, not an id
        db.execute(delete(Rule))
        _rule(db, target)
        txn = _txn(db, current)
        rule_service.apply_rules(db, txn)
        assert (txn.is_transfer, txn.transfer_account_id) == (True, None)


def test_a_rule_leaves_a_target_chosen_by_hand(db):
    current, cash = _account(db, "Current"), _account(db, "Cash", "cash")
    savings = _account(db, "Pot", "savings")
    _rule(db, cash)
    txn = _txn(db, current, is_transfer=True, transfer_account_id=savings)

    rule_service.apply_rules(db, txn)
    assert txn.transfer_account_id == savings


def test_a_private_accounts_rows_only_go_into_the_same_owners_private_account(client):
    # Rules run on everyone's imports: a household rule into household Cash must
    # not move that balance with a member's private withdrawals.
    client.get("/api/users/me")
    _member(client, "ha-bob", "Bob")
    bob_id = next(u["id"] for u in client.get("/api/users").json() if u["external_id"] == "ha-bob")
    with SessionLocal() as db:
        household_cash = _account(db, "Cash", "cash")
        bobs_current = _account(db, "Bob current", owner_user_id=bob_id)
        bobs_wallet = _account(db, "Bob wallet", "cash", owner_user_id=bob_id)
        bobs_pot = _account(db, "Bob shared pot", "savings", owner_user_id=bob_id, is_shared=True)
        household_current = _account(db, "Joint current")
        for target, source, expected in (
            (household_cash, household_current, household_cash),
            (household_cash, bobs_current, None),  # private into household
            (bobs_pot, bobs_current, None),  # private into the same owner's shared account
            (bobs_wallet, bobs_current, bobs_wallet),  # private into the same owner's private one
        ):
            db.execute(delete(Rule))
            _rule(db, target)
            txn = _txn(db, source)
            rule_service.apply_rules(db, txn)
            assert (txn.is_transfer, txn.transfer_account_id) == (True, expected)


def test_rule_routes_only_take_a_visible_balance_account_as_the_target(client):
    client.get("/api/users/me")  # headerless: the local owner
    _member(client, "ha-bob", "Bob")
    bob = _hdr("ha-bob", "Bob")
    private = client.post("/api/accounts", json={"name": "Bob's wallet", "account_type": "cash"}, headers=bob)
    cash = client.post("/api/accounts", json={"name": "Cash", "account_type": "cash"}).json()["id"]
    card = client.post("/api/accounts", json={"name": "Card", "account_type": "credit_card"}).json()["id"]
    _member(client, "ha-alice", "Alice")
    alice = _hdr("ha-alice", "Alice")

    def create(value, headers=None):
        body = {"condition_type": "description_contains", "condition_value": "ATM",
                "action_type": "mark_transfer", "action_value": value}
        return client.post("/api/rules", json=body, headers=headers)

    assert create(str(card)).status_code == 400
    assert create("99999").status_code == 400
    assert create(f"0{cash}").status_code == 400  # not as merge and delete compare ids
    assert create("²").status_code == 400
    assert create(str(private.json()["id"]), headers=alice).status_code == 400  # private to Bob
    assert create(None).status_code == 201  # the account is optional
    rule = create(str(cash))
    assert rule.status_code == 201
    assert rule.json()["action_value"] == str(cash)

    rule_id = rule.json()["id"]
    assert client.patch(f"/api/rules/{rule_id}", json={"action_value": str(card)}).status_code == 400

    # Toggling or reordering doesn't re-check a target the caller can't see, or
    # one that has stopped tracking a balance since.
    assert client.patch(f"/api/accounts/{cash}", json={"account_type": "credit_card"}).status_code == 200
    assert client.patch(f"/api/rules/{rule_id}", json={"enabled": False}, headers=alice).status_code == 200
    assert client.patch(f"/api/rules/{rule_id}", json={"priority": 7}).status_code == 200
    assert client.patch(f"/api/rules/{rule_id}", json={"action_value": None}).status_code == 200


def test_merging_accounts_repoints_a_rules_target(db):
    old_cash, new_cash = _account(db, "Old cash", "cash"), _account(db, "Cash", "cash")
    other = _rule(db, new_cash, name="Other")
    rule = _rule(db, old_cash)
    db.commit()

    account_service.merge_account(db, old_cash, new_cash)
    db.refresh(rule)
    db.refresh(other)
    assert rule.action_value == str(new_cash)
    assert other.action_value == str(new_cash)


def test_merging_into_an_account_without_a_balance_clears_a_rules_target(db):
    cash, card = _account(db, "Cash", "cash"), _account(db, "Card", "credit_card")
    rule = _rule(db, cash)
    db.commit()

    account_service.merge_account(db, cash, card)
    db.refresh(rule)
    assert rule.action_value is None


def test_deleting_an_account_clears_a_rules_target(db):
    cash = _account(db, "Cash", "cash")
    rule = _rule(db, cash)
    db.commit()

    assert account_service.delete_account(db, cash) is not None
    db.refresh(rule)
    assert (rule.action_type, rule.action_value) == ("mark_transfer", None)


def test_config_export_writes_the_target_as_a_name_and_import_maps_it_back_or_drops_it(db):
    cash = _account(db, "Cash", "cash")
    _rule(db, cash, name="ATM to cash")
    _rule(db, None, name="Transfers")
    db.commit()

    export = backup_service.export_config(db)
    rules = {r["name"]: r for r in export["rules"]}
    assert rules["ATM to cash"]["action_value"] == "Cash"
    assert rules["Transfers"]["action_value"] is None

    def reimport() -> dict[str, str | None]:
        for rule in db.scalars(select(Rule)).all():
            db.delete(rule)
        db.commit()
        result = backup_service.import_config(db, export)
        assert result["rules_added"] == 2 and result["skipped_rule_names"] == []
        return {r.name: r.action_value for r in db.scalars(select(Rule)).all()}

    # Another install: "Cash" has a different id there.
    db.delete(db.get(Account, cash))
    db.flush()
    _account(db, "Savings", "savings")
    new_cash = _account(db, "Cash", "cash")
    db.commit()
    assert reimport() == {"ATM to cash": str(new_cash), "Transfers": None}

    # Two accounts called "Cash": the target is dropped rather than guessed.
    _account(db, "Cash", "current_account")
    db.commit()
    assert reimport() == {"ATM to cash": None, "Transfers": None}

    # No account called "Cash" that tracks a balance: dropped too.
    for account in db.scalars(select(Account).where(Account.name == "Cash")).all():
        account.account_type = "credit_card"
    db.commit()
    assert reimport() == {"ATM to cash": None, "Transfers": None}
