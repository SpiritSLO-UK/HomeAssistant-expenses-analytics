"""Home Assistant "Account balances" sensors (GitHub #571): one per account with a
balance that isn't private, off until turned on, because the publish selection
otherwise turns every new group on."""

from __future__ import annotations

import json

from app.db.session import SessionLocal
from app.services import mqtt_service, settings_service


class FakeClient:
    """Records publishes instead of touching a broker."""

    def __init__(self) -> None:
        self.published: list[tuple[str, str, bool]] = []

    def publish(self, topic: str, payload: str, retain: bool = False) -> None:
        self.published.append((topic, payload, retain))

    def disconnect(self) -> None:
        pass


def _hdr(uid: str, name: str) -> dict[str, str]:
    return {"X-Remote-User-Id": uid, "X-Remote-User-Display-Name": name}


def _member(client, uid: str, name: str) -> None:
    client.get("/api/users/me", headers=_hdr(uid, name))
    uid_row = next(u["id"] for u in client.get("/api/users").json() if u["external_id"] == uid)
    client.patch(f"/api/users/{uid_row}", json={"role": "member", "status": "approved"})


def _account(client, name, account_type="cash", balance: str | None = "50.00", headers=None) -> int:
    r = client.post("/api/accounts", json={"name": name, "account_type": account_type}, headers=headers)
    account_id = r.json()["id"]
    if balance is not None:
        body = {"as_of_date": "2026-11-30", "balance": balance}
        assert client.post(f"/api/accounts/{account_id}/balances", json=body, headers=headers).status_code == 201
    return account_id


def _select(client, disabled_groups: list[str]) -> dict:
    """Save the selection as the Settings page does: the groups left unticked."""
    body = {"disabled_groups": disabled_groups, "disabled_sensors": []}
    r = client.put("/api/mqtt/sensors", json=body)
    assert r.status_code == 200
    return r.json()


def test_balance_sensors_are_off_by_default_and_publish_once_turned_on(client):
    client.get("/api/users/me")  # headerless: the local owner, a settings manager
    cash = _account(client, "Wallet")
    key = f"balance_{cash}"

    body = client.get("/api/mqtt/sensors").json()
    group = next(g for g in body["groups"] if g["key"] == "balances")
    assert group["disabled"] is True
    assert next(s for s in body["sensors"] if s["key"] == key)["enabled"] is False
    assert all(g["disabled"] is False for g in body["groups"] if g["key"] != "balances")
    assert key not in client.get("/api/mqtt/preview").json()["state"]

    _select(client, [])  # ticking the group
    preview = client.get("/api/mqtt/preview").json()
    assert preview["state"][key] == "50.00"
    config = next(d["config"] for d in preview["discovery"] if d["config"]["unique_id"] == f"finance_{key}")
    assert config["name"] == "Finance Balance Wallet"
    assert (config["unit_of_measurement"], config["device_class"]) == ("GBP", "monetary")

    _select(client, ["counts"])  # another group's toggle leaves it on
    assert key in client.get("/api/mqtt/preview").json()["state"]
    _select(client, ["balances"])
    assert key not in client.get("/api/mqtt/preview").json()["state"]


def test_a_selection_saved_before_the_group_existed_leaves_it_off(client):
    cash = _account(client, "Wallet")
    with SessionLocal() as db:
        settings_service.set_value(
            db, settings_service.MQTT_PUBLISH_SELECTION, json.dumps({"groups": ["counts"], "sensors": []})
        )
        db.commit()
        assert f"balance_{cash}" not in mqtt_service.build_state(db)
        assert "spend_this_month" in mqtt_service.build_state(db)


def test_balance_sensors_never_publish_private_accounts(client, monkeypatch):
    client.get("/api/users/me")
    _member(client, "ha-bob", "Bob")
    bob = _hdr("ha-bob", "Bob")
    household = _account(client, "Household cash")
    private = _account(client, "Bob's wallet", headers=bob)  # a member's new account is private
    shared = _account(client, "Bob's shared pot", account_type="savings", headers=bob)
    assert client.patch(f"/api/accounts/{shared}", json={"is_shared": True}, headers=bob).status_code == 200
    _account(client, "Card", account_type="credit_card", balance=None)  # no balance to publish
    _account(client, "Empty cash", balance=None)
    _select(client, [])

    body = client.get("/api/mqtt/sensors").json()
    assert {s["key"] for s in body["sensors"] if s["group"] == "balances"} == {
        f"balance_{household}", f"balance_{shared}",
    }
    assert "Bob's wallet" not in json.dumps(body)

    monkeypatch.setattr(mqtt_service.settings, "mqtt_enabled", True)
    fake = FakeClient()
    with SessionLocal() as db:
        assert mqtt_service.status(db)["sensor_count"] == len(mqtt_service._sensors(db))
        mqtt_service.publish_all(db, connect=lambda: fake)
    published = {topic: payload for topic, payload, _retain in fake.published}
    assert published["homeassistant/finance/state/" + f"balance_{household}"] == "50.00"
    assert published["homeassistant/finance/state/" + f"balance_{shared}"] == "50.00"
    # The private account's topics only ever get the empty payload that clears them.
    private_topics = {
        f"homeassistant/sensor/finance/finance_balance_{private}/config",
        f"homeassistant/finance/state/balance_{private}",
    }
    sent = [(t, p) for t, p, _r in fake.published if t in private_topics]
    assert {t for t, _p in sent} == private_topics
    assert all(p == "" for _t, p in sent)
    assert "Bob's wallet" not in json.dumps(fake.published)
