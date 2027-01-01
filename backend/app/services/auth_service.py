"""Identity & access control (spec §6, §8.2, §28; backlog #82, #126, #74).

Home Assistant authenticates the user *before* the request reaches this add-on
and forwards their identity via ingress headers (``X-Remote-User-Id`` /
``X-Remote-User-Name`` / ``X-Remote-User-Display-Name``). We map that to a
:class:`User` row. Running standalone (no HA, e.g. local dev) there is no header,
so we fall back to a single ``"local"`` owner — behaviour identical to the old
single-user app.

Bootstrap rule: the **first** user ever seen becomes the ``owner`` and is
auto-approved. When Supervisor sends ``X-Remote-User-Groups``, it is instead the
first HA administrator seen while there's no approved owner (#572). Anyone else
starts as a ``member`` with status ``pending`` and has no data access until the
owner approves them (#126).

This module never trusts a client-supplied role — the role always comes from the
stored row, keyed by the proxy-supplied identity (#74).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.config import settings
from app.db.session import get_db
from app.models import Account, Household, User
from app.models.user import ADMIN_ROLES, MFA_POLICIES, ROLES, STATUSES, WRITE_ROLES
from app.services import audit_service
from app.services.household_service import get_or_create_default_household

# Pages the owner may block for an individual non-admin user (backlog #108), mapped
# to the API path prefix the auth guard 403s when blocked. Keys are the nav-page
# slugs (the route path without the leading slash). Dashboard, Settings, Users and
# Logs are deliberately not blockable: Dashboard is the always-on landing page,
# Settings is already RBAC-gated (and holds personal MFA), and Users/Logs are
# owner-only. Mirrors `BLOCKABLE_NAV_KEYS` in the frontend nav.
BLOCKABLE_NAV: dict[str, str] = {
    "search": "/api/search",
    "import": "/api/imports",
    "transactions": "/api/transactions",
    "categories": "/api/categories",
    "tags": "/api/tags",
    "vendors": "/api/vendors",
    "rules": "/api/rules",
    "projects": "/api/projects",
    "travel": "/api/travel",
    "business": "/api/business",
    "budgets": "/api/budgets",
    "savings": "/api/savings",
    "investments": "/api/investments",
    "accounts": "/api/accounts",
    "assets": "/api/assets",
    "energy": "/api/energy",
    "allowance": "/api/allowance",
    "subscriptions": "/api/subscriptions",
    "receipts": "/api/receipts",
    "review": "/api/review",
}


def blocked_api_prefixes(user: User) -> list[str]:
    """The API path prefixes a (non-admin) user is blocked from (backlog #108).
    Admins are never restricted, so they always get an empty list."""
    if is_admin(user.role):
        return []
    return [BLOCKABLE_NAV[k] for k in user.blocked_nav_keys if k in BLOCKABLE_NAV]


# --- per-user customisable grouped nav layout (grouped-nav PR1/4) ---

# The full set of known sidebar paths a custom layout may reference. Mirrors
# ``NAV_ITEMS`` in ``frontend/src/nav.ts`` (keep the two in sync). A layout item
# whose ``path`` isn't in here is silently dropped so bad/stale data can't persist.
KNOWN_NAV_PATHS: frozenset[str] = frozenset(
    {
        "/", "/search", "/import", "/transactions", "/categories", "/tags",
        "/vendors", "/rules", "/projects", "/travel", "/business", "/budgets",
        "/savings", "/investments", "/accounts", "/assets", "/energy",
        "/allowance", "/subscriptions", "/receipts", "/review", "/users",
        "/logs", "/settings",
    }
)

# Guardrails on the persisted blob so a client can't store something unbounded.
NAV_LAYOUT_MAX_GROUPS = 50
NAV_LAYOUT_MAX_ITEMS_PER_GROUP = 100


def _normalise_nav_item(item) -> dict | None:
    """A single normalised layout item, or ``None`` to drop it (unknown path)."""
    path = getattr(item, "path", None)
    if not isinstance(path, str) or path not in KNOWN_NAV_PATHS:
        return None
    out: dict = {"path": path}
    if item.label is not None:
        out["label"] = str(item.label)
    if item.icon is not None:
        out["icon"] = str(item.icon)
    if item.hidden is not None:
        out["hidden"] = bool(item.hidden)
    return out


def _normalise_nav_group(group, seen_ids: set[str]) -> dict | None:
    """A single normalised group, or ``None`` to drop it (blank/duplicate id)."""
    gid = str(group.id).strip()
    if not gid or gid in seen_ids:
        return None
    seen_ids.add(gid)
    items: list[dict] = []
    for item in group.items[:NAV_LAYOUT_MAX_ITEMS_PER_GROUP]:
        normalised = _normalise_nav_item(item)
        if normalised is not None:
            items.append(normalised)
    out: dict = {"id": gid, "items": items}
    if group.label is not None:
        out["label"] = str(group.label)
    if group.icon is not None:
        out["icon"] = str(group.icon)
    return out


def normalise_nav_layout(layout) -> dict:
    """Validate + normalise a ``NavLayoutIn`` into the dict stored on the user.

    Drops items whose path isn't a known nav path, groups with a blank/duplicate
    id, and caps group/item counts. Returns ``{"v", "groups"}``."""
    seen_ids: set[str] = set()
    groups: list[dict] = []
    for group in layout.groups[:NAV_LAYOUT_MAX_GROUPS]:
        normalised = _normalise_nav_group(group, seen_ids)
        if normalised is not None:
            groups.append(normalised)
    return {"v": int(layout.v), "groups": groups}


def set_nav_layout(db: Session, *, user: User, layout) -> dict:
    """Persist ``user``'s own custom nav layout (self-service) and return it."""
    normalised = normalise_nav_layout(layout)
    user.nav_layout = json.dumps(normalised)
    db.commit()
    db.refresh(user)
    return normalised


def clear_nav_layout(db: Session, *, user: User) -> None:
    """Reset ``user``'s layout to the built-in default (NULL the column)."""
    user.nav_layout = None
    db.commit()
    db.refresh(user)

# HA ingress identity headers (lower-cased lookup; Starlette headers are
# case-insensitive). ``X-Remote-User-Id`` is the stable key.
HEADER_ID = "x-remote-user-id"
HEADER_NAME = "x-remote-user-name"
HEADER_DISPLAY = "x-remote-user-display-name"
# Comma-separated HA group ids. Supervisor 2026.10.4+ sends it, folding in the
# admin group for the HA owner, and leaves it out for a user in no group.
HEADER_GROUPS = "x-remote-user-groups"
HA_ADMIN_GROUP = "system-admin"

# Per-device MFA session token (issued after a TOTP challenge, backlog #124).
SESSION_HEADER = "x-hafi-session"

# Standalone / dev fallback identity (no HA in front).
LOCAL_EXTERNAL_ID = "local"


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _identity_from_request(request: Request) -> tuple[str, str]:
    """Return ``(external_id, display_name)`` from ingress headers or the local
    fallback. Never raises — an unauthenticated edge resolves to the local user.

    When ``trust_proxy_headers`` is off (CR-SEC-4, standalone hardening) the
    inbound ``X-Remote-User-*`` headers are ignored entirely and every request
    resolves to the single ``local`` owner, so a direct peer can't forge an
    identity by supplying them. The default (on) preserves the HA-ingress model."""
    if not settings.trust_proxy_headers:
        return LOCAL_EXTERNAL_ID, "Local User"
    headers = request.headers
    ext_id = (headers.get(HEADER_ID) or "").strip()
    display = (headers.get(HEADER_DISPLAY) or headers.get(HEADER_NAME) or "").strip()
    if not ext_id:
        return LOCAL_EXTERNAL_ID, (display or "Local User")
    return ext_id, (display or "Home Assistant user")


def _groups_from_request(request: Request) -> set[str] | None:
    """The HA group ids from ``X-Remote-User-Groups``, or ``None`` when there's no
    header (standalone, an older Supervisor, an HA user in no group, or proxy
    headers not trusted)."""
    if not settings.trust_proxy_headers:
        return None
    raw = request.headers.get(HEADER_GROUPS)
    if raw is None:
        return None
    return {group.strip() for group in raw.split(",") if group.strip()}


def _create_user(db: Session, ext_id: str, display: str, groups: set[str] | None) -> User:
    """Create the user for a new identity: the bootstrap owner (owner+approved) or a
    member+pending (#126).

    With no groups header the first user ever seen is the owner. With one, only an
    HA administrator can be, and the first to arrive while there's no approved owner
    takes it, so a non-admin who opens the panel first stays pending (#572)."""
    if groups is None:
        is_first = db.scalar(select(func.count(User.id))) == 0
    else:
        is_first = HA_ADMIN_GROUP in groups and approved_owner_count(db) == 0
    household = get_or_create_default_household(db)
    user = User(
        household_id=household.id,
        external_id=ext_id,
        display_name=display,
        role="owner" if is_first else "member",
        status="approved" if is_first else "pending",
        is_active=True,
    )
    db.add(user)
    db.flush()
    return user


def _refresh_identity(user: User, ext_id: str, display: str) -> None:
    """Backfill the external id on an adopted legacy row and follow HA name changes."""
    if user.external_id is None:
        user.external_id = ext_id
    if display and user.display_name != display and ext_id != LOCAL_EXTERNAL_ID:
        user.display_name = display


def _touch_last_seen(user: User) -> None:
    """Refresh ``last_seen_at`` at most once a minute, so a burst of GETs from one
    user doesn't dirty the row (and force a commit) every request — the auth guard
    only commits when the session is actually dirty (CR-FEAT-4)."""
    now = _now()
    if user.last_seen_at is None or (now - user.last_seen_at).total_seconds() >= 60:
        user.last_seen_at = now


def resolve_current_user(db: Session, request: Request) -> User:
    """Find or create the user for this request and refresh ``last_seen_at``.

    A new identity is the bootstrap owner or member+pending (see ``_create_user``).
    The caller is responsible for committing the session.
    """
    ext_id, display = _identity_from_request(request)
    user = db.scalars(select(User).where(User.external_id == ext_id)).first()

    # Adopt a pre-existing single-user row (created before multi-user) so an
    # upgraded install keeps its owner instead of spawning a duplicate.
    if user is None and ext_id == LOCAL_EXTERNAL_ID:
        user = db.scalars(
            select(User).where(User.external_id.is_(None)).order_by(User.id).limit(1)
        ).first()

    if user is None:
        user = _create_user(db, ext_id, display, _groups_from_request(request))
    else:
        _refresh_identity(user, ext_id, display)
        # Supervisor may have omitted groups on this admin's first visit.
        if (
            user.status == "pending"
            and HA_ADMIN_GROUP in (_groups_from_request(request) or ())
            and approved_owner_count(db) == 0
        ):
            user.role = "owner"
            user.status = "approved"

    _touch_last_seen(user)
    return user


# --- Role helpers (single source of truth) ---


def can_write(role: str) -> bool:
    return role in WRITE_ROLES


def is_admin(role: str) -> bool:
    return role in ADMIN_ROLES


# --- Account visibility (shared vs private; backlog #66/#82) ---------------
#
# An account is PRIVATE iff it has an owner AND isn't shared
# (``owner_user_id IS NOT NULL AND is_shared == False``). Accounts with no owner
# (the default for every existing / auto-created account) are household-shared,
# so legacy data stays visible to everyone with no backfill.


def _shared_or_own(user_id: int):
    """SQL predicate for accounts a non-admin may see: shared (or unowned) plus
    their own private accounts."""
    return or_(
        Account.owner_user_id.is_(None),
        Account.is_shared.is_(True),
        Account.owner_user_id == user_id,
    )


# Per-request memo for the resolved visible-account set, stashed on the session's
# ``info`` dict (SR-E1 perf). ``get_db`` hands each request its own ``Session``
# (closed when the request ends), and ``Session.info`` is a fresh per-instance
# dict, so the memo can never outlive or leak across a request. The inner map is
# keyed by ``user.id`` so two users resolved on one session never share a scope.
_VISIBLE_IDS_MEMO = "hafi_visible_account_ids"


def visible_account_ids(db: Session, user: User) -> set[int] | None:
    """Account ids this user may see, or ``None`` meaning **unrestricted**.

    The owner/admin sees everything (``None`` — a genuine no-filter fast path).
    Everyone else sees shared/unowned accounts plus their own private ones.
    Returning ``None`` (not the full set) for owners keeps every aggregate on a
    real fast path with no ``account_id IN (...)`` clause.

    The non-admin lookup is memoized for the life of the request (keyed by user
    on the session's ``info`` dict) so the many scope helpers that call this
    within one request don't each re-issue the identical query (SR-E1). A fresh
    ``set`` is returned every call — identical to the un-memoized behaviour — so
    callers may safely mutate it without corrupting the cached value.
    """
    if is_admin(user.role):
        return None
    memo: dict[int, frozenset[int]] = db.info.setdefault(_VISIBLE_IDS_MEMO, {})
    cached = memo.get(user.id)
    if cached is None:
        cached = frozenset(db.scalars(select(Account.id).where(_shared_or_own(user.id))).all())
        memo[user.id] = cached
    return set(cached)


def visible_account_scope(request: Request, db: Session) -> set[int] | None:
    """Resolve the request's user and return their visible account-id set
    (``None`` = unrestricted). Convenience for read routes."""
    return visible_account_ids(db, get_current_user(request, db))


def scoped_account_ids(db: Session, user: User, scope: str) -> set[int] | None:
    """Apply a Mine/Shared/All view toggle on top of the base visibility set.

    ``all`` → the base visible set (``None`` for the owner). ``mine`` → accounts
    the user owns; ``shared`` → shared/unowned accounts. ``mine``/``shared`` are
    intersected with the base set so the toggle can only ever *narrow*, never
    widen, what a user may see.
    """
    base = visible_account_ids(db, user)
    if scope == "all":
        return base
    if scope == "mine":
        chosen = set(db.scalars(select(Account.id).where(Account.owner_user_id == user.id)).all())
    else:  # shared
        chosen = set(
            db.scalars(
                select(Account.id).where(
                    or_(Account.owner_user_id.is_(None), Account.is_shared.is_(True))
                )
            ).all()
        )
    return chosen if base is None else (chosen & base)


def member_account_scope(db: Session, user: User, member_id: int) -> set[int]:
    """Account ids **owned by** ``member_id``, intersected with what ``user`` may
    see — the per-member spend filter (backlog #66/#82).

    The intersection is the security boundary: a member can only ever narrow
    *within* their own visibility, never use the filter to peek at someone else's
    private accounts. A member who owns no accounts yields the empty set (→ "show
    nothing", never "everything")."""
    owned = set(db.scalars(select(Account.id).where(Account.owner_user_id == member_id)).all())
    base = visible_account_ids(db, user)
    return owned if base is None else (owned & base)


def unowned_account_scope(db: Session, user: User) -> set[int]:
    """Account ids with **no owner** (household/shared-without-a-person),
    intersected with what ``user`` may see. Used for the "Shared / unassigned"
    row of the per-member breakdown — every account is either owned by exactly one
    member (their row) or unowned (this row), so the two partition all spend with
    no double-counting."""
    unowned = set(db.scalars(select(Account.id).where(Account.owner_user_id.is_(None))).all())
    base = visible_account_ids(db, user)
    return unowned if base is None else (unowned & base)


def resolved_account_scope(
    db: Session, user: User, *, view: str = "all", member_id: int | None = None
) -> set[int] | None:
    """The read scope for a request: a specific member's owned accounts when
    ``member_id`` is given, otherwise the Mine/Shared/All ``view`` toggle.
    ``member_id`` takes precedence — picking a person makes the view toggle moot."""
    if member_id is not None:
        return member_account_scope(db, user, member_id)
    return scoped_account_ids(db, user, view)


# --- FastAPI dependencies ---


def get_current_user(request: Request, db: Session = Depends(get_db)) -> User:
    """The authenticated user for this request.

    The auth middleware resolves the user up front and stashes the id on
    ``request.state``; we re-load it on the route's own session. If state is
    absent (e.g. a route hit before the middleware, or in a unit test) we resolve
    directly.
    """
    uid = getattr(request.state, "user_id", None)
    if uid is not None:
        user = db.get(User, uid)
        if user is not None:
            return user
        # The middleware already resolved a user for this request but their row is
        # gone — deleted mid-request, or a stale ``request.state`` id (SR-E1). Do
        # NOT fall through to ``resolve_current_user``: that would silently rebuild
        # the deleted account from the request headers (resurrecting a removed
        # user). Treat it as unauthenticated instead.
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Your session is no longer valid. Please reload.",
        )
    # No id on state → the legitimate first-run / direct-resolve path (bootstrap
    # or a unit test hitting a route without the middleware).
    user = resolve_current_user(db, request)
    db.commit()
    return user


def _ensure_active(user: User) -> None:
    """Defence-in-depth: a disabled account exercises NO privilege, even if a request
    somehow reaches a route without the middleware access gate having blocked it. A
    disabled owner keeps the ``owner`` role (so re-enabling restores them) but that
    role must not grant access while disabled (SR-6)."""
    if not user.is_active or user.status == "disabled":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your account has been disabled.",
        )


def require_owner(user: User = Depends(get_current_user)) -> User:
    """Gate admin-only endpoints (user management, system actions)."""
    _ensure_active(user)
    if not is_admin(user.role):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This action requires the owner (administrator) role.",
        )
    return user


def can_manage_settings(user: User) -> bool:
    """Whether the user may view/modify the general Settings + customise nav tabs
    (backlog #28). Owners always can; a non-owner needs the owner-granted flag."""
    return is_admin(user.role) or bool(getattr(user, "can_manage_settings", False))


def require_settings_manager(user: User = Depends(get_current_user)) -> User:
    """Gate settings-management endpoints to the owner or a granted member."""
    _ensure_active(user)
    if not can_manage_settings(user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Managing settings requires the owner role or a 'manage settings' grant.",
        )
    return user


def require_owner_step_up(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_owner),
) -> User:
    """Owner endpoints that also need a recent MFA step-up when the owner has MFA
    enabled **and** their MFA scope covers admin actions (backlog #124, #157 —
    "re-enter for admin stuff"). A no-op for owners without MFA, or whose scope is
    entry-only (``app``). Signals ``step_up_required`` so the UI can prompt."""
    if user.mfa_enabled and user.mfa_scope == "app_admin":
        from app.services import mfa_service

        token = request.headers.get(SESSION_HEADER)
        session = mfa_service.get_valid_session(db, user.id, token)
        if not mfa_service.has_recent_step_up(session):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="step_up_required")
    return user


# --- User administration (owner only; guarded against losing the last owner) ---


def list_users(db: Session) -> list[User]:
    return list(db.scalars(select(User).order_by(User.id)).all())


def list_members(db: Session, household_id: int | None = None) -> list[User]:
    """Approved household members for the per-member spend filter dropdown.
    Excludes pending/disabled accounts. Readable by any approved user — the data
    those members map to is still scoped per the caller's own visibility.

    Scoped to a single household (SR-E1): members of another household are never
    listed. ``household_id`` picks the household explicitly; when omitted it
    resolves to the default household — the only one in a single-household
    install — via a read-only lookup (no row is created in this read path)."""
    if household_id is None:
        household_id = db.scalar(select(Household.id).order_by(Household.id).limit(1))
    stmt = select(User).where(User.status == "approved")
    if household_id is not None:
        stmt = stmt.where(User.household_id == household_id)
    return list(db.scalars(stmt.order_by(User.id)).all())


def approved_owner_count(db: Session) -> int:
    return db.scalar(
        select(func.count(User.id)).where(User.role == "owner", User.status == "approved")
    ) or 0


def _is_last_owner(db: Session, target: User) -> bool:
    return (
        target.role == "owner"
        and target.status == "approved"
        and approved_owner_count(db) <= 1
    )


def _validate_user_update(
    db: Session,
    *,
    actor: User,
    target: User,
    role: str | None,
    new_status: str | None,
) -> None:
    """Guard an owner-initiated update: bad enum value, self-disable, or stripping
    the household's last active owner. Raises ``ValueError``; never mutates."""
    if role is not None and role not in ROLES:
        raise ValueError(f"role must be one of {list(ROLES)}")
    if new_status is not None and new_status not in STATUSES:
        raise ValueError(f"status must be one of {list(STATUSES)}")

    # Self-protection: you can't lock yourself out by disabling your own account
    # (even when other owners exist). Stepping *down* (demoting your own role) is
    # still allowed — you keep access as a member — and the last-owner guard below
    # stops the household losing its final owner.
    if actor.id == target.id and new_status == "disabled":
        raise ValueError("You can't disable your own account.")

    effective_role = role if role is not None else target.role
    effective_status = new_status if new_status is not None else target.status
    remains_active_owner = effective_role == "owner" and effective_status == "approved"
    if _is_last_owner(db, target) and not remains_active_owner:
        raise ValueError("Cannot demote, disable, or remove the last active owner.")


# Profile-field bounds (SR-E1). Match the DB column widths (display_name
# String(200), email String(320)) so a value can never overflow the column, and
# reject control characters that have no place in a name/address.
_MAX_DISPLAY_NAME = 200
_MAX_EMAIL = 320


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _validate_profile_fields(display_name: str | None, email: str | None) -> None:
    """Bound + sanity-check owner-supplied profile fields before they're persisted
    (SR-E1). Raises ``ValueError`` (→ 400) on an over-long or malformed value; an
    empty/whitespace ``display_name`` is left for the apply step to ignore."""
    if display_name is not None:
        name = display_name.strip()
        if len(name) > _MAX_DISPLAY_NAME:
            raise ValueError(f"Display name must be at most {_MAX_DISPLAY_NAME} characters.")
        if _has_control_chars(name):
            raise ValueError("Display name contains invalid characters.")
    if email is not None:
        addr = email.strip()
        if not addr:
            return  # clearing the email is allowed
        if len(addr) > _MAX_EMAIL:
            raise ValueError(f"Email must be at most {_MAX_EMAIL} characters.")
        if _has_control_chars(addr) or addr.count("@") != 1 or addr[0] == "@" or addr[-1] == "@":
            raise ValueError("Email address is not valid.")


def _set_audited(changes: dict, target: User, field: str, new) -> None:
    """Apply a scalar field change to ``target`` and record its before/after in
    ``changes`` (keyed by field name) — only when ``new`` is given and differs."""
    current = getattr(target, field)
    if new is not None and new != current:
        changes[field] = [current, new]
        setattr(target, field, new)


def _apply_user_changes(
    target: User,
    *,
    role: str | None,
    new_status: str | None,
    display_name: str | None,
    email: str | None,
    can_manage_settings: bool | None,
    blocked_nav_keys: list[str] | None = None,
    mfa_policy: str | None = None,
) -> dict:
    """Apply the supplied fields to ``target`` and return the audited before/after
    changes (role/status/can_manage_settings/blocked_nav_keys/mfa_policy are audited)."""
    changes: dict = {}
    # Simple audited scalar fields: record before/after + apply when changed.
    _set_audited(changes, target, "role", role)
    _set_audited(changes, target, "can_manage_settings", can_manage_settings)
    _set_audited(changes, target, "mfa_policy", mfa_policy)
    # Fields with extra side effects / normalisation stay explicit.
    if new_status is not None and new_status != target.status:
        changes["status"] = [target.status, new_status]
        target.status = new_status
        target.is_active = new_status != "disabled"
    if display_name is not None and display_name.strip():
        target.display_name = display_name.strip()
    if email is not None:
        target.email = email.strip() or None
    if blocked_nav_keys is not None:
        normalised = sorted({k for k in blocked_nav_keys if k in BLOCKABLE_NAV})
        new_val = json.dumps(normalised) if normalised else None
        if new_val != target.blocked_nav:
            changes["blocked_nav_keys"] = [target.blocked_nav_keys, normalised]
            target.blocked_nav = new_val
    return changes


def update_user(
    db: Session,
    *,
    actor: User,
    target: User,
    role: str | None = None,
    new_status: str | None = None,
    display_name: str | None = None,
    email: str | None = None,
    can_manage_settings: bool | None = None,
    blocked_nav_keys: list[str] | None = None,
    mfa_policy: str | None = None,
) -> User:
    """Apply an owner-initiated change to ``target``. Raises ``ValueError`` on a
    bad value or if the change would strip the household's last active owner."""
    _validate_user_update(
        db, actor=actor, target=target, role=role, new_status=new_status
    )
    _validate_profile_fields(display_name, email)
    if blocked_nav_keys is not None:
        unknown = [k for k in blocked_nav_keys if k not in BLOCKABLE_NAV]
        if unknown:
            raise ValueError(f"Unknown page(s) to restrict: {', '.join(sorted(unknown))}")
    if mfa_policy is not None and mfa_policy not in MFA_POLICIES:
        raise ValueError(f"Unknown MFA policy. One of: {sorted(MFA_POLICIES)}")

    changes = _apply_user_changes(
        target,
        role=role,
        new_status=new_status,
        display_name=display_name,
        email=email,
        can_manage_settings=can_manage_settings,
        blocked_nav_keys=blocked_nav_keys,
        mfa_policy=mfa_policy,
    )

    audit_service.record(
        db,
        actor=actor.display_name,
        action="update_user",
        entity_type="user",
        entity_id=target.id,
        details={"changes": changes},
        household_id=target.household_id,
    )
    db.commit()
    db.refresh(target)
    return target


def delete_user(db: Session, *, actor: User, target: User) -> None:
    if actor.id == target.id:
        raise ValueError("You can't delete your own account.")
    if _is_last_owner(db, target):
        raise ValueError("Cannot delete the last active owner.")
    audit_service.record(
        db,
        actor=actor.display_name,
        action="delete_user",
        entity_type="user",
        entity_id=target.id,
        details={"display_name": target.display_name, "role": target.role},
        household_id=target.household_id,
    )
    db.delete(target)
    db.commit()
