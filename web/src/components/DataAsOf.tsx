import { useEffect, useState } from "react";
import { useLive } from "../lib/LiveContext";
import {
  isStale,
  roughAge,
  useLastPoll,
  useNow,
  useVisibleSince,
  utcClock,
} from "../lib/lastPoll";

// "as of HH:MM:SS UTC · N s ago" beside the current day's date, in amber,
// once the page's data has stopped being current: the time the server last
// polled the location's bucket, and how long ago that was. It shows
// whatever the cause (the poll has stalled or can't reach S3, the server is
// unreachable, or this tab has lost its connection) and not at all while
// the last poll is recent. A time shown all the while read as the page's
// own refresh rate, which it isn't: new data arrives over the WebSocket as
// it is found, and this time is only fetched every 5 seconds.
//
// While the tab is disconnected the time stands at the last one seen before
// it dropped: the server may well be polling still, but nothing it finds is
// reaching this page.
export function DataAsOf({ location }: { location?: string }) {
  const { disconnected } = useLive();
  const polled = useLastPoll(location);
  const [asOf, setAsOf] = useState<number | null>(null);
  useEffect(() => {
    if (!disconnected && polled.at !== null) setAsOf(polled.at);
  }, [disconnected, polled.at]);
  const now = useNow();
  const visibleSince = useVisibleSince();

  if (asOf === null) return null;
  if (!isStale({ at: asOf, heardAt: polled.heardAt }, now, visibleSince)) {
    return null;
  }
  const at = `${utcClock(asOf)} UTC`;
  // No live region: the header's pills announce the states behind this.
  return (
    <span
      className="data-as-of is-stale"
      title={`Nothing newer than ${at} is on this page. The server has not finished a check of the bucket since then, or this tab has lost touch with the server.`}
    >
      as of {at} · {roughAge(now - asOf)} ago
    </span>
  );
}
