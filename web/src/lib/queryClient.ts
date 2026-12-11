import { QueryClient } from "@tanstack/react-query";
import { ApiError } from "./api";
import { daysBeforeLiveDay } from "./liveDay";

// Centralised TanStack Query config. The date-tiered staleTime strategy
// (Appendix A of the design doc) lives here so every view shares it.
//
// Historical data is MUTABLE — yesterday churns as analysis backlogs clear,
// and older dates can still gain/lose fields — so nothing is cached forever
// except static config. stale-while-revalidate everywhere: show cached data
// instantly, refetch in the background.

const SECOND = 1000;
const MINUTE = 60 * SECOND;

/** staleTime for camera/metadata data, by how many days ago the date is.
 *
 * "days ago" is counted in observing days back from the live day (see
 * lib/liveDay), not in calendar-UTC days from the wall clock: the live day
 * must be tier 0 for the whole night, and by the calendar it would become
 * "yesterday" at 00:00Z, for the bulk of observing. `date` is a UTC-midnight
 * Date parsed from a YYYY-MM-DD day_obs string (how every caller builds it). */
export function staleTimeForDate(date: Date, now: Date = new Date()): number {
  const daysAgo = daysBeforeLiveDay(date, now);
  if (daysAgo <= 0) return 0; // today: WebSocket-driven
  if (daysAgo <= 1) return 30 * SECOND; // yesterday: churns
  if (daysAgo <= 7) return 2 * MINUTE; // last week
  return 5 * MINUTE; // older
}

export const STALE = {
  config: Infinity, // locations/cameras: static
  // A location's cards: each camera's newest day and latest frame are read
  // from the live index, so the Location page asks again on coming back to it.
  locationCards: 30 * SECOND,
  calendar: 5 * MINUTE,
  nightReport: 2 * MINUTE,
} as const;

export function createQueryClient(): QueryClient {
  return new QueryClient({
    defaultOptions: {
      queries: {
        // Always show stale while revalidating; refetch on focus is noisy
        // for an always-on summit display, so disable it.
        refetchOnWindowFocus: false,
        // Retry once — but never on a 4xx. A 404 (an unknown location, camera
        // or date) is a definitive answer about the URL, not a blip, so
        // retrying only delays the route guard's 404 page; a 403 from the
        // admin gate won't change on a second try either. 5xx and network
        // failures are the transient cases worth repeating.
        retry: (count, error) => {
          const status = error instanceof ApiError ? error.status : 0;
          if (status >= 400 && status < 500) return false;
          return count < 1;
        },
      },
    },
  });
}
