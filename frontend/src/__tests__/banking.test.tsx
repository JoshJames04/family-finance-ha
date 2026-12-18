/** #269–271: bank connection UX — empty-state connect CTA, token dialog
 * posts provider+token only, connection card actions, discovered-account
 * link/ignore, merge candidates in Review. */
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import { Banking } from "../pages/Banking";

const CONNECTION = {
  id: 7, provider: "starling", label: "Starling", status: "connected",
  scopes: "account:read transaction:read balance:read",
  last_validated_at: "2026-05-01T10:00:00Z", last_error: null,
};

const MAPPING = {
  id: 3, connection_id: 7, external_uid: "ext-1",
  external_label: "Joint Account", external_kind: "account",
  account_id: null, status: "proposed", balance_pence: 125000,
  balance_at: "2026-05-01T10:00:00Z",
};

function stubFetch(
  calls: { url: string; method: string; body: string }[],
  opts: { configured?: boolean; offline?: boolean; connections?: object[]; mappings?: object[] } = {},
) {
  return vi.spyOn(globalThis, "fetch").mockImplementation(
    (input, init) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      calls.push({ url, method, body: String(init?.body ?? "") });
      const body = url.endsWith("/uk/banks")
        ? { configured: !!opts.configured, verified: !!opts.configured && !opts.offline, statement_only: [
          { id: "ob-lloyds", name: "Lloyds", products: ["accounts"] },
        ], institutions: [
          { id: "ob-starling", name: "Starling", products: ["accounts"] },
          { id: "ob-amex", name: "American Express", products: ["cards"] },
          { id: "ob-monzo", name: "Monzo", products: ["accounts", "cards"] },
        ] }
        : url.endsWith("/uk/start") ? { url: "https://auth.truelayer.com/?state=test" }
        : url.endsWith("/uk/finish") ? { ...CONNECTION, label: "American Express", provider: "truelayer" }
        : method !== "GET"
        ? { ok: true }
        : url.includes("/api/v1/households")
          ? { items: [{ id: 1, name: "Home" }], total: 1 }
          : url.includes("/api/v1/banking/connections")
            ? opts.connections ?? []
            : url.includes("/api/v1/banking/mappings")
              ? opts.mappings ?? []
              : url.includes("/api/v1/accounts")
                ? { items: [{ id: 1, name: "Joint", type: "joint",
                    currency: "GBP", opening_balance_pence: 0,
                    opening_date: "2026-01-01", owner_profile_id: null,
                    institution_ref: null, archived: false,
                    min_balance_pence: null }], total: 1 }
                  : { items: [], total: 0 };
      return Promise.resolve(new Response(JSON.stringify(body), {
        status: 200, headers: { "Content-Type": "application/json" } }));
    });
}

describe("Banking", () => {
  afterEach(cleanup);

  it("shows the connect CTA and posts provider+token+label", async () => {
    const calls: { url: string; method: string; body: string }[] = [];
    stubFetch(calls);
    const user = userEvent.setup();
    render(<MemoryRouter><Banking /></MemoryRouter>);
    await user.click(await screen.findByRole("button", { name: /Choose a bank/ }));
    await user.click(screen.getByRole("button", { name: "Starling" }));
    await user.click(screen.getByRole("button", { name: "Connect directly to Starling" }));
    await user.type(screen.getByLabelText(/Personal access token/), "tok_test_123");
    await user.type(screen.getByLabelText("Label"), "Joint");
    await user.click(screen.getByRole("button", { name: "Connect" }));
    await waitFor(() => {
      const c = calls.find((x) =>
        x.method === "POST" && x.url.endsWith("/banking/connections"));
      expect(c).toBeDefined();
      const body = JSON.parse(c!.body);
      expect(body).toEqual({ provider: "starling", token: "tok_test_123", label: "Joint" });
    });
  });

  it("submits a read-only UK session only to the chosen provider and clears it on close", async () => {
    const calls: { url: string; method: string; body: string }[] = [];
    stubFetch(calls);
    const user = userEvent.setup();
    render(<MemoryRouter><Banking /></MemoryRouter>);
    const connect = await screen.findByRole("button", { name: /Choose a bank/ });
    await user.click(connect);
    await user.click(screen.getByRole("button", { name: /Enable Banking session/ }));
    expect(screen.queryByLabelText(/Personal access token/)).toBeNull();
    await user.type(screen.getByLabelText("Application ID"), "app");
    await user.type(screen.getByLabelText("Authorised session ID"), "session");
    const key = new File(["synthetic"], "app.pem");
    Object.defineProperty(key, "text", { value: async () => "synthetic" });
    await user.upload(screen.getByLabelText("Application RSA key"), key);
    expect(screen.getByRole<HTMLButtonElement>("button", {name: "Connect"}).disabled).toBe(false);
    await user.click(screen.getByRole("button", { name: "Connect" }));
    await waitFor(() => {
      const body = JSON.parse(calls.find((c) =>
        c.method === "POST" && c.url.endsWith("/banking/connections"))!.body);
      expect(body.provider).toBe("enable_banking");
      expect(JSON.parse(body.token)).toEqual({ application: "app", session: "session", key: "synthetic" });
    });
    await user.click(await screen.findByRole("button", { name: /Choose a bank/ }));
    await user.click(screen.getByRole("button", { name: "Starling" }));
    await user.click(screen.getByRole("button", { name: "Connect directly to Starling" }));
    expect(screen.getByLabelText<HTMLInputElement>(/Personal access token/).value).toBe("");
  });

  it("finds banks by name or alias and offers statement import before setup", async () => {
    const calls: { url: string; method: string; body: string }[] = [];
    stubFetch(calls);
    const user = userEvent.setup();
    render(<MemoryRouter><Banking /></MemoryRouter>);
    await user.click(await screen.findByRole("button", { name: /Choose a bank/ }));
    await user.type(screen.getByLabelText("Search banks"), "Amex");
    expect(screen.queryByRole("button", { name: "Monzo" })).toBeNull();
    await user.click(await screen.findByRole("button", { name: "American Express" }));
    expect(screen.getByText("Recommended · Statement import")).toBeTruthy();
    expect(screen.queryByLabelText("Client secret")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Set up UK Open Banking" }));
    expect(screen.getByLabelText("Client secret")).toBeTruthy();
    expect(screen.getByRole("link", { name: "Import a statement" }).getAttribute("href"))
      .toBe("/transactions?import=statement");
    expect(calls.filter(c => c.method === "POST")).toHaveLength(0);
  });

  it("prefers direct access over verified Open Banking and keeps Monzo on consent", async () => {
    const calls: { url: string; method: string; body: string }[] = [];
    stubFetch(calls, { configured: true });
    const user = userEvent.setup();
    render(<MemoryRouter><Banking /></MemoryRouter>);
    await user.click(await screen.findByRole("button", { name: /Choose a bank/ }));
    await user.click(await screen.findByRole("button", { name: "Starling" }));
    expect(await screen.findByText("Recommended · Direct connection")).toBeTruthy();
    expect(await screen.findByText("Alternative · Open Banking")).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "Back" }));
    await user.click(screen.getByRole("button", { name: "Monzo" }));
    expect(screen.getByText("Recommended · Open Banking")).toBeTruthy();
    expect(screen.getByText(/Monzo reserves/)).toBeTruthy();
    expect(screen.queryByText(/Connect directly/)).toBeNull();
    expect(screen.getByRole("button", { name: "Connect credit cards" })).toBeTruthy();
    expect(calls.filter(c => c.method === "POST")).toHaveLength(0);
  });

  it.each([false, true])("never starts consent from catalogue data (offline %s)", async offline => {
    const calls: { url: string; method: string; body: string }[] = [];
    stubFetch(calls, { configured: true, offline });
    const user = userEvent.setup();
    render(<MemoryRouter><Banking /></MemoryRouter>);
    await user.click(await screen.findByRole("button", { name: /Choose a bank/ }));
    await user.type(screen.getByLabelText("Search banks"), offline ? "Monzo" : "Halifax");
    await user.click(await screen.findByRole("button", { name: offline ? "Monzo" : "Lloyds" }));
    expect(screen.getByText("Recommended · Statement import")).toBeTruthy();
    expect(screen.queryByRole("button", { name: /Connect (bank accounts|credit cards)/ })).toBeNull();
    expect(screen.getByRole("link", { name: "Import a statement" })).toBeTruthy();
    expect(calls.filter(c => c.method === "POST")).toHaveLength(0);
  });

  it("starts consent only for the chosen credit card and finishes with bound state", async () => {
    const calls: { url: string; method: string; body: string }[] = [];
    stubFetch(calls, { configured: true });
    const user = userEvent.setup();
    render(<MemoryRouter><Banking /></MemoryRouter>);
    await user.click(await screen.findByRole("button", { name: /Choose a bank/ }));
    await user.click(await screen.findByRole("button", { name: "American Express" }));
    expect(screen.queryByText("Connect bank accounts")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Connect credit cards" }));
    const start = calls.find(c => c.url.endsWith("/uk/start"))!;
    expect(JSON.parse(start.body)).toEqual({ bank: "ob-amex", product: "cards", connection_id: null });
    const address = "https://console.truelayer.com/redirect-page?code=single&state=test";
    const input = await screen.findByLabelText<HTMLInputElement>("TrueLayer return address");
    expect(input.type).toBe("password");
    await user.type(input, address);
    await user.click(screen.getByRole("button", { name: "Finish connection" }));
    const finish = calls.find(c => c.url.endsWith("/uk/finish"))!;
    expect(JSON.parse(finish.body)).toEqual({ state: "test", redirect: address });
    expect(calls.every(c => !c.url.includes("single"))).toBe(true);
  });

  it("renders a connection with status and fires sync", async () => {
    const calls: { url: string; method: string; body: string }[] = [];
    stubFetch(calls, { connections: [CONNECTION] });
    const user = userEvent.setup();
    render(<MemoryRouter><Banking /></MemoryRouter>);
    await screen.findByText("Connected");
    await user.click(screen.getByLabelText("Sync starling"));
    await waitFor(() => expect(calls.some((c) =>
      c.method === "POST" && c.url.endsWith("/connections/7/sync"))).toBe(true));
  });

  it("links a proposed mapping to an existing account", async () => {
    const calls: { url: string; method: string; body: string }[] = [];
    stubFetch(calls, { connections: [CONNECTION], mappings: [MAPPING] });
    const user = userEvent.setup();
    render(<MemoryRouter><Banking /></MemoryRouter>);
    await screen.findByText("Joint Account");
    await user.selectOptions(screen.getByLabelText("Link Joint Account to"), "1");
    await user.click(screen.getByRole("button", { name: "Link Joint Account" }));
    await waitFor(() => {
      const c = calls.find((x) =>
        x.method === "POST" && x.url.endsWith("/mappings/3/link"));
      expect(c).toBeDefined();
      expect(JSON.parse(c!.body).account_id).toBe(1);
    });
  });

  it("create-account and ignore hit their endpoints", async () => {
    const calls: { url: string; method: string; body: string }[] = [];
    stubFetch(calls, { connections: [CONNECTION], mappings: [MAPPING] });
    const user = userEvent.setup();
    render(<MemoryRouter><Banking /></MemoryRouter>);
    await screen.findByText("Joint Account");
    // Proposed rows carry a Mine/Joint picker for the minted account.
    await user.selectOptions(
      screen.getByLabelText("New account type for Joint Account"),
      "joint");
    await user.click(screen.getByRole("button", { name: "Create account for Joint Account" }));
    await waitFor(() => {
      const c = calls.find((x) => x.url.endsWith("/mappings/3/link"));
      const body = JSON.parse(c!.body);
      expect(body.create_account).toBe(true);
      expect(body.account_type).toBe("joint");
    });
    await user.click(screen.getByRole("button", { name: "Ignore Joint Account" }));
    await waitFor(() => expect(calls.some((c) =>
      c.method === "POST" && c.url.endsWith("/mappings/3/ignore"))).toBe(true));
  });

  it("un-ignores an ignored mapping back to proposed", async () => {
    const calls: { url: string; method: string; body: string }[] = [];
    stubFetch(calls, {
      connections: [CONNECTION],
      mappings: [{ ...MAPPING, status: "ignored" }],
    });
    const user = userEvent.setup();
    render(<MemoryRouter><Banking /></MemoryRouter>);
    await screen.findByText("Joint Account");
    await user.click(screen.getByRole("button",
      { name: "Propose Joint Account again" }));
    await waitFor(() => expect(calls.some((c) =>
      c.method === "POST" && c.url.endsWith("/mappings/3/unignore"))).toBe(true));
  });
});
