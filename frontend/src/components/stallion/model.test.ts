import { describe, expect, it } from "vitest";
import { ratesFor, tariffNote } from "./model";

describe("rates taken from the tariff", () => {
  it("never turns an unknown or unconfirmed code into 0% duty", () => {
    expect(ratesFor({ duty_rate: 0, unknown: true })).toEqual({});
    expect(ratesFor({ duty_rate: 0.2, unconfirmed: true })).toEqual({});
  });
  it("keeps fractions and a real 0%", () => {
    expect(ratesFor({ duty_rate: 0.025, exemption_class: "none" })).toEqual({ duty_pct: 2.5, vat_pct: 12.5 });
    expect(ratesFor({ duty_rate: 0, exemption_class: "none" }).duty_pct).toBe(0);
  });
  it("names the tariff and its rate when a line disagrees", () => {
    expect(tariffNote({ status: "mismatch", tariff_pct: 20, source: "CET 2024 tariff table" })).toBe("CET 2024 tariff table: 20%");
    expect(tariffNote({ status: "unknown", tariff_pct: null, source: "" })).toBe("Code not in the tariff");
  });
});
