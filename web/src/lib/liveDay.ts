import { useSyncExternalStore } from "react";

// The live day: the one observing day whose data is still arriving, and the
// app's only definition of it. It is the current observing day (day_obs),
// which rolls over at noon UTC. That is the day the server lists every
// second (rubintv/data/dayobs.py:get_current_day_obs); the two must agree.
//
// Everything that calls a day "live", "tonight" or "today" asks here: the
// date chip, the date picker's today, the Channels strip, All Sky's tag, a
// Location card's label and the cache's stale tiers.
//
// The live day is not the newest day with data (calendar.dates[0]). That is
// the day a view opens on and follows, and it is a different day from noon
// UTC until the new day's first exposure, and for as long as a camera is
// idle. A view that tests for it is asking "is this the latest data", so it
// names the test "newest" and makes no claim that the day is live.
//
// Whether the page is in fact receiving the live day's data is a separate
// matter again: that is the tab's connection (useLive().disconnected).

const HOUR_MS = 60 * 60 * 1000;
const DAY_MS = 24 * HOUR_MS;

/**
 * The current observing day (day_obs) as an ISO `YYYY-MM-DD` string.
 *
 * The observing day runs noon UTC to noon UTC, so it is the UTC date of
 * `now − 12h`. Pure: components read it through useLiveDay, which also moves
 * them on at the rollover.
 */
export function currentDayObs(now: Date = new Date()): string {
  return new Date(now.getTime() - 12 * HOUR_MS).toISOString().slice(0, 10);
}

/**
 * How many observing days `date` lies before the live day: 0 for the live
 * day, 1 for the day before it. `date` is a day_obs as the UTC midnight its
 * YYYY-MM-DD string parses to.
 */
export function daysBeforeLiveDay(date: Date, now: Date = new Date()): number {
  return Math.round((Date.parse(currentDayObs(now)) - date.getTime()) / DAY_MS);
}

// How often an open page checks whether the observing day has moved on. The
// day is read from the clock at every render besides, so this only bounds
// how late a page that is otherwise idle turns at noon UTC.
const ROLLOVER_CHECK_MS = 60_000;

// One timer for the page, however many components follow the day, running
// only while some do.
const followers = new Set<() => void>();
let timer: ReturnType<typeof setInterval> | undefined;

function follow(notify: () => void): () => void {
  followers.add(notify);
  timer ??= setInterval(
    () => followers.forEach((n) => n()),
    ROLLOVER_CHECK_MS,
  );
  return () => {
    followers.delete(notify);
    if (followers.size === 0) {
      clearInterval(timer);
      timer = undefined;
    }
  };
}

const readLiveDay = () => currentDayObs();

/**
 * The live day, for a component: it re-renders when the observing day rolls
 * over, so a page left open across noon UTC doesn't keep calling yesterday
 * live. Compare a date with it (`date === liveDay`) to ask whether that date
 * is the live day; an unset date ("") never is.
 */
export function useLiveDay(): string {
  return useSyncExternalStore(follow, readLiveDay);
}

/**
 * Freshness of a camera, for its card on the Location page:
 *   - "offline" — the camera is disabled in config (online === false).
 *   - "fresh"   — online and has data for the live day.
 *   - "stale"   — online, has data, but its newest is from an earlier day.
 *   - "nodata"  — online but has never had any data (latest_date is null).
 *
 * "stale" and "nodata" are kept distinct: a stale camera has fallen behind
 * but has history to show, whereas a nodata camera has nothing at all. The
 * API already tells them apart — `latest_date` is a concrete YYYY-MM-DD for
 * the former and null for the latter.
 *
 * `latestDate` is the camera's most recent day with data (YYYY-MM-DD) from the
 * location payload, or null/undefined when it has none.
 */
export type CameraDataState = "offline" | "fresh" | "stale" | "nodata";

export function cameraDataState(
  online: boolean,
  latestDate: string | null | undefined,
  liveDay: string,
): CameraDataState {
  if (!online) return "offline";
  if (!latestDate) return "nodata";
  return latestDate === liveDay ? "fresh" : "stale";
}
