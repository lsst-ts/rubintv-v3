import { useNow, utcClock } from "../lib/lastPoll";

// Header clocks: a live UTC wall clock, and — for cameras that have a
// time_since_clock configured, on the camera's newest date with data only
// (which needn't be the live day) — a "time since last image" clock derived
// from the "Date begin" timestamp of the newest exposure that has one.
// Both tick once a second. Mirrors the design's LiveStatusPill.

const pad = (n: number) => String(n).padStart(2, "0");

const DAY_S = 86400;

// "Date begin" is the exposure's start in TAI (the producer writes the Butler
// timespan's `isot`), while the browser's clock is UTC. TAI has run 37 s
// ahead of UTC since 2017 and no leap second is scheduled, so a constant is
// exact until one is.
const TAI_MINUS_UTC_MS = 37_000;

// Elapsed HH:MM:SS since `from` (ms), or null if `from` is unknown/invalid.
// Past three days the seconds stop mattering, so it reads as days and hours.
function elapsed(now: number, from: number | null): string | null {
  if (from === null) return null;
  const s = Math.max(0, Math.floor((now - from) / 1000));
  if (s >= 3 * DAY_S) {
    return `${Math.floor(s / DAY_S)}d ${Math.floor((s % DAY_S) / 3600)}h`;
  }
  return `${pad(Math.floor(s / 3600))}:${pad(Math.floor((s % 3600) / 60))}:${pad(s % 60)}`;
}

interface Props {
  // Label for the time-since clock (camera's time_since_clock.label), or null
  // when the camera has no such clock / it shouldn't show (e.g. historical day).
  sinceLabel: string | null;
  // The "Date begin" timestamp string of the latest exposure that has one
  // (the very latest may have no metadata row yet), if any does.
  lastImage: string | null;
}

export function LiveClocks({ sinceLabel, lastImage }: Props) {
  const now = useNow();

  // "Date begin" is an ISO-ish TAI timestamp with no zone (e.g.
  // 2026-05-01T10:11:51.738). Read its digits as UTC, then take off the 37 s
  // TAI leads by, or the clock would run that much slow. Bare times with no
  // date can't be anchored, so skip those.
  const lastMs = (() => {
    if (!lastImage) return null;
    const s = String(lastImage).trim();
    if (!/\d{4}-\d{2}-\d{2}/.test(s)) return null;
    const ms = Date.parse(s.endsWith("Z") || s.includes("+") ? s : `${s}Z`);
    return Number.isNaN(ms) ? null : ms - TAI_MINUS_UTC_MS;
  })();

  const since = sinceLabel ? elapsed(now, lastMs) : null;

  // No live-region role: the text changes every second, and a screen reader
  // would read each change out.
  return (
    <span className="status-pill">
      <span className="clocks">
        <span className="clock-label">UTC</span>
        <span className="clock-time">{utcClock(now)}</span>
        {sinceLabel && since !== null && (
          <>
            <span className="clock-label">{sinceLabel}</span>
            <span className="clock-time">{since}</span>
          </>
        )}
      </span>
    </span>
  );
}
