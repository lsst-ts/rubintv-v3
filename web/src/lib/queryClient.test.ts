import { QueryObserver } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import { ApiError } from "./api";
import { currentDayObs } from "./liveDay";
import { createQueryClient, staleTimeForDate } from "./queryClient";

// staleTime is keyed by how many OBSERVING-days ago the date is; the boundary
// must line up with day_obs (noon-UTC), not calendar-UTC midnight.
describe("staleTimeForDate", () => {
  const dayObsDate = (s: string) => new Date(s); // YYYY-MM-DD -> UTC midnight

  test("the live day_obs is treated as today across the whole night", () => {
    // At 03:00Z the current day_obs is the previous calendar date; that date
    // must still be the WebSocket-driven "today" tier (0), not "yesterday".
    const now = new Date("2026-04-10T03:00:00Z");
    expect(currentDayObs(now)).toBe("2026-04-09");
    expect(staleTimeForDate(dayObsDate("2026-04-09"), now)).toBe(0);
  });

  test("the day before the live day_obs is the yesterday tier", () => {
    const now = new Date("2026-04-10T03:00:00Z"); // day_obs 2026-04-09
    expect(staleTimeForDate(dayObsDate("2026-04-08"), now)).toBe(30 * 1000);
  });

  test("evening-UTC live day_obs is also today", () => {
    const now = new Date("2026-04-10T23:00:00Z"); // day_obs 2026-04-10
    expect(staleTimeForDate(dayObsDate("2026-04-10"), now)).toBe(0);
  });

  test("older dates fall into the week / long tiers", () => {
    const now = new Date("2026-04-10T23:00:00Z"); // day_obs 2026-04-10
    expect(staleTimeForDate(dayObsDate("2026-04-06"), now)).toBe(2 * 60 * 1000);
    expect(staleTimeForDate(dayObsDate("2026-03-01"), now)).toBe(5 * 60 * 1000);
  });
});

// The retry rule every view's queries share: one more try after a 5xx or a
// network failure, none after a 4xx. The waits between tries are stepped
// through on fake timers, however long TanStack makes them.
describe("the retry rule", () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => vi.useRealTimers());

  // Run a query whose tries end as `outcomes` say, in turn (a number is an
  // HTTP status to fail with), until it settles.
  async function run(...outcomes: (number | string | Error)[]) {
    const qc = createQueryClient();
    let tries = 0;
    const observer = new QueryObserver(qc, {
      queryKey: ["x"],
      queryFn: async () => {
        const outcome = outcomes[tries++];
        if (typeof outcome === "number") {
          throw new ApiError(outcome, `GET /x -> ${outcome}`);
        }
        if (outcome instanceof Error) throw outcome;
        return outcome;
      },
    });
    const leave = observer.subscribe(() => {});
    for (let i = 0; i < 100; i++) {
      if (observer.getCurrentResult().fetchStatus === "idle") break;
      await vi.advanceTimersByTimeAsync(1000);
    }
    const { status, data } = observer.getCurrentResult();
    leave();
    return { tries, status, data };
  }

  test("a 5xx followed by a success recovers after one retry", async () => {
    expect(await run(503, "rows")).toEqual({
      tries: 2,
      status: "success",
      data: "rows",
    });
  });

  test("a request that never got an answer is retried once too", async () => {
    expect(await run(new TypeError("Failed to fetch"), "rows")).toEqual({
      tries: 2,
      status: "success",
      data: "rows",
    });
  });

  test("a second failure is the end of it", async () => {
    expect(await run(503, 502, "rows")).toMatchObject({
      tries: 2,
      status: "error",
    });
  });

  test("a 4xx is an answer, and is not asked for again", async () => {
    expect(await run(404, "rows")).toMatchObject({ tries: 1, status: "error" });
  });
});
