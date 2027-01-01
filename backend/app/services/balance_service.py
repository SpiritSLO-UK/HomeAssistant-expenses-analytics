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

The first snapshot is the starting balance; later ones are checks. A check that
disagrees wins, and the gap from "previous snapshot + transactions" is shown on it
as an unexplained difference, worked out on read so adding the missing
transaction clears it. A second snapshot on a date that already has one files a
Review Queue item; the user keeps one, or deletes one by hand, to resolve it.

A retention purge permanently deletes old transactions, so it first writes a
"carried forward" snapshot wherever deleted rows count (``carry_forward``), and
balances read the same afterwards. Snapshots on or before a carry-forward have no
difference, since the transactions behind it are gone.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import Account, SavingsBalance, Transaction
from app.services import fx_service, review_service, settings_service

BALANCE_TYPES = frozenset({"current_account", "debit_card", "cash", "savings", "other"})
TWO_DP = Decimal("0.01")
# One review item per account and shared date. Every user sees the Review Queue,
# so the item names no amount and no account; the balances panel it leads to
# applies the usual visibility check.
SAME_DATE_REASON = "same_date_balances"
CARRIED_FORWARD_NOTE = "Carried forward before a retention purge"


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


# --- Snapshots ---------------------------------------------------------------


def snapshots(db: Session, account: Account) -> list[tuple[SavingsBalance, Decimal | None]]:
    """The account's snapshots, oldest first (the one entered last comes last on a
    shared date), each with its unexplained difference: its balance minus the
    previous snapshot plus the counted transactions between them. The first, the
    starting balance, has none, and neither does anything on or before the latest
    carried-forward snapshot, because a purge removed the transactions behind it."""
    rows = db.scalars(
        select(SavingsBalance)
        .where(SavingsBalance.account_id == account.id)
        .order_by(SavingsBalance.as_of_date, SavingsBalance.id)
    ).all()
    purged_to = max((r.as_of_date for r in rows if r.note == CARRIED_FORWARD_NOTE), default=None)
    base = settings_service.get_base_currency(db)
    out: list[tuple[SavingsBalance, Decimal | None]] = []
    previous: SavingsBalance | None = None
    for row in rows:
        difference = None
        if previous is not None and (purged_to is None or row.as_of_date > purged_to):
            moved = _movement(db, account, base, previous.as_of_date, row.as_of_date)
            difference = (Decimal(row.balance) - Decimal(previous.balance) - moved.total).quantize(TWO_DP)
        out.append((row, difference))
        previous = row
    return out


def _on_date(db: Session, account_id: int, day: date) -> list[SavingsBalance]:
    return list(
        db.scalars(
            select(SavingsBalance)
            .where(SavingsBalance.account_id == account_id, SavingsBalance.as_of_date == day)
            .order_by(SavingsBalance.id)
        ).all()
    )


def _same_date_reason(day: date) -> str:
    return f"{SAME_DATE_REASON}:{day.isoformat()}"


def record_snapshot(
    db: Session, account: Account, *, as_of: date, balance: Decimal, note: str | None = None
) -> SavingsBalance:
    """Record the account's balance at the end of ``as_of``. If that date already
    has a snapshot, file a Review Queue item for the account; until the user keeps
    one, the one entered last is the anchor."""
    row = SavingsBalance(
        account_id=account.id,
        as_of_date=as_of,
        balance=Decimal(balance).quantize(TWO_DP),
        currency=account.currency,
        note=(note or None),
    )
    db.add(row)
    db.flush()
    if len(_on_date(db, account.id, as_of)) > 1:
        review_service.add(
            db,
            item_type="account",
            item_id=account.id,
            reason=_same_date_reason(as_of),
            suggested_action=(
                f"Two balances were entered for {as_of.day} {as_of:%b %Y}. The one entered last counts; "
                "open the account's balances to keep the right one."
            ),
        )
    db.commit()
    db.refresh(row)
    return row


def delete_snapshot(db: Session, snapshot: SavingsBalance) -> None:
    """Delete a snapshot, so the previous one is the anchor again. Resolves the
    same-date review item once its date has a single snapshot left."""
    account_id, day = snapshot.account_id, snapshot.as_of_date
    db.delete(snapshot)
    db.flush()
    if len(_on_date(db, account_id, day)) <= 1:
        review_service.resolve_for(db, item_type="account", item_id=account_id, reason=_same_date_reason(day))
    db.commit()


def keep_snapshot(db: Session, snapshot: SavingsBalance) -> int:
    """Keep this snapshot: delete the account's others on the same date and resolve
    the review item. Returns how many were deleted."""
    others = [s for s in _on_date(db, snapshot.account_id, snapshot.as_of_date) if s.id != snapshot.id]
    for other in others:
        db.delete(other)
    review_service.resolve_for(
        db, item_type="account", item_id=snapshot.account_id, reason=_same_date_reason(snapshot.as_of_date)
    )
    db.commit()
    return len(others)


def carry_forward(db: Session, before: date) -> int:
    """Before a purge deletes every transaction dated before ``before``, write a
    snapshot at the end of the previous day for each account where deleted rows
    count (dated after its starting balance), so balances, and the differences on
    checks after the cutoff, read the same afterwards. Returns how many were
    written; the caller commits, together with the purge."""
    day = before - timedelta(days=1)
    accounts = {
        a.id: a for a in db.scalars(select(Account).where(Account.account_type.in_(BALANCE_TYPES))).all()
    }
    starts = dict(
        db.execute(
            select(SavingsBalance.account_id, func.min(SavingsBalance.as_of_date))
            .where(SavingsBalance.account_id.in_(list(accounts)))
            .group_by(SavingsBalance.account_id)
        ).all()
    )
    base = settings_service.get_base_currency(db)
    written = 0
    for account_id, anchor in _anchors(db, list(accounts), day).items():
        if anchor.as_of_date == day:  # already a snapshot at the cutoff
            continue
        if _movement(db, accounts[account_id], base, starts[account_id], day).last_date is None:
            continue  # the purge deletes nothing that counts here
        moved = _movement(db, accounts[account_id], base, anchor.as_of_date, day)
        db.add(
            SavingsBalance(
                account_id=account_id,
                as_of_date=day,
                balance=(Decimal(anchor.balance) + moved.total).quantize(TWO_DP),
                currency=accounts[account_id].currency,
                note=CARRIED_FORWARD_NOTE,
            )
        )
        written += 1
    db.flush()
    return written
