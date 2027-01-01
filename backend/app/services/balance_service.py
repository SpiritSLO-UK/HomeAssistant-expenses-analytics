"""Running account balances, worked out when read (GitHub #571).

Nothing derived is stored, so edits, deletes, merges and restores can never leave
a stale figure. A balance is the account's latest balance snapshot (an *anchor*: a
``savings_balances`` row holding the balance at the end of its day) plus every
counted transaction dated after it. The balance on a past date works the same way
from the latest snapshot on or before that date. On a shared date the snapshot
entered last (highest id) is the anchor, as savings already does.

Counted transactions are the account's rows except duplicates. Archived rows and
transfers count, because the money still moved. A transfer between own accounts
also counts on its target (``transfer_account_id``) with the opposite sign, so an
ATM withdrawal of -100 into Cash puts 100 into Cash without a mirror row. A Curve
row counts on the funding account its label is linked to (``curve_funding_links``),
never on Curve itself, and nowhere while its label is unlinked. Each balance is in
the account's own currency:

* a row in the account's currency counts as it is;
* in a base-currency account, any other row counts at its stored ``base_amount``;
* anything else has its ``base_amount`` converted into the account's currency at
  the cached rate for its date, which marks the balance *approximate*;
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
difference, since the transactions behind it are gone. A carry-forward marks how
far the purge went, so it can't be deleted; a balance the user enters on its date
is saved beside it, files no review item, and counts instead of it.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.orm import Session

from app.models import Account, CurveFundingLink, SavingsBalance, Transaction
from app.services import fx_service, review_service, settings_service

BALANCE_TYPES = frozenset({"current_account", "debit_card", "cash", "savings", "other"})
TWO_DP = Decimal("0.01")
# One review item per account and shared date. Every user sees the Review Queue,
# so the item names no amount and no account; the balances panel it leads to
# applies the usual visibility check.
SAME_DATE_REASON = "same_date_balances"
# Marks a carry-forward; the balance routes refuse it as a user's note.
CARRIED_FORWARD_NOTE = "Carried forward before a retention purge"
_USER_ENTERED = or_(SavingsBalance.note.is_(None), SavingsBalance.note != CARRIED_FORWARD_NOTE)
# Date, then entry order, except that on a shared date a user's snapshot comes
# after a carry-forward whatever the ids, so the user's one is the anchor.
SNAPSHOT_ORDER = (
    SavingsBalance.as_of_date,
    case((SavingsBalance.note == CARRIED_FORWARD_NOTE, 0), else_=1),
    SavingsBalance.id,
)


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


def _snapshots_by_account(db: Session, account_ids: list[int]) -> dict[int, list[SavingsBalance]]:
    """Every snapshot of these accounts in one query, grouped per account in
    ``SNAPSHOT_ORDER``, so the anchor on a shared date comes last."""
    grouped: dict[int, list[SavingsBalance]] = {aid: [] for aid in account_ids}
    rows = db.scalars(
        select(SavingsBalance).where(SavingsBalance.account_id.in_(account_ids)).order_by(*SNAPSHOT_ORDER)
    )
    for row in rows:
        grouped[row.account_id].append(row)
    return grouped


def _anchor(snaps: list[SavingsBalance], on: date | None) -> SavingsBalance | None:
    """The anchor: the latest snapshot on or before ``on`` (the latest of all
    without it), or ``None`` when there is none."""
    eligible = [s for s in snaps if on is None or s.as_of_date <= on]
    return eligible[-1] if eligible else None


def _movement(db: Session, account: Account, base: str, after: date, through: date | None) -> _Movement:
    """Counted transactions dated after ``after`` (and on or before ``through`` when
    given), as one indexed sum per currency. A transfer into this account from
    another counts with its amounts the other way round. Rows that need a rate for
    each date (any other currency in a non-base account) have their base amounts
    summed per date and converted from the base currency at that date's cached rate."""
    # A Curve row (one with a funding-card label) counts on the account its label is
    # linked to, never on Curve itself, and nowhere while the label is unlinked:
    # whichever of the two statements is imported second has its copy skipped.
    own = and_(Transaction.account_id == account.id, Transaction.funding_source.is_(None))
    labels = db.scalars(
        select(func.lower(CurveFundingLink.label)).where(CurveFundingLink.account_id == account.id)
    ).all()
    if labels:
        own = or_(own, func.lower(Transaction.funding_source).in_(labels))
    window = [
        or_(own, Transaction.transfer_account_id == account.id),
        Transaction.is_duplicate.is_(False),
        Transaction.transaction_date > after,
    ]
    if through is not None:
        window.append(Transaction.transaction_date <= through)
    signed_amount = case((own, Transaction.amount), else_=-Transaction.amount)
    signed_base = case((own, Transaction.base_amount), else_=-Transaction.base_amount)
    per_currency = db.execute(
        select(
            Transaction.currency,
            func.sum(signed_amount),
            func.sum(signed_base),
            func.count() - func.count(Transaction.base_amount),
            func.max(Transaction.transaction_date),
        )
        .where(*window)
        .group_by(Transaction.currency)
    ).all()

    total = Decimal("0")
    last_date: date | None = None
    approximate = incomplete = False
    foreign: list[str] = []
    for currency, amount, base_amount, unconverted, latest in per_currency:
        last_date = latest if last_date is None else max(last_date, latest)
        if currency == account.currency:
            total += amount
        elif account.currency == base:
            total += base_amount or 0
            incomplete = incomplete or unconverted > 0
        else:
            foreign.append(currency)
    if foreign:
        # The rate cache holds base-currency pairs, so a direct pair such as USD to
        # EUR is rarely there. Convert each day's base amounts into the account's
        # currency instead, at that day's cached rate.
        per_day = db.execute(
            select(
                Transaction.transaction_date,
                func.sum(signed_base),
                func.count() - func.count(Transaction.base_amount),
            )
            .where(*window, Transaction.currency.in_(foreign))
            .group_by(Transaction.transaction_date)
        ).all()
        for day, day_base, unconverted in per_day:
            incomplete = incomplete or unconverted > 0
            if day_base is None:  # nothing converted on this day
                continue
            converted = fx_service.convert_amount(db, day_base, base, account.currency, day)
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
    return balances_on_days(db, accounts, [on])[0]


def balances_on_days(
    db: Session, accounts: Iterable[Account], days: Sequence[date | None]
) -> list[dict[int, Balance]]:
    """``balances`` for each of ``days`` in turn (month ends for a chart, say),
    loading the snapshots once."""
    tracked = {a.id: a for a in accounts if a.account_type in BALANCE_TYPES}
    snaps = _snapshots_by_account(db, list(tracked)) if tracked else {}
    base = settings_service.get_base_currency(db)
    out: list[dict[int, Balance]] = []
    for day in days:
        found: dict[int, Balance] = {}
        for account_id, account in tracked.items():
            anchor = _anchor(snaps[account_id], day)
            if anchor is None:
                continue
            moved = _movement(db, account, base, anchor.as_of_date, day)
            found[account_id] = Balance(
                amount=(Decimal(anchor.balance) + moved.total).quantize(TWO_DP),
                as_of=max(anchor.as_of_date, moved.last_date) if moved.last_date else anchor.as_of_date,
                approximate=moved.approximate,
                incomplete=moved.incomplete,
            )
        out.append(found)
    return out


# --- Snapshots ---------------------------------------------------------------


def is_carried_forward(snapshot: SavingsBalance) -> bool:
    return snapshot.note == CARRIED_FORWARD_NOTE


def _purged_to(rows: Iterable[SavingsBalance]) -> date | None:
    """The latest carry-forward's date: a purge removed the transactions up to it."""
    return max((r.as_of_date for r in rows if is_carried_forward(r)), default=None)


def _difference(
    db: Session, account: Account, base: str, previous: SavingsBalance, row: SavingsBalance
) -> Decimal:
    moved = _movement(db, account, base, previous.as_of_date, row.as_of_date)
    return (Decimal(row.balance) - Decimal(previous.balance) - moved.total).quantize(TWO_DP)


def snapshots(db: Session, account: Account) -> list[tuple[SavingsBalance, Decimal | None]]:
    """The account's snapshots, oldest first in ``SNAPSHOT_ORDER``, each with its
    unexplained difference: its balance minus the previous snapshot plus the
    counted transactions between them. The first, the starting balance, has none,
    and neither does anything on or before the latest carried-forward snapshot,
    because a purge removed the transactions behind it."""
    rows = db.scalars(
        select(SavingsBalance).where(SavingsBalance.account_id == account.id).order_by(*SNAPSHOT_ORDER)
    ).all()
    purged_to = _purged_to(rows)
    base = settings_service.get_base_currency(db)
    out: list[tuple[SavingsBalance, Decimal | None]] = []
    previous: SavingsBalance | None = None
    for row in rows:
        difference = None
        if previous is not None and (purged_to is None or row.as_of_date > purged_to):
            difference = _difference(db, account, base, previous, row)
        out.append((row, difference))
        previous = row
    return out


def latest_differences(db: Session, accounts: Iterable[Account]) -> dict[int, Decimal]:
    """The unexplained difference on each account's latest snapshot (its anchor),
    keyed by account id, for the accounts where ``snapshots`` shows one there.
    Costs one snapshot query plus one indexed sum per such account."""
    tracked = {a.id: a for a in accounts if a.account_type in BALANCE_TYPES}
    if not tracked:
        return {}
    base = settings_service.get_base_currency(db)
    out: dict[int, Decimal] = {}
    for account_id, rows in _snapshots_by_account(db, list(tracked)).items():
        purged_to = _purged_to(rows)
        if len(rows) > 1 and (purged_to is None or rows[-1].as_of_date > purged_to):
            out[account_id] = _difference(db, tracked[account_id], base, rows[-2], rows[-1])
    return out


def _entered_on(db: Session, account_id: int, day: date) -> list[SavingsBalance]:
    """The user's snapshots of the account on ``day``, leaving out a carry-forward."""
    return list(
        db.scalars(
            select(SavingsBalance)
            .where(SavingsBalance.account_id == account_id, SavingsBalance.as_of_date == day, _USER_ENTERED)
            .order_by(SavingsBalance.id)
        ).all()
    )


def _same_date_reason(day: date) -> str:
    return f"{SAME_DATE_REASON}:{day.isoformat()}"


def record_snapshot(
    db: Session, account: Account, *, as_of: date, balance: Decimal, note: str | None = None
) -> SavingsBalance:
    """Record the account's balance at the end of ``as_of``. If the user already
    entered one for that date, file a Review Queue item for the account; until the
    user keeps one, the one entered last is the anchor. A carry-forward on that
    date raises no item: the new snapshot counts instead of it."""
    row = SavingsBalance(
        account_id=account.id,
        as_of_date=as_of,
        balance=Decimal(balance).quantize(TWO_DP),
        currency=account.currency,
        note=(note or None),
    )
    db.add(row)
    db.flush()
    flag_same_dates(db, account.id, [as_of])
    db.commit()
    db.refresh(row)
    return row


def flag_same_dates(db: Session, account_id: int, days: Iterable[date]) -> None:
    """File the same-date Review Queue item for each of ``days`` that has more than
    one user-entered snapshot for the account (``review_service.add`` reuses an
    open one). The caller commits."""
    clashes = db.scalars(
        select(SavingsBalance.as_of_date)
        .where(SavingsBalance.account_id == account_id, SavingsBalance.as_of_date.in_(list(days)), _USER_ENTERED)
        .group_by(SavingsBalance.as_of_date)
        .having(func.count() > 1)
    ).all()
    for day in clashes:
        review_service.add(
            db,
            item_type="account",
            item_id=account_id,
            reason=_same_date_reason(day),
            suggested_action=(
                f"Two balances were entered for {day.day} {day:%b %Y}. The one entered last counts; "
                "open the account's balances to keep the right one."
            ),
        )


def _refuse_carry_forward(snapshot: SavingsBalance) -> None:
    """Deleting a carry-forward would lose the balance of the purged rows and let
    earlier checks show differences over months whose transactions are gone."""
    if is_carried_forward(snapshot):
        raise ValueError("A balance carried forward by a retention purge can't be deleted.")


def delete_snapshot(db: Session, snapshot: SavingsBalance) -> None:
    """Delete a user's snapshot, so the previous one is the anchor again. Resolves
    the same-date review item once its date has a single one left. Raises
    ``ValueError`` for a carry-forward."""
    _refuse_carry_forward(snapshot)
    account_id, day = snapshot.account_id, snapshot.as_of_date
    db.delete(snapshot)
    db.flush()
    if len(_entered_on(db, account_id, day)) <= 1:
        review_service.resolve_for(db, item_type="account", item_id=account_id, reason=_same_date_reason(day))
    db.commit()


def keep_snapshot(db: Session, snapshot: SavingsBalance) -> int:
    """Keep this snapshot: delete the user's others on the same date (never a
    carry-forward) and resolve the review item. Returns how many were deleted.
    Raises ``ValueError`` for a carry-forward."""
    _refuse_carry_forward(snapshot)
    others = [s for s in _entered_on(db, snapshot.account_id, snapshot.as_of_date) if s.id != snapshot.id]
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
    checks after the cutoff, read the same afterwards. It is written even beside a
    user's snapshot on that day, which stays the anchor, because the carry-forward
    is what marks how far the purge went; its value comes from the transactions,
    so deleting that snapshot later gives the balance it would have before the
    purge. Returns how many were written; the caller commits, together with the
    purge."""
    day = before - timedelta(days=1)
    accounts = {
        a.id: a for a in db.scalars(select(Account).where(Account.account_type.in_(BALANCE_TYPES))).all()
    }
    base = settings_service.get_base_currency(db)
    snaps = _snapshots_by_account(db, list(accounts))
    written = 0
    for account_id, account in accounts.items():
        # Worked out from the snapshots before the cutoff day, so a check the user
        # entered for that day stays the anchor but is still theirs to delete.
        anchor = _anchor(snaps[account_id], day - timedelta(days=1))
        if anchor is None:  # no balance before the cutoff day
            continue
        if any(s.as_of_date == day and is_carried_forward(s) for s in snaps[account_id]):
            continue  # an earlier purge already carried forward to this day
        if _movement(db, account, base, snaps[account_id][0].as_of_date, day).last_date is None:
            continue  # the purge deletes nothing that counts here
        moved = _movement(db, account, base, anchor.as_of_date, day)
        db.add(
            SavingsBalance(
                account_id=account_id,
                as_of_date=day,
                balance=(Decimal(anchor.balance) + moved.total).quantize(TWO_DP),
                currency=account.currency,
                note=CARRIED_FORWARD_NOTE,
            )
        )
        written += 1
    db.flush()
    return written
