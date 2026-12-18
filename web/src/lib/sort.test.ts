import { describe, it, expect } from "vitest";
import {
  sortSeqNums,
  nextSort,
  isSortableKey,
  sortColForKey,
  type SortState,
} from "./sort";
import { SEQ_COL } from "./filters";
import type { Metadata } from "./types";

const meta: Metadata = {
  "10": { exptime: "30", filter: "g", note: "alpha" },
  "11": { exptime: "5", filter: "r", note: "" },
  "12": { exptime: "30.5", filter: "i" }, // no note
  "13": { exptime: "—", filter: "g", note: "beta" }, // blank exptime
};

describe("isSortableKey / sortColForKey", () => {
  it("recognises seq and metadata columns as sortable", () => {
    expect(isSortableKey("seq")).toBe(true);
    expect(isSortableKey("meta:exptime")).toBe(true);
    expect(isSortableKey("ch:HSC")).toBe(false);
    expect(isSortableKey("viewer")).toBe(false);
  });
  it("maps column keys to sort columns", () => {
    expect(sortColForKey("seq")).toBe(SEQ_COL);
    expect(sortColForKey("meta:exptime")).toBe("exptime");
    expect(sortColForKey("ch:HSC")).toBeNull();
  });
});

describe("sortSeqNums", () => {
  const seqs = [13, 12, 11, 10];

  it("returns the input unchanged when sort is null (default order)", () => {
    expect(sortSeqNums(seqs, meta, null)).toEqual(seqs);
  });

  it("sorts the seq column numerically in both directions", () => {
    expect(sortSeqNums(seqs, meta, { col: SEQ_COL, dir: "asc" })).toEqual([
      10, 11, 12, 13,
    ]);
    expect(sortSeqNums(seqs, meta, { col: SEQ_COL, dir: "desc" })).toEqual([
      13, 12, 11, 10,
    ]);
  });

  it("sorts a numeric metadata column numerically (not lexically)", () => {
    // exptime: 10→30, 11→5, 12→30.5, 13→blank. Blank sinks last in both dirs.
    expect(sortSeqNums(seqs, meta, { col: "exptime", dir: "asc" })).toEqual([
      11, 10, 12, 13,
    ]);
    expect(sortSeqNums(seqs, meta, { col: "exptime", dir: "desc" })).toEqual([
      12, 10, 11, 13,
    ]);
  });

  it("sorts decimals and negatives by value", () => {
    // What reading the cells as text with digits in gets wrong: it puts -2
    // before -10 and 0.3 before 0.25. Seeing and airmass are such columns.
    const m: Metadata = {
      "1": { seeing: "-2" },
      "2": { seeing: "-10" },
      "3": { seeing: "0.3" },
      "4": { seeing: "0.25" },
      "5": { seeing: "12" },
    };
    const all = [1, 2, 3, 4, 5];
    expect(sortSeqNums(all, m, { col: "seeing", dir: "asc" })).toEqual([
      2, 1, 4, 3, 5,
    ]);
    expect(sortSeqNums(all, m, { col: "seeing", dir: "desc" })).toEqual([
      5, 3, 4, 1, 2,
    ]);
  });

  it("sorts by value a column that holds a number in exponent form", () => {
    // 5e-7 prints as "5e-7"; taken for text, it sent the whole column to a
    // text sort, which ignores the sign and reads 0.12 as "twelve".
    const m = {
      "1": { ellip: -1 },
      "2": { ellip: 0.5 },
      "3": { ellip: 0.12 },
      "4": { ellip: 5e-7 },
      "5": { ellip: "2e1" },
      "6": { ellip: -2 },
    } as unknown as Metadata;
    const all = [1, 2, 3, 4, 5, 6];
    expect(sortSeqNums(all, m, { col: "ellip", dir: "asc" })).toEqual([
      6, 1, 4, 3, 2, 5,
    ]);
    expect(sortSeqNums(all, m, { col: "ellip", dir: "desc" })).toEqual([
      5, 2, 3, 4, 1, 6,
    ]);
  });

  it("sorts a string column case-insensitively, blanks last", () => {
    // note: 10→alpha, 11→"", 12→missing, 13→beta. Blanks (11,12) keep their
    // input order, which is 12 before 11.
    expect(sortSeqNums(seqs, meta, { col: "note", dir: "asc" })).toEqual([
      10, 13, 12, 11,
    ]);
    expect(sortSeqNums(seqs, meta, { col: "note", dir: "desc" })).toEqual([
      13, 10, 12, 11,
    ]);
  });

  it("is stable for ties (equal keys keep input order)", () => {
    // filter g appears for 10 and 13; input order is 13 before 10.
    const byFilter = sortSeqNums(seqs, meta, { col: "filter", dir: "asc" });
    expect(byFilter.indexOf(13)).toBeLessThan(byFilter.indexOf(10));
  });

  it("does not mutate the input array", () => {
    const input = [13, 12, 11, 10];
    sortSeqNums(input, meta, { col: SEQ_COL, dir: "asc" });
    expect(input).toEqual([13, 12, 11, 10]);
  });
});

describe("nextSort", () => {
  it("starts a fresh column at descending", () => {
    expect(nextSort(null, "exptime")).toEqual({ col: "exptime", dir: "desc" });
    expect(nextSort({ col: "filter", dir: "asc" }, "exptime")).toEqual({
      col: "exptime",
      dir: "desc",
    });
  });
  it("cycles desc → asc → off for the active column", () => {
    const desc: SortState = { col: "exptime", dir: "desc" };
    const asc = nextSort(desc, "exptime");
    expect(asc).toEqual({ col: "exptime", dir: "asc" });
    expect(nextSort(asc, "exptime")).toBeNull();
  });
});
