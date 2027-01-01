"""Schemas for the accounts API (shared vs private; backlog #66/#82)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from pydantic import BaseModel, Field

# Account types the model documents (account.py).
ACCOUNT_TYPES = {
    "current_account", "debit_card", "credit_card", "savings", "loan", "mortgage",
    "cash", "investment", "pension", "other",
}


class AccountBalanceOut(BaseModel):
    """A running balance worked out when read (GitHub #571), in the account's currency."""

    amount: Decimal
    as_of: date
    approximate: bool  # some rows were converted at a cached FX rate
    incomplete: bool  # some rows were left out for want of an FX rate
    # The unexplained difference on the latest check (see AccountSnapshotOut);
    # None when the latest balance is the starting one or dated on or before a
    # carry-forward.
    difference: Decimal | None = None


class AccountSnapshotOut(BaseModel):
    """A balance snapshot: the account's balance at the end of ``as_of_date``."""

    id: int
    as_of_date: date
    balance: Decimal
    note: str | None
    # Gap from the previous snapshot plus the transactions between them, so zero
    # once the missing ones are in. None on the first (the starting balance).
    difference: Decimal | None
    carried_forward: bool  # written by a retention purge; can't be deleted


class AccountOut(BaseModel):
    id: int
    name: str
    institution: str | None
    account_type: str
    currency: str
    is_active: bool
    owner_user_id: int | None
    owner_name: str | None  # display name of the owner, when set
    is_shared: bool
    is_private: bool  # owner set AND not shared → visible only to owner (+ admin)
    in_use: bool = False  # has referencing rows → can only be merged, not deleted
    # None: not a balance type, or no balance snapshot yet (never an invented zero)
    balance: AccountBalanceOut | None = None


class AccountUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    account_type: str | None = None
    is_shared: bool | None = None
    owner_user_id: int | None = None  # changing this is owner/admin-only


class AccountCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    account_type: str = "current_account"
    currency: str | None = Field(default=None, min_length=3, max_length=3)
    institution: str | None = Field(default=None, max_length=200)
    owner_user_id: int | None = None  # admin only; a non-admin's account is owned by them
    is_shared: bool = False


class AccountMerge(BaseModel):
    target_id: int  # the account the source is folded into (then the source is deleted)
