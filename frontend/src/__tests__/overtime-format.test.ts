import { describe, expect, it } from "vitest";
import { formatMultiplier } from "../lib/format";

describe("overtime rate display", () => {
  it.each([
    [1, "×0.0001"],
    [15000, "×1.50"],
    [15327, "×1.5327"],
    [19999, "×1.9999"],
    [20000, "×2.00"],
    [100000, "×10.00"],
  ] as const)("displays the saved multiplier for %i basis points", (bps, label) => {
    expect(formatMultiplier(bps)).toBe(label);
  });
});
