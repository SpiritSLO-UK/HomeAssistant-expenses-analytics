// Running balances on the Accounts page (GitHub #571): the balance with its
// markers, the starting-balance / check form, and the panel of entered balances.
import { useEffect, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  SAME_DATE_REASON,
  deleteAccountBalance,
  keepAccountBalance,
  listAccountBalances,
  listReviewItems,
  recordAccountBalance,
  type Account,
  type AccountSnapshot,
} from "../api/client";
import { money } from "../lib/money";
import { formatDate, useDateFormat } from "../lib/date";
import { useConfirm } from "./dialogs";

type Fail = (e: unknown) => void;

// The local date, as the add-transaction form uses, so "today" is the user's day.
function today(): string {
  const d = new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

// A start "counting from 1 Dec" is the balance at the end of 30 Nov, so a
// purchase later on 1 Dec counts against it.
function dayBefore(iso: string): string {
  const d = new Date(`${iso}T00:00:00Z`);
  d.setUTCDate(d.getUTCDate() - 1);
  return d.toISOString().slice(0, 10);
}

// A balance may be negative (an overdrawn current account), unlike most amounts.
const isBalance = (s: string) => s.trim() !== "" && Number.isFinite(Number(s));

const nonZero = (s: string | null) => (s != null && Number(s) !== 0 ? s : null);

// A balance change moves the Accounts list, this panel, the same-date review
// items, and the savings figures that share the calculation.
function useInvalidateBalances(accountId: number) {
  const qc = useQueryClient();
  return () => {
    for (const queryKey of [
      ["accounts"], ["account-balances", accountId], ["review"], ["savings-summary"], ["savings-history-total"], ["dashboard"],
    ]) {
      qc.invalidateQueries({ queryKey });
    }
  };
}

export function BalanceSummary({ account }: Readonly<{ account: Account }>) {
  const dateFmt = useDateFormat();
  const b = account.balance;
  if (!b) return <span className="muted">No balance yet: set a starting balance</span>;
  const difference = nonZero(b.difference);
  return (
    <span>
      <strong>{money(b.amount, account.currency)}</strong>{" "}
      <span className="muted" style={{ fontSize: "0.85rem" }}>as of {formatDate(b.as_of, dateFmt)}</span>
      <span style={{ display: "block" }}>
        {b.approximate && (
          <span className="tag tag--warn" title="Some transactions in another currency were converted at a cached exchange rate.">
            approximate
          </span>
        )}
        {b.incomplete && (
          <span className="tag tag--warn" title="Some transactions in another currency are left out until they have an exchange rate.">
            incomplete
          </span>
        )}
        {difference && (
          <span
            className="tag tag--warn"
            title="Your latest check differs from the previous balance plus the transactions between them. Adding the missing transactions clears it."
          >
            unexplained difference {money(difference, account.currency)}
          </span>
        )}
      </span>
    </span>
  );
}

export function BalanceForm({ account, onDone, fail, clearErr }: Readonly<{
  account: Account;
  onDone: () => void;
  fail: Fail;
  clearErr: () => void;
}>) {
  const invalidate = useInvalidateBalances(account.id);
  const starting = account.balance === null;
  const [amount, setAmount] = useState("");
  const [day, setDay] = useState(today());
  const [note, setNote] = useState("");

  const save = useMutation({
    mutationFn: () =>
      recordAccountBalance(account.id, {
        as_of_date: starting ? dayBefore(day) : day,
        balance: amount.trim(),
        note: note.trim() || undefined,
      }),
    onMutate: clearErr,
    onSuccess: () => { invalidate(); onDone(); },
    onError: fail,
  });

  return (
    <form
      className="form-row"
      style={{ gap: 8, alignItems: "center", flexWrap: "wrap", marginTop: 6 }}
      onSubmit={(e) => { e.preventDefault(); if (isBalance(amount) && day) save.mutate(); }}
    >
      <label className="muted">
        {starting ? "Starting balance" : "Balance"}{" "}
        <input
          inputMode="decimal"
          placeholder={account.currency}
          value={amount}
          style={{ width: 120 }}
          onChange={(e) => setAmount(e.target.value)}
          autoFocus
        />
      </label>
      <label className="muted">
        {starting ? "counting from" : "at the end of"}{" "}
        <input type="date" value={day} onChange={(e) => setDay(e.target.value)} />
      </label>
      {!starting && (
        <input placeholder="Note (optional)" maxLength={300} value={note} onChange={(e) => setNote(e.target.value)} />
      )}
      <button className="btn btn--sm" type="submit" disabled={!isBalance(amount) || !day || save.isPending}>
        {save.isPending ? "Saving…" : "Save"}
      </button>
      <button className="btn btn--sm btn--ghost" type="button" onClick={onDone}>Cancel</button>
    </form>
  );
}

function snapshotLabel(s: AccountSnapshot, isFirst: boolean): string {
  if (s.carried_forward) return "Carried forward";
  return isFirst ? "Starting balance" : "Check";
}

export function BalancePanel({ account, highlight, canWrite, fail, clearErr }: Readonly<{
  account: Account;
  highlight: string | null; // a date to pick out, from a Review Queue link
  canWrite: boolean;
  fail: Fail;
  clearErr: () => void;
}>) {
  const dateFmt = useDateFormat();
  const confirm = useConfirm();
  const invalidate = useInvalidateBalances(account.id);
  const panelRef = useRef<HTMLElement>(null);
  const [showCarried, setShowCarried] = useState(false);

  const snaps = useQuery({ queryKey: ["account-balances", account.id], queryFn: () => listAccountBalances(account.id) });
  // "Keep this one" is offered only where the Review Queue has an open same-date
  // item, so two savings deposits on one day (which raise none) aren't a choice.
  const items = useQuery({ queryKey: ["review", "open", "account"], queryFn: () => listReviewItems("open", "account") });
  const clashDates = new Set(
    (items.data ?? [])
      .filter((i) => i.item_id === account.id && i.reason.startsWith(`${SAME_DATE_REASON}:`))
      .map((i) => i.reason.slice(SAME_DATE_REASON.length + 1)),
  );

  const keep = useMutation({
    mutationFn: (id: number) => keepAccountBalance(account.id, id),
    onMutate: clearErr,
    onSuccess: invalidate,
    onError: fail,
  });
  const del = useMutation({
    mutationFn: (id: number) => deleteAccountBalance(account.id, id),
    onMutate: clearErr,
    onSuccess: invalidate,
    onError: fail,
  });

  const loaded = snaps.isSuccess;
  useEffect(() => {
    if (highlight && loaded) panelRef.current?.scrollIntoView({ behavior: "smooth", block: "center" });
  }, [highlight, loaded]);

  const rows = snaps.data ?? [];
  const carried = rows.filter((s) => s.carried_forward).length;
  const hiddenNote = carried === 1
    ? "1 carried-forward balance is hidden. "
    : `${carried} carried-forward balances are hidden. `;
  const shown = showCarried ? rows : rows.filter((s) => !s.carried_forward);
  const busy = keep.isPending || del.isPending;

  return (
    <section ref={panelRef} style={{ marginTop: 6, maxWidth: 640 }} aria-label={`Balances for ${account.name}`}>
      {snaps.isLoading && <p className="muted">Loading…</p>}
      <ul className="kv">
        {shown.map((s) => {
          const clash = !s.carried_forward && clashDates.has(s.as_of_date);
          const difference = nonZero(s.difference);
          const when = formatDate(s.as_of_date, dateFmt);
          return (
            <li
              key={s.id}
              style={{
                gap: 8,
                alignItems: "center",
                flexWrap: "wrap",
                ...(clash || s.as_of_date === highlight ? { background: "rgba(74,144,217,0.1)" } : {}),
              }}
            >
              <span className="muted">
                {when} · {snapshotLabel(s, s.id === rows[0]?.id)}
                {s.note && !s.carried_forward ? ` · ${s.note}` : ""}
              </span>
              <span className="form-row" style={{ gap: 6, alignItems: "center", whiteSpace: "nowrap" }}>
                {money(s.balance, account.currency)}
                {difference && (
                  <span className="tag tag--warn" title="This check differs from the previous balance plus the transactions between them.">
                    difference {money(difference, account.currency)}
                  </span>
                )}
                {canWrite && clash && (
                  <button
                    type="button"
                    className="btn btn--sm"
                    disabled={busy}
                    onClick={async () => {
                      if (await confirm({ message: `Keep this balance for ${when} and delete any other balance entered for that date?`, confirmLabel: "Keep this one" })) {
                        keep.mutate(s.id);
                      }
                    }}
                  >
                    Keep this one
                  </button>
                )}
                {canWrite && !s.carried_forward && (
                  <button
                    type="button"
                    className="link-btn"
                    disabled={busy}
                    onClick={async () => {
                      if (await confirm({ message: `Delete the balance for ${when}?`, confirmLabel: "Delete", danger: true })) {
                        del.mutate(s.id);
                      }
                    }}
                  >
                    Delete
                  </button>
                )}
              </span>
            </li>
          );
        })}
      </ul>
      {carried > 0 && (
        <p className="muted" style={{ fontSize: "0.85rem", margin: "4px 0 0" }}>
          {showCarried
            ? "Carried-forward balances mark how far a retention purge went, so they can't be deleted. "
            : hiddenNote}
          <button type="button" className="link-btn" onClick={() => setShowCarried((v) => !v)}>
            {showCarried ? "Hide them" : "Show"}
          </button>
        </p>
      )}
    </section>
  );
}
