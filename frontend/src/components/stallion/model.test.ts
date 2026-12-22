import { expect, it } from "vitest";
import { tariffNote } from "./model";

it("says where a line's duty rate stands against the tariff", () => {
  expect(tariffNote({ status: "mismatch", tariff_pct: 20, source: "CET 2024 tariff table" })).toBe("CET 2024 tariff table: 20%");
  expect(tariffNote({ status: "mismatch", tariff_pct: 0, source: "CET 2024 tariff table" })).toBe("CET 2024 tariff table: 0%");
  expect(tariffNote({ status: "match", tariff_pct: 20, source: "CET 2024 tariff table" })).toBe("As in CET 2024 tariff table");
  expect(tariffNote({ status: "unknown", tariff_pct: null, source: "" })).toBe("Code not in the tariff");
  expect(tariffNote({ status: "none", tariff_pct: null, source: "" })).toBe("");
  expect(tariffNote(undefined)).toBe("");
});
