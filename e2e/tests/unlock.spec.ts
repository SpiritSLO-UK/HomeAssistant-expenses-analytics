import { test, expect } from "@playwright/test";

test("unlock shows access and retry advice, then refreshes a stale lock", async ({ page }) => {
  let locked = true;
  await page.route("**/api/security/status", (route) => route.fulfill({ json: { locked } }));
  const replies = [
    { status: 403, detail: "Ask a Home Assistant administrator to unlock the database." },
    { status: 429, detail: "Too many failed attempts. Try again in a minute." },
    { status: 409, detail: "The database is already unlocked." },
  ];
  await page.route("**/api/security/unlock", (route) => {
    const reply = replies.shift();
    if (!reply) throw new Error("Unexpected unlock attempt");
    const { status, detail } = reply;
    if (status === 409) locked = false;
    return route.fulfill({ status, json: { detail } });
  });

  await page.goto("/");
  const submit = page.getByRole("button", { name: "Unlock", exact: true });
  await page.getByPlaceholder("Passphrase", { exact: true }).fill("test");
  await submit.click();
  await expect(page.getByText(/Ask a Home Assistant administrator/)).toBeVisible();
  await submit.click();
  await expect(page.getByText(/Try again in a minute/)).toBeVisible();
  await submit.click();
  await expect(page.getByRole("heading", { name: "Dashboard" }).first()).toBeVisible();
});
