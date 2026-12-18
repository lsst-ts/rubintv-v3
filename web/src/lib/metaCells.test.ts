import { expect, test } from "vitest";
import { cellFlagClass, formatCell } from "../lib/metaCells";

test("integers render without a spurious .000 suffix", () => {
  // Regression: the old unconditional toFixed(3) rendered every JSON number
  // (incl. whole numbers) as e.g. "5.000".
  expect(formatCell(5)).toEqual({ display: "5" });
  expect(formatCell(-12)).toEqual({ display: "-12" });
  expect(formatCell(0)).toEqual({ display: "0" });
});

test("fractional values are truncated to 3dp with a full-value tooltip", () => {
  expect(formatCell(1.5)).toEqual({ display: "1.500", title: "1.5" });
  expect(formatCell(1.23456)).toEqual({ display: "1.234", title: "1.23456" });
  expect(formatCell(-0.0015)).toEqual({ display: "-0.001", title: "-0.0015" });
  expect(formatCell("0.25")).toEqual({ display: "0.250", title: "0.25" });
});

test("a value too small for three decimals is not shown as zero", () => {
  // Each of these read "0.000": the size gone, and the sign with it.
  expect(formatCell(1e-7)).toEqual({ display: "1.00e-7", title: "1e-7" });
  expect(formatCell(-0.0004)).toEqual({ display: "-4.00e-4", title: "-0.0004" });
  expect(formatCell("0.00012345")).toEqual({
    display: "1.23e-4",
    title: "0.00012345",
  });
  // Nothing was cut, so there is no fuller value to show on hover.
  expect(formatCell(1.25e-7)).toEqual({ display: "1.25e-7" });
  // The smallest value three decimals can show keeps them.
  expect(formatCell(0.001)).toEqual({ display: "0.001" });
});

test("non-numeric and empty values pass through", () => {
  expect(formatCell("lowdust")).toEqual({ display: "lowdust" });
  expect(formatCell("")).toEqual({ display: "—" });
  expect(formatCell(null)).toEqual({ display: "—" });
  expect(formatCell(undefined)).toEqual({ display: "—" });
  // A numeric string that is a whole number stays as-is.
  expect(formatCell("5")).toEqual({ display: "5" });
});

test("a row's flag tokens become cell classes; none, or only spaces, give no class", () => {
  expect(cellFlagClass("measured")).toBe("cell-measured");
  expect(cellFlagClass("  Bad  Not Done ")).toBe("cell-bad cell-not cell-done");
  expect(cellFlagClass("a/b")).toBe("cell-a-b");
  expect(cellFlagClass(null)).toBe("");
  expect(cellFlagClass(undefined)).toBe("");
  expect(cellFlagClass("   ")).toBe("");
});
