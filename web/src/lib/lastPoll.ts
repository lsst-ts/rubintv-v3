import { useEffect, useState, useSyncExternalStore } from "react";
import { useQuery } from "@tanstack/react-query";
import { api } from "./api";
import { pollFor } from "./pollStatus";

// When the server last polled the S3 bucket successfully: the moment today's
// data on a page is "as of". Each location is polled on its own, so a page
// on one asks for that location's; without one it is the time of the
// location furthest behind.
//
// The server reports it as an age (seconds before its answer), and this
// places it on the tab's own clock, so the two clocks needn't agree. The
// status is polled every 5 seconds, so the time moves in steps of about
// that; what it is compared with (see useNow) ticks every second, so a time
// that has stopped moving is seen to age without waiting on a poll, and
// keeps ageing while the polls themselves fail.
//
// A tab that isn't in view doesn't poll the status (the browser would
// throttle it anyway), so when it comes back the time it holds is as old
// as its absence, and says nothing about the server. The status is asked
// for again at once, and until it answers the old time isn't judged: see
// isStale.

// How old the last poll may be before a page calls its data stale. A healthy
// cycle is a second or so and a slow one under ten, on top of the 5 seconds
// between status polls; a cycle that can't reach S3 takes 20 to fail.
export const STALE_AFTER_MS = 30_000;

// How long a tab back in view waits to hear the status before an old time
// counts against the server: a status poll and its one retry.
export const RETURN_GRACE_MS = 10_000;

export interface LastPoll {
  // When the server's last poll succeeded; null before its first.
  at: number | null;
  // When this tab last heard the status that said so.
  heardAt: number;
}

export function useLastPoll(location?: string): LastPoll {
  const { data, dataUpdatedAt } = useQuery({
    queryKey: ["status"],
    queryFn: () => api.status(),
    refetchInterval: 5000,
    // Off for the app as a whole (queryClient.ts); on here so a tab coming
    // back into view learns the time now, not at the next 5-second tick.
    refetchOnWindowFocus: true,
  });
  const age = data ? pollFor(data, location).last_poll_age_seconds : null;
  return {
    at: age == null ? null : dataUpdatedAt - age * 1000,
    heardAt: dataUpdatedAt,
  };
}

// When the tab last came back into view; 0 if it has been in view since it
// loaded. Kept for the page, not per component, so moving between views
// doesn't restart it.
let visibleSince = 0;
const visibilityListeners = new Set<() => void>();
if (typeof document !== "undefined") {
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState !== "visible") return;
    visibleSince = Date.now();
    visibilityListeners.forEach((notify) => notify());
  });
}
const onVisibility = (notify: () => void) => {
  visibilityListeners.add(notify);
  return () => visibilityListeners.delete(notify);
};

export function useVisibleSince(): number {
  return useSyncExternalStore(onVisibility, () => visibleSince);
}

// Whether a last poll at `at` is old enough to say so. Not while the tab,
// just back in view, is still waiting on its first status: until then the
// time is old only because nothing was asking. If that status doesn't come
// within RETURN_GRACE_MS, the server isn't answering and the time is stale
// after all.
export function isStale(
  poll: { at: number; heardAt: number },
  now: number,
  visibleSince: number,
): boolean {
  if (now - poll.at <= STALE_AFTER_MS) return false;
  return poll.heardAt >= visibleSince || now - visibleSince > RETURN_GRACE_MS;
}

// The tab's clock, re-read every `intervalMs`.
export function useNow(intervalMs = 1000): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const id = setInterval(() => setNow(Date.now()), intervalMs);
    return () => clearInterval(id);
  }, [intervalMs]);
  return now;
}

const pad = (n: number) => String(n).padStart(2, "0");

// HH:MM:SS in UTC.
export function utcClock(ms: number): string {
  const d = new Date(ms);
  return `${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}:${pad(d.getUTCSeconds())}`;
}

// A rough age in words: "45 s", "12 min", "3 h", "4 d".
export function roughAge(ms: number): string {
  const s = Math.max(0, Math.round(ms / 1000));
  if (s < 90) return `${s} s`;
  if (s < 90 * 60) return `${Math.floor(s / 60)} min`;
  if (s < 48 * 3600) return `${Math.floor(s / 3600)} h`;
  return `${Math.floor(s / 86400)} d`;
}

// True once an age rounds to a second or more: before that there is nothing
// to say beside a time ("0 s ago" only repeats it).
export function hasAged(ms: number): boolean {
  return Math.round(ms / 1000) >= 1;
}
