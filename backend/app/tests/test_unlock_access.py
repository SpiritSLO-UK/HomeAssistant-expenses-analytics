"""Access checks before the database passphrase verifier runs."""

from datetime import datetime, timedelta
from unittest.mock import Mock

import pytest

from app.config import settings
from app.db import session as dbsession
from app.services import security_service

_UNLOCK = "/api/security/unlock"
_BODY = {"passphrase": "test"}


@pytest.fixture()
def attempts(monkeypatch, tmp_path):
    monkeypatch.setattr(security_service, "_events_path", lambda: tmp_path / "events.json")
    verify = Mock(return_value=False)
    notify = Mock()
    monkeypatch.setattr(security_service, "unlock", verify)
    monkeypatch.setattr(security_service, "_notify_security_event", notify)
    return verify, notify


@pytest.mark.parametrize("locked, groups, expected", [
    (False, "system-admin", 409),
    (False, "system-users", 409),
    (True, "system-users", 403),
    (True, "", 403),
])
def test_rejected_unlock_skips_verification_and_alerts(client, monkeypatch, attempts, locked, groups, expected):
    verify, notify = attempts
    monkeypatch.setattr(dbsession, "is_locked", lambda: locked)
    headers = {"X-Remote-User-Id": "ha-user", "X-Remote-User-Groups": groups}
    response = client.post(_UNLOCK, json=_BODY, headers=headers)
    assert response.status_code == expected
    verify.assert_not_called()
    notify.assert_not_called()
    assert security_service.failed_unlock_summary()["total_stored"] == 0


@pytest.mark.parametrize("trust, headers", [
    (True, {"X-Remote-User-Groups": "system-users, system-admin"}),
    (True, {}),
    (False, {"X-Remote-User-Groups": "system-users"}),
])
def test_allowed_unlock_checks_passphrase(client, monkeypatch, attempts, trust, headers):
    verify, _ = attempts
    monkeypatch.setattr(dbsession, "is_locked", lambda: True)
    monkeypatch.setattr(settings, "trust_proxy_headers", trust)
    verify.return_value = True
    assert client.post(_UNLOCK, json=_BODY, headers=headers).status_code == 200
    verify.assert_called_once_with("test")


def test_unlock_limit_is_shared_and_expires(client, monkeypatch, attempts):
    verify, notify = attempts
    monkeypatch.setattr(dbsession, "is_locked", lambda: True)
    now = datetime(2026, 1, 1)
    monkeypatch.setattr(security_service, "_now", lambda: now)
    for _ in range(5):
        assert client.post(_UNLOCK, json=_BODY).status_code == 400

    headers = {"X-Remote-User-Id": "ha-admin", "X-Remote-User-Groups": "system-admin"}
    blocked = client.post(_UNLOCK, json=_BODY, headers=headers)
    assert blocked.status_code == 429
    assert blocked.headers["Retry-After"] == "60"
    assert verify.call_count == notify.call_count == 5
    assert security_service.failed_unlock_summary()["total_stored"] == 5

    now += timedelta(seconds=61)
    verify.return_value = True
    assert client.post(_UNLOCK, json=_BODY).status_code == 200
    assert security_service.failed_unlock_summary()["total_stored"] == 0
