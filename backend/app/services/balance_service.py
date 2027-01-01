"""Running account balances, worked out when read (GitHub #571).

Nothing derived is stored, so edits, deletes, merges and restores can never leave
a stale figure. A balance is the account's latest balance snapshot (an *anchor*: a
``savings_balances`` row holding the balance at the end of its day) plus every
counted transaction dated after it. The balance on a past date works the same way
from the latest snapshot on or before that date. On a shared date the snapshot
entered last (highest id) is the anchor, as savings already does.

Counted transactions are the account's rows except duplicates. Archived rows and
transfers count, because the money still moved. Each balance is in the account's
own currency:

* a row in the account's currency counts as it is;
* in a base-currency account, any other row counts at its stored ``base_amount``;
* anything else is converted at the cached rate for its date, which marks the
  balance *approximate*;
* a row with no rate is left out and marks the balance *incomplete* (mirroring a
  transaction's ``needs_rate``).

Only ``BALANCE_TYPES`` get a balance: liabilities wait for the net-worth work, and
investments and pensions keep their valuations. An account with no snapshot has
no balance, never an invented zero.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import Account, SavingsBalance, Transaction
from app.services import fx_service, settings_service

BALANCE_TYPES = frozenset({"current_account", "debit_card", "cash", "savings", "other"})
TWO_DP = Decimal("0.01")


@dataclass(frozen=True)
class Balance:
    amount: Decimal
    as_of: date  # the later of the anchor's date and the last counted transaction's
    approximate: bool = False
    incomplete: bool = False


@dataclass(frozen=True)
class _Movement:
    """Counted transactions after an anchor, summed in the account's currency."""

    total: Decimal
    last_date: date | None
    approximate: bool
    incomplete: bool


def _anchors(db: Session, account_ids: list[int], on: date | None) -> dict[int, SavingsBalance]:
    """Each account's anchor: its latest snapshot (on or before ``on`` when given),
    highest id first on a shared date. Accounts with no such snapshot are left out."""
    stmt = (
        select(SavingsBalance)
        .where(SavingsBalance.account_id.in_(account_ids))
        .order_by(SavingsBalance.as_of_date, SavingsBalance.id)
    )
    if on is not None:
        stmt = stmt.where(SavingsBalance.as_of_date <= on)
    # Ascending order, so the last snapshot seen per account is its anchor.
    return {snap.account_id: snap for snap in db.scalars(stmt)}


def _movement(db: Session, account: Account, base: str, after: date, through: date | None) -> _Movement:
    """Counted transactions dated after ``after`` (and on or before ``through`` when
    given), as one indexed sum per currency. Rows in a currency that needs a rate
    for each date (a foreign row in a non-base account) are summed per date and
    converted at that date's cached rate."""
    window = [
        Transaction.account_id == account.id,
        Transaction.is_duplicate.is_(False),
        Transaction.transaction_date > after,
    ]
    if through is not None:
        window.append(Transaction.transaction_date <= through)
    per_currency = db.execute(
        select(
            Transaction.currency,
            func.sum(Transaction.amount),
            func.sum(Transaction.base_amount),
            func.count() - func.count(Transaction.base_amount),
            func.max(Transaction.transaction_date),
        )
        .where(*window)
        .group_by(Transaction.currency)
    ).all()

    total = Decimal("0")
    last_date: date | None = None
    approximate = incomplete = False
    for currency, amount, base_amount, unconverted, latest in per_currency:
        last_date = latest if last_date is None else max(last_date, latest)
        if currency == account.currency:
            total += amount
        elif account.currency == base:
            total += base_amount or 0
            incomplete = incomplete or unconverted > 0
        else:
            per_day = db.execute(
                select(Transaction.transaction_date, func.sum(Transaction.amount))
                .where(*window, Transaction.currency == currency)
                .group_by(Transaction.transaction_date)
            ).all()
            for day, day_amount in per_day:
                converted = fx_service.convert_amount(db, day_amount, currency, account.currency, day)
                if converted is None:
                    incomplete = True
                else:
                    total += converted
                    approximate = True
    return _Movement(total, last_date, approximate, incomplete)


def balances(db: Session, accounts: Iterable[Account], on: date | None = None) -> dict[int, Balance]:
    """The derived balance of each account that has one, keyed by account id.

    With ``on``, this is the balance at the end of that day: the anchor is the
    latest snapshot on or before it and later transactions are ignored. Without it,
    the anchor is the latest snapshot and every transaction after it counts.
    Accounts of another type, or with no anchor, are left out, so callers can show
    "no balance yet" rather than zero. Costs one snapshot query plus one indexed
    sum per account with an anchor."""
    tracked = {a.id: a for a in accounts if a.account_type in BALANCE_TYPES}
    if not tracked:
        return {}
    base = settings_service.get_base_currency(db)
    out: dict[int, Balance] = {}
    for account_id, anchor in _anchors(db, list(tracked), on).items():
        moved = _movement(db, tracked[account_id], base, anchor.as_of_date, on)
        out[account_id] = Balance(
            amount=(Decimal(anchor.balance) + moved.total).quantize(TWO_DP),
            as_of=max(anchor.as_of_date, moved.last_date) if moved.last_date else anchor.as_of_date,
            approximate=moved.approximate,
            incomplete=moved.incomplete,
        )
    return out
