import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { Energy } from "../pages/Energy";

vi.mock("../api/hooks", () => ({ useReady: () => true }));
afterEach(() => { cleanup(); vi.restoreAllMocks(); });

it.each(["reading", "tariff"])("allows a second %s save", async kind => {
  const saves: { wh?: number }[] = [];
  vi.spyOn(globalThis, "fetch").mockImplementation(async (url, init) => {
    if (init?.method === "POST") saves.push(JSON.parse(String(init.body)));
    const data = String(url).includes("/config") ? {} : [];
    return new Response(JSON.stringify(data), { headers: { "Content-Type": "application/json" } });
  });
  const user = userEvent.setup();
  render(<Energy />);
  for (const value of ["8.25", "9.5"]) {
    await user.click(screen.getByRole("button", { name: "Add " + kind }));
    if (kind === "reading") await user.type(screen.getByRole("textbox", {name: /electricity used that day/i}), value);
    else {
      await user.type(screen.getByLabelText(/unit rate/i), value);
      await user.type(screen.getByLabelText(/standing charge/i), "0.50");
    }
    await user.click(screen.getByRole("button", { name: "Save " + kind }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  }
  expect(saves).toHaveLength(2);
  if (kind === "reading") expect(saves.map(body => body.wh)).toEqual([8250, 9500]);
});

it("distinguishes a failed tariff read from an empty tariff history", async () => {
  vi.spyOn(globalThis, "fetch").mockImplementation(async url =>
    String(url).includes("/tariffs") ? new Response(null, {status: 403})
      : new Response(JSON.stringify(String(url).includes("/config") ? {} : []),
          {headers: {"Content-Type":"application/json"}}));
  render(<Energy />);
  await screen.findByText(/403/);
  expect(screen.queryByText("No tariffs")).toBeNull();
  expect(screen.queryByText(/Set up energy tracking/)).toBeNull();
});

it("shows imported daily usage without a tariff and lets the user unlink the meter", async () => {
  const saves: unknown[] = [];
  const config = { meter_entity: "sensor.grid", auto_link: true, discovery_status: "ready" };
  const today = new Date();
  const day = [today.getFullYear(), String(today.getMonth() + 1).padStart(2, "0"), String(today.getDate()).padStart(2, "0")].join("-");
  vi.spyOn(globalThis, "fetch").mockImplementation(async (url, init) => {
    if (init?.method === "PATCH") saves.push(JSON.parse(String(init.body)));
    const data = String(url).endsWith("/config") ? config
      : String(url).endsWith("/readings") ? [{ date: day, wh: 5500, source: "ha_statistics" }] : [];
    return new Response(JSON.stringify(data), { headers: { "Content-Type": "application/json" } });
  });
  const user = userEvent.setup();
  render(<Energy />);
  await screen.findByRole("img", { name: /daily electricity use/i });
  await user.click(screen.getByRole("button", { name: "Manage meter" }));
  await user.selectOptions(screen.getByLabelText("Meter connection"), "off");
  await user.click(screen.getByRole("button", { name: "Save meter" }));
  await waitFor(() => expect(saves).toEqual([{ mode: "off" }]));
});
