import {
  hasAged,
  isStale,
  RETURN_GRACE_MS,
  roughAge,
  STALE_AFTER_MS,
  utcClock,
} from "./lastPoll";

test("utcClock is HH:MM:SS in UTC, zero-padded", () => {
  expect(utcClock(Date.UTC(2026, 10, 20, 4, 5, 6))).toBe("04:05:06");
});

test("roughAge counts seconds, then minutes, hours and days", () => {
  expect(roughAge(-5)).toBe("0 s");
  expect(roughAge(45_000)).toBe("45 s");
  expect(roughAge(89_400)).toBe("89 s");
  expect(roughAge(90_000)).toBe("1 min");
  expect(roughAge(12 * 60_000)).toBe("12 min");
  expect(roughAge(90 * 60_000)).toBe("1 h");
  expect(roughAge(5 * 3_600_000)).toBe("5 h");
  expect(roughAge(47 * 3_600_000)).toBe("47 h");
  expect(roughAge(48 * 3_600_000)).toBe("2 d");
  expect(roughAge(9.5 * 86_400_000)).toBe("9 d");
});

test("hasAged is true once roughAge would say a second or more", () => {
  expect(hasAged(-5)).toBe(false);
  expect(hasAged(499)).toBe(false);
  expect(hasAged(500)).toBe(true);
  expect(hasAged(60_000)).toBe(true);
});

test("isStale waits for a tab just back in view to hear the status", () => {
  const T = Date.UTC(2026, 10, 20, 15, 0, 0);
  // Last heard a minute ago: before any of the returns to view below.
  const old = { at: T - 90_000, heardAt: T - 60_000 };
  // In view all along: an old time is stale, a recent one isn't.
  expect(isStale(old, T, 0)).toBe(true);
  expect(isStale({ ...old, at: T - STALE_AFTER_MS }, T, 0)).toBe(false);
  // Back in view a second ago, nothing heard since: not judged yet.
  expect(isStale(old, T, T - 1000)).toBe(false);
  // Heard since coming back, and still old: stale.
  expect(isStale({ ...old, heardAt: T - 500 }, T, T - 1000)).toBe(true);
  // Nothing heard for the whole wait: the server isn't answering.
  expect(isStale(old, T, T - RETURN_GRACE_MS)).toBe(false);
  expect(isStale(old, T, T - RETURN_GRACE_MS - 1)).toBe(true);
});
