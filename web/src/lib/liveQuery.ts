// Bridge WebSocket messages to TanStack Query cache. A camera message names
// the (location, camera, date) that changed and we invalidate the matching
// query keys, so the affected view refetches: the REST endpoint is the
// formatter. Metadata goes through lib/metadata, which fetches only the
// difference. The site-wide detector and readback messages carry their data
// and are written straight into the cache.

import type { Query, QueryClient } from "@tanstack/react-query";
import { debugLog } from "./debug";
import { metadataKey, metadataRewritten } from "./metadata";
import { redisLinkFrom, redisLinkKey, writtenTimes } from "./redisLink";
import type { RedisStatus, ServerMessage } from "./types";

// A message as it is read here. The server writes every field, null when it
// has nothing to say; nothing below counts on one being there, so only the
// type is required.
export type LiveMessage = Pick<ServerMessage, "type"> &
  Partial<Omit<ServerMessage, "type">>;

// Query key builders shared with the views.
export const queryKeys = {
  locations: () => ["locations"] as const,
  location: (loc: string) => ["location", loc] as const,
  camera: (loc: string, cam: string) => ["camera", loc, cam] as const,
  calendar: (loc: string, cam: string) => ["calendar", loc, cam] as const,
  datePayload: (loc: string, cam: string, date: string) =>
    ["datePayload", loc, cam, date] as const,
  nightReport: (loc: string, cam: string, date: string) =>
    ["nightReport", loc, cam, date] as const,
  // A date's metadata, with the version it is. Fetched and brought forward
  // by lib/metadata, apart from the date payload so the grid never waits
  // on it.
  metadata: metadataKey,
  // Site-wide live state pushed over the WS. Both are written by
  // applyLiveMessage via setQueryData: the server sends the whole snapshot on
  // subscribe and again on every change. Detectors reads its slot with an
  // inert cache-only queryFn; Admin's seeds from /admin/controls when the
  // slot is empty.
  detectorStatus: () => ["detectorStatus"] as const,
  controlReadback: () => ["controlReadback"] as const,
  // How fresh those two are, from the same messages, on this tab's clock:
  // when each detector set was written, and whether the server is reading
  // Redis at all (see lib/redisLink).
  detectorWritten: () => ["detectorWritten"] as const,
  redisLink: redisLinkKey,
};

// Queries that a message was for while their first fetch was in flight, each
// waiting to be asked again when it lands (see refresh).
const overtaken = new WeakSet<Query>();

// Refetch the queries under a key, the server having said their answer has
// changed. A query still on its first fetch can't be restarted: with nothing
// to show meanwhile, TanStack hands back the fetch already in flight, whose
// answer may have been worked out before the change, and then counts the
// query as fresh. So such a query is asked again when that answer lands:
// once, however many messages came while it was on its way. Metadata has its
// own version of this (lib/metadata), as its fetch must not be restarted
// even when it holds data.
function refresh(qc: QueryClient, queryKey: readonly unknown[]): void {
  const cache = qc.getQueryCache();
  for (const query of cache.findAll({ queryKey })) {
    const { data, fetchStatus } = query.state;
    if (data !== undefined || fetchStatus === "idle" || overtaken.has(query)) {
      continue;
    }
    overtaken.add(query);
    const stop = cache.subscribe((event) => {
      if (event.query !== query) return;
      // Still on its way: a retry, or the invalidation below going by.
      if (event.type !== "removed" && query.state.fetchStatus !== "idle") {
        return;
      }
      stop();
      overtaken.delete(query);
      // A fetch that failed, or was dropped with its page, left no answer to
      // be out of date.
      if (query.state.data !== undefined) {
        void qc.invalidateQueries({ queryKey: query.queryKey, exact: true });
      }
    });
  }
  void qc.invalidateQueries({ queryKey });
}

// The queries a camera message refreshes (the switch in applyLiveMessage, by
// the first part of each key): what a page reads over REST and then keeps
// current over the socket.
const LIVE_QUERIES: ReadonlySet<unknown> = new Set([
  "datePayload",
  "calendar",
  "nightReport",
  "metadata",
]);

/** The tab's socket has opened for the first time. The server sends changes
 *  only from when it hears the subscriptions, which is now, so a change that
 *  landed after one of the live queries was answered and before this went
 *  unannounced: ask again for those that already hold an answer. On a load
 *  where the socket opens before the answers arrive there are none, and one
 *  still in flight is left to finish (a change from here on is announced).
 *  Config is not asked for again, as it is on a reconnect: it doesn't
 *  change. */
export function refreshLiveDataHeld(qc: QueryClient): void {
  void qc.invalidateQueries({
    predicate: (query) =>
      LIVE_QUERIES.has(query.queryKey[0]) && query.state.data !== undefined,
  });
}

// Both site-wide messages say whether Redis is being read. One without the
// report (an older server) leaves what the page holds alone.
function applyRedisLink(qc: QueryClient, msg: LiveMessage, now: number) {
  const link = redisLinkFrom(msg.data?.redis as RedisStatus | undefined, now);
  if (link) qc.setQueryData(queryKeys.redisLink(), link);
}

/** Apply a live message to the query cache. */
export function applyLiveMessage(qc: QueryClient, msg: LiveMessage): void {
  const { type, location, camera, date } = msg;

  // Site-wide topics (detectors, admin) carry no location/camera; their
  // payload travels in `data`. Handle them before the per-camera guard and
  // write straight into the cache slot the view reads.
  if (type === "detectorStatus") {
    const now = Date.now();
    qc.setQueryData(
      queryKeys.detectorStatus(),
      (msg.data?.detectors as unknown) ?? {},
    );
    qc.setQueryData(
      queryKeys.detectorWritten(),
      writtenTimes(msg.data?.ages as Record<string, number> | undefined, now),
    );
    applyRedisLink(qc, msg, now);
    return;
  }
  if (type === "controlReadback") {
    qc.setQueryData(
      queryKeys.controlReadback(),
      (msg.data?.controls as unknown) ?? {},
    );
    applyRedisLink(qc, msg, Date.now());
    return;
  }

  // Neither of these is about a camera's data. A heartbeat only shows the
  // socket is alive, and the socket drops it before it gets here (lib/ws).
  // An error is the server refusing a frame this tab sent.
  if (type === "heartbeat") return;
  if (type === "error") {
    debugLog("ws.error", msg.message);
    return;
  }

  if (!location || !camera) return;

  switch (type) {
    case "metadata":
      // The date's metadata.json appeared or was rewritten. Only the
      // metadata is fetched: the date payload carries none (see
      // DatePayload), so refetching it too cost each open page a whole
      // payload per rewrite, and the file is rewritten as each exposure's
      // rows land, often in the same poll as its images.
      if (date) metadataRewritten(qc, location, camera, date);
      break;
    case "channelData":
    case "perDay":
      if (date) refresh(qc, queryKeys.datePayload(location, camera, date));
      // The calendar is otherwise refreshed only on calendarUpdate (and at
      // day rollover, on dayChange): the store
      // publishes one when a date first appears, so refetching the (large,
      // per-date-counts) calendar on every exposure buys nothing. A per-day
      // artifact is the exception — it usually lands on a date that already
      // exists, yet adds a night to the calendar's per_day_dates, which the
      // per-day viewer's live mode and date picker read. It arrives about
      // once a night, so it's cheap.
      if (type === "perDay") refresh(qc, queryKeys.calendar(location, camera));
      break;
    case "nightReport":
      if (date) refresh(qc, queryKeys.nightReport(location, camera, date));
      break;
    case "dayChange":
      refresh(qc, queryKeys.calendar(location, camera));
      break;
    case "calendarUpdate":
      // A date was added or pruned by the store (e.g. the full sweep dropped a
      // stale warm-start date). Refresh the calendar so the picker reflects it;
      // also drop the (now possibly gone) date's payload so a stale grid clears.
      refresh(qc, queryKeys.calendar(location, camera));
      if (date) refresh(qc, queryKeys.datePayload(location, camera, date));
      break;
    default: {
      // Every type the server can send has been dealt with above. The types
      // are generated from ws/protocol.py, so one added there stops this
      // from compiling until it is handled here. A page built before the
      // server it talks to can still be sent one it has never heard of, and
      // ignores it.
      const unhandled: never = type;
      debugLog("ws.message.unknown", unhandled);
    }
  }
}
