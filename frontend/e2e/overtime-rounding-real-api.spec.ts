import { expect, test, type APIResponse } from "@playwright/test";

const API = process.env["FF_E2E_API"] ?? "http://localhost:8099/api/v1";

for (const width of [1280, 768, 390]) {
  test(`employer rounding and allocated overtime at ${width}px`, async ({ request, page }) => {
    test.setTimeout(90_000);
    await page.setViewportSize({ width, height: 960 });
    const headers: Record<string, string> = {};
    async function post(path: string, data?: object) {
      const response: APIResponse = await request.post(API + path, { headers, data });
      expect(response.ok(), await response.text()).toBe(true);
      return (await response.json()).id;
    }
    const hid = await post("/households", { name: `Synthetic rounding ${crypto.randomUUID()}` });
    headers["X-Household-Id"] = String(hid);
    const pid = await post("/profiles", { display_name: "Owner", role: "admin" });
    headers["X-Profile-Id"] = String(pid);
    // A new job next month has no missing historical PAYE periods.
    const now = new Date();
    const start = new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth() + 1, 1));
    const day = (offset: number) => new Date(start.getTime() + offset * 86400000)
      .toISOString().slice(0, 10);
    const monday = (8 - start.getUTCDay()) % 7;
    const emp = await post("/employments", { employer: "Test payroll", profile_id: pid,
      contracted_hours: "37.5", start_date: day(0), initial_salary: 2408250,
      initial_tax_code: "1257L", payday_rule: "last_day" });
    const path = `/employments/${emp}/overtime-entries`;
    for (const work_date of [day(monday), day(monday + 1)]) {
      const id = await post(path, { work_date, hours: "1", multiplier_bps: 15000 });
      await post(`${path}/${id}/submit`);
      await post(`${path}/${id}/approve`);
    }
    await page.addInitScript(({ hid, pid }) => {
      localStorage.setItem("ff.householdId", String(hid));
      localStorage.setItem("ff.profileId", String(pid));
    }, { hid, pid });
    await page.goto("/overtime");
    await expect(page.getByRole("region", { name: /^Week \d+, \d{4}$/ }).getByText("£37.04", { exact: true })).toBeVisible();
    await page.goto("/salary");
    await page.getByLabel("Edit Test payroll", { exact: true }).click();
    const modal = page.getByRole("dialog");
    const select = modal.getByLabel("Overtime rounding method");
    await expect(select).toHaveValue("per_entry");
    await select.selectOption("by_rate");
    await expect(modal).toContainText("half pennies rounded up");
    expect(await modal.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
    await modal.getByRole("button", { name: "Save changes" }).click();
    await expect(modal).toBeHidden();
    await page.goto("/overtime");
    const group = page.getByRole("region", { name: /^Week \d+, \d{4}$/ });
    await expect(group).toContainText("£37.05");
    await expect(group).toContainText("£18.53");
    await expect(group).toContainText("£18.52");
    await page.getByText("Approved overtime by pay month").click();
    await expect(page.locator("details").filter({ hasText: "Approved overtime" })).toContainText("£37.05");
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    await group.getByRole("button", { name: /Upgrade to 2× for/ }).first().click();
    await expect(modal).toContainText("Rounding on other entries");
    await expect(modal).toContainText("+£6.18");
    await modal.getByRole("button", { name: "Cancel" }).click();
    await group.getByRole("button", { name: "Upgrade week to 2×" }).click();
    await expect(modal).toContainText("+£12.35");
    await modal.getByRole("button", { name: "Confirm upgrade" }).click();
    await expect(group).toContainText("£49.40");
    await group.getByRole("button", { name: "Restore original rates" }).click();
    await modal.getByRole("button", { name: "Confirm restore" }).click();
    await expect(group).toContainText("£37.05");
    await page.goto("/salary");
    await page.getByLabel("Edit Test payroll", { exact: true }).click();
    await expect(select).toHaveValue("by_rate");
  });
}
