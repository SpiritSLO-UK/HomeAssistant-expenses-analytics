import { test, expect, type APIRequestContext, type Page } from "@playwright/test";
import { gotoPage } from "./helpers";

// Running balances on the Accounts page (GitHub #571). Each test makes its own
// E2E-prefixed account through the API and sweeps it afterwards: its
// transactions and balances first, because an account with data can't be
// deleted. So the demo database ends each run as it started. Amounts are checked
// without the currency symbol, which follows the household's base currency.

const RUN = `E2E-bal-${Date.now().toString(36)}`;
const CLASH_DATE = "2026-11-30";
const START_DATE = "2026-11-30"; // starting balances set through the API count from 1 Dec

async function createAccount(request: APIRequestContext, suffix: string, accountType: string) {
  const name = `${RUN}-${suffix}`;
  const res = await request.post("/api/accounts", { data: { name, account_type: accountType } });
  expect(res.ok()).toBeTruthy();
  return { id: ((await res.json()) as { id: number }).id, name };
}

function accountRow(page: Page, name: string) {
  return page.getByRole("article", { name });
}

async function setStart(request: APIRequestContext, accountId: number, balance: string) {
  const res = await request.post(`/api/accounts/${accountId}/balances`, { data: { as_of_date: START_DATE, balance } });
  expect(res.status()).toBe(201);
}

test.describe("accounts: running balances (self-cleaning)", () => {
  test.afterEach(async ({ request }) => {
    const rules = (await (await request.get("/api/rules")).json()) as Array<{ id: number; condition_value: string }>;
    for (const r of rules.filter((x) => x.condition_value.startsWith(RUN))) {
      await request.delete(`/api/rules/${r.id}`);
    }
    const txns = (await (await request.get(`/api/transactions?search=${RUN}&limit=100`)).json()) as {
      items: Array<{ id: number; description_raw: string }>;
    };
    for (const t of txns.items.filter((x) => x.description_raw.startsWith(RUN))) {
      await request.delete(`/api/transactions/${t.id}`);
    }
    const accounts = (await (await request.get("/api/accounts")).json()) as Array<{ id: number; name: string }>;
    for (const a of accounts.filter((x) => x.name.startsWith(RUN))) {
      const snaps = (await (await request.get(`/api/accounts/${a.id}/balances`)).json()) as Array<{ id: number }>;
      for (const s of snaps) await request.delete(`/api/accounts/${a.id}/balances/${s.id}`);
      await request.delete(`/api/accounts/${a.id}`);
    }
  });

  test("a starting balance drops when a cash purchase is added", async ({ page, request }, testInfo) => {
    const account = await createAccount(request, "wallet", "cash");
    await gotoPage(page, { route: "/accounts", heading: "Accounts" });
    const row = accountRow(page, account.name);
    await expect(row).toContainText("No balance yet");

    // Counting from today (the default), so a purchase today counts against it.
    await row.getByRole("button", { name: "Set starting balance" }).click();
    await row.getByLabel("Starting balance").fill("50");
    await row.getByRole("button", { name: "Save" }).click();
    await expect(row).toContainText("50.00");

    const description = `${RUN}-coffee`;
    await gotoPage(page, { route: "/transactions", heading: "Transactions" });
    await page.getByRole("button", { name: "➕ Add transaction" }).click();
    await page.getByLabel("Amount").fill("4.50");
    await page.getByLabel("Description").fill(description);
    await page.getByLabel("Account", { exact: true }).selectOption({ label: account.name });
    await page.getByRole("button", { name: "Add transaction", exact: true }).click();
    await expect(page.getByText(`Added ${description}`)).toBeVisible();

    await gotoPage(page, { route: "/accounts", heading: "Accounts" });
    await expect(row).toContainText("45.50");
    await testInfo.attach("accounts-balance-after-purchase", { body: await row.screenshot(), contentType: "image/png" });
  });

  test("two balances on one date: keep the earlier one from the Review Queue", async ({ page, request }, testInfo) => {
    const account = await createAccount(request, "current", "current_account");
    for (const balance of ["100.00", "120.00"]) {
      const res = await request.post(`/api/accounts/${account.id}/balances`, { data: { as_of_date: CLASH_DATE, balance } });
      expect(res.status()).toBe(201);
    }

    await gotoPage(page, { route: "/review", heading: "Review Queue" });
    const link = page.locator(`a[href*="balances=${account.id}&date=${CLASH_DATE}"]`);
    // The innermost element holding both the label and the link is the item's row.
    const item = page.locator("div").filter({ has: link }).filter({ hasText: "Two balances on one date" }).last();
    await expect(item).toBeVisible();
    await testInfo.attach("review-queue-same-date-item", { body: await item.screenshot(), contentType: "image/png" });
    await link.click();

    const panel = page.getByRole("region", { name: `Balances for ${account.name}` });
    await expect(panel.getByRole("button", { name: "Keep this one" })).toHaveCount(2);
    await testInfo.attach("balances-panel-same-date", { body: await panel.screenshot(), contentType: "image/png" });

    await panel.getByRole("listitem").filter({ hasText: "100.00" }).getByRole("button", { name: "Keep this one" }).click();
    await page.getByRole("dialog").getByRole("button", { name: "Keep this one" }).click();

    await expect(panel.getByRole("listitem")).toHaveCount(1);
    await expect(panel).toContainText("100.00");
    await expect(panel.getByRole("button", { name: "Keep this one" })).toHaveCount(0);
    await expect(accountRow(page, account.name)).toContainText("100.00");
    const open = (await (await request.get("/api/review?status=open&item_type=account")).json()) as Array<{
      item_id: number;
    }>;
    expect(open.filter((i) => i.item_id === account.id)).toHaveLength(0);
  });

  test("an ATM withdrawal marked as a transfer into Cash adds to the cash balance", async ({ page, request }, testInfo) => {
    const bank = await createAccount(request, "bank", "current_account");
    const cash = await createAccount(request, "cash", "cash");
    await setStart(request, bank.id, "1000.00");
    await setStart(request, cash.id, "20.00");
    const description = `${RUN}-ATM WITHDRAWAL`;
    const created = await request.post("/api/transactions", {
      data: { description, amount: "100.00", direction: "debit", account_id: bank.id },
    });
    expect(created.status()).toBe(201);

    await gotoPage(page, { route: "/transactions", heading: "Transactions" });
    await page.getByPlaceholder("Search description / merchant").fill(description);
    const row = page.locator("tr.txn-row").filter({ hasText: description });
    await expect(row).toHaveCount(1);
    await row.locator("button.txn-row__toggle").click();
    const picker = page.locator("tr.txn-detail").getByLabel("Transfer into");
    await Promise.all([
      page.waitForResponse((r) => r.url().includes("/api/transactions/") && r.request().method() === "PATCH"),
      picker.selectOption({ label: cash.name }),
    ]);
    await expect(row.locator(".tag", { hasText: "transfer" })).toBeVisible();
    const field = page.locator("tr.txn-detail .txn-detail__field").filter({ has: page.getByLabel("Transfer into") });
    await testInfo.attach("transfer-into-cash-picker", { body: await field.screenshot(), contentType: "image/png" });

    // The withdrawal already counted on the bank account; now it also adds to Cash.
    await gotoPage(page, { route: "/accounts", heading: "Accounts" });
    await expect(accountRow(page, cash.name)).toContainText("120.00");
    await expect(accountRow(page, bank.name)).toContainText("900.00");
  });

  test("a transfer rule can name the account it transfers into", async ({ page, request }, testInfo) => {
    const cash = await createAccount(request, "rule-cash", "cash");
    await gotoPage(page, { route: "/rules", heading: "Rules" });
    const card = page.locator(".card").filter({ has: page.getByRole("heading", { name: "New rule" }) });
    await card.getByPlaceholder("value").fill(`${RUN}-ATM`);
    await card.locator("select", { has: page.locator('option[value="mark_transfer"]') }).selectOption("mark_transfer");
    await card.getByLabel("Transfer into").selectOption({ label: `into ${cash.name}` });
    await testInfo.attach("transfer-rule-form", { body: await card.screenshot(), contentType: "image/png" });
    await card.getByRole("button", { name: "Create rule" }).click();
    await expect(page.getByText(`→ mark transfer into: ${cash.name}`)).toBeVisible();
  });
});
