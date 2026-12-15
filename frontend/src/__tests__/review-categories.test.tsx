import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { Review } from "../pages/Review";

afterEach(() => { cleanup(); vi.restoreAllMocks(); });

it("shows the proposed category and sends the member's correction to Review", async () => {
  const user = userEvent.setup();
  let saved: unknown;
  let failCategories = true;
  vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
    const url = String(input);
    let body: unknown = [];
    if (url.includes("/households")) body = { items: [{ id: 1, name: "Home" }], total: 1 };
    if (url.includes("/profiles")) body = { items: [{ id: 1, display_name: "Member", is_active: true, role: "admin" }], total: 1 };
    if (url.includes("/categories")) {
      if (failCategories) return new Response(JSON.stringify({ detail: "Category list unavailable" }), {
        status: 422, headers: { "Content-Type": "application/json" },
      });
      body = { items: [{ id: 2, name: "Food" }, { id: 3, name: "Travel" }] };
    }
    if (url.includes("/transactions?")) body = { total: saved ? 0 : 1, items: saved ? [] : [
      { id: 9, payee: "Synthetic cafe", date: "2025-04-01", amount_pence: -200, suggested_category_id: 2 },
    ] };
    if (url.includes("/transactions/9?category_review=true") && init?.method === "PATCH") {
      saved = JSON.parse(String(init.body));
    }
    return new Response(JSON.stringify(body), { headers: { "Content-Type": "application/json" } });
  });
  render(<Review />);
  await screen.findByRole("alert");
  failCategories = false;
  await user.click(screen.getByRole("button", { name: "Retry" }));
  const choice = await screen.findByRole("combobox", { name: "Category for Synthetic cafe" });
  await waitFor(() => expect((choice as HTMLSelectElement).value).toBe("2"));
  await user.selectOptions(choice, "3");
  await user.click(screen.getByRole("button", { name: "Confirm" }));
  expect(saved).toEqual({ category_id: 3 });
  await screen.findByText("All caught up");
});
