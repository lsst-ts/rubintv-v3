import {
  createPlaceholders,
  getStatusClass,
  getStatusColor,
  getStatusLabel,
} from "./detectorUtils";

// Cluster Status's worker-state styling: each known state has its own class,
// canvas colour and name. A status the page doesn't know shares the missing
// grey on the canvas, but has a class and a name of its own, so it can't be
// read as a worker that reported nothing.

test.each([
  ["free", "status-free", "#22c55e", "Free"],
  ["busy", "status-busy", "#eab308", "Busy"],
  ["queued", "status-queued", "#ef4444", "Queued"],
  ["restarting", "status-restarting", "#a163ac", "Restarting"],
  ["guest", "status-guest", "#3b82f6", "Guest payload"],
  ["missing", "status-missing", "#d1d5db", "Missing"],
  ["something-new", "status-unknown", "#d1d5db", "Unknown: something-new"],
  ["", "status-unknown", "#d1d5db", "Unknown: (blank)"],
])("%s → %s, %s, %s", (status, cls, color, label) => {
  expect(getStatusClass(status)).toBe(cls);
  expect(getStatusColor(status)).toBe(color);
  expect(getStatusLabel(status)).toBe(label);
});

test("placeholders give a set its advertised worker count, all missing", () => {
  expect(createPlaceholders(3)).toEqual({
    "0": { status: "missing" },
    "1": { status: "missing" },
    "2": { status: "missing" },
  });
  expect(createPlaceholders(0)).toEqual({});
});
