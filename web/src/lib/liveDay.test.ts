import { act, renderHook } from "@testing-library/react";
import {
  cameraDataState,
  currentDayObs,
  daysBeforeLiveDay,
  useLiveDay,
} from "./liveDay";

// The tests below are only a check off UTC: on it, a day read from the
// local clock by mistake is the right one. vite.config.ts puts the run in
// Chile unless TZ names another zone; this fails if that stops taking
// effect, or if the run is put back on UTC.
test("the tests run off UTC, where a slip into local time shows", () => {
  expect(new Date("2026-01-15T12:00:00Z").getTimezoneOffset()).not.toBe(0);
});

// The observing day rolls at noon UTC (mirrors the server's
// rubintv/data/dayobs.py). These pin the boundary so the client and server
// can't drift.
describe("currentDayObs", () => {
  test("just before noon UTC is still the previous observing day", () => {
    expect(currentDayObs(new Date("2026-06-26T11:59:00Z"))).toBe("2026-06-25");
  });

  test("at noon UTC the observing day rolls over", () => {
    expect(currentDayObs(new Date("2026-06-26T12:00:00Z"))).toBe("2026-06-26");
  });

  test("evening UTC stays on the rolled-over day", () => {
    expect(currentDayObs(new Date("2026-06-26T23:30:00Z"))).toBe("2026-06-26");
  });

  test("just after midnight UTC is still that observing day", () => {
    expect(currentDayObs(new Date("2026-06-27T00:30:00Z"))).toBe("2026-06-26");
  });
});

// The stale tiers count back from the live day in observing days.
describe("daysBeforeLiveDay", () => {
  const dayObsDate = (s: string) => new Date(s); // YYYY-MM-DD -> UTC midnight

  test("the live day is 0 on both sides of midnight UTC", () => {
    const day = dayObsDate("2026-04-09");
    expect(daysBeforeLiveDay(day, new Date("2026-04-09T23:00:00Z"))).toBe(0);
    expect(daysBeforeLiveDay(day, new Date("2026-04-10T03:00:00Z"))).toBe(0);
  });

  test("it steps at noon UTC, not at midnight", () => {
    const day = dayObsDate("2026-04-09");
    expect(daysBeforeLiveDay(day, new Date("2026-04-10T11:59:00Z"))).toBe(0);
    expect(daysBeforeLiveDay(day, new Date("2026-04-10T12:00:00Z"))).toBe(1);
    expect(daysBeforeLiveDay(day, new Date("2026-04-16T12:00:00Z"))).toBe(7);
  });
});

describe("cameraDataState", () => {
  test("a camera is fresh only with data for the live day", () => {
    expect(cameraDataState(true, "2026-04-10", "2026-04-10")).toBe("fresh");
    expect(cameraDataState(true, "2026-04-09", "2026-04-10")).toBe("stale");
  });

  test("no data at all is not the same as stale", () => {
    expect(cameraDataState(true, null, "2026-04-10")).toBe("nodata");
    expect(cameraDataState(true, undefined, "2026-04-10")).toBe("nodata");
  });

  test("a camera switched off is offline, whatever its data", () => {
    expect(cameraDataState(false, "2026-04-10", "2026-04-10")).toBe("offline");
  });
});

describe("useLiveDay", () => {
  afterEach(() => vi.useRealTimers());

  test("it is the current observing day", () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-04-11T03:00:00Z"));
    const { result } = renderHook(() => useLiveDay());
    expect(result.current).toBe("2026-04-10");
  });

  test("a page left open moves on at the noon-UTC rollover", () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-04-11T11:59:30Z"));
    const { result } = renderHook(() => useLiveDay());
    expect(result.current).toBe("2026-04-10");

    act(() => vi.advanceTimersByTime(60_000));
    expect(result.current).toBe("2026-04-11");
  });

  test("a check that finds the same day re-renders nothing", () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-04-11T03:00:00Z"));
    let renders = 0;
    renderHook(() => {
      renders += 1;
      return useLiveDay();
    });
    const before = renders;
    act(() => vi.advanceTimersByTime(10 * 60_000));
    expect(renders).toBe(before);
  });

  test("every follower shares one timer, which stops with the last", () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-04-11T11:59:30Z"));
    const a = renderHook(() => useLiveDay());
    const b = renderHook(() => useLiveDay());
    expect(vi.getTimerCount()).toBe(1);

    a.unmount();
    expect(vi.getTimerCount()).toBe(1);
    // The one left is still moved on.
    act(() => vi.advanceTimersByTime(60_000));
    expect(b.result.current).toBe("2026-04-11");

    b.unmount();
    expect(vi.getTimerCount()).toBe(0);
  });
});
