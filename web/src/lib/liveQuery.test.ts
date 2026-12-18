import { QueryClient, QueryObserver } from "@tanstack/react-query";
import { debugLog } from "./debug";
import {
  applyLiveMessage,
  queryKeys,
  refreshLiveDataHeld,
  type LiveMessage,
} from "./liveQuery";

vi.mock("./debug", () => ({ debugLog: vi.fn() }));

function spyInvalidate(qc: QueryClient) {
  const calls: unknown[][] = [];
  qc.invalidateQueries = ((arg: unknown) => {
    calls.push([arg]);
    return Promise.resolve();
  }) as QueryClient["invalidateQueries"];
  return calls;
}

test("channelData invalidates date payload and calendar", () => {
  const qc = new QueryClient();
  const calls = spyInvalidate(qc);
  applyLiveMessage(qc, {
    type: "channelData",
    location: "local",
    camera: "lsstcam",
    date: "2026-04-10",
  });
  const keys = calls.map((c) =>
    JSON.stringify((c[0] as { queryKey: unknown }).queryKey),
  );
  expect(keys).toContain(
    JSON.stringify(queryKeys.datePayload("local", "lsstcam", "2026-04-10")),
  );
  // New rows for the exposure arrive as a rewrite of metadata.json, which
  // the store announces with its own `metadata` message.
  expect(keys).not.toContain(
    JSON.stringify(queryKeys.metadata("local", "lsstcam", "2026-04-10")),
  );
  // The calendar refreshes on calendarUpdate alone (the store announces a
  // new date), not on every exposure.
  expect(keys).not.toContain(
    JSON.stringify(queryKeys.calendar("local", "lsstcam")),
  );
});

test("metadata refreshes the metadata but not the date payload", () => {
  const qc = new QueryClient();
  const calls = spyInvalidate(qc);
  applyLiveMessage(qc, {
    type: "metadata",
    location: "local",
    camera: "lsstcam",
    date: "2026-04-10",
  });
  const keys = calls.map((c) =>
    JSON.stringify((c[0] as { queryKey: unknown }).queryKey),
  );
  expect(keys).toContain(
    JSON.stringify(queryKeys.metadata("local", "lsstcam", "2026-04-10")),
  );
  // The payload carries no metadata, so a rewrite can't have changed it.
  expect(keys).not.toContain(
    JSON.stringify(queryKeys.datePayload("local", "lsstcam", "2026-04-10")),
  );
});

test("an exposure's images and metadata in one poll fetch the payload once", async () => {
  // Seen on USDF dev: one poll found an exposure's images and its
  // metadata.json rewrite, and the page fetched the date payload twice. The
  // second invalidation cancelled the first fetch and started another, but
  // a cancelled fetch has already gone to the server.
  const qc = new QueryClient();
  let fetches = 0;
  const observer = new QueryObserver(qc, {
    queryKey: queryKeys.datePayload("local", "lsstcam", "2026-04-10"),
    queryFn: async () => ++fetches,
  });
  const unsubscribe = observer.subscribe(() => {});
  await vi.waitFor(() => expect(observer.getCurrentResult().data).toBe(1));

  const frame = { location: "local", camera: "lsstcam", date: "2026-04-10" };
  applyLiveMessage(qc, { type: "channelData", ...frame });
  applyLiveMessage(qc, { type: "metadata", ...frame });
  await vi.waitFor(() =>
    expect(observer.getCurrentResult().fetchStatus).toBe("idle"),
  );
  expect(fetches).toBe(2);
  unsubscribe();
});

// A query on a page, whose fetches the test answers by hand: `answer(n)`
// settles the oldest one still open with n, `fail()` with an error.
function slowQuery(qc: QueryClient, queryKey: readonly unknown[]) {
  const open: { resolve: (n: number) => void; reject: (e: Error) => void }[] = [];
  let asked = 0;
  const observer = new QueryObserver<number>(qc, {
    queryKey,
    retry: false,
    queryFn: () => {
      asked += 1;
      return new Promise<number>((resolve, reject) => open.push({ resolve, reject }));
    },
  });
  const leave = observer.subscribe(() => {});
  return {
    asked: () => asked,
    data: () => observer.getCurrentResult().data,
    answer: (n: number) => open.shift()!.resolve(n),
    fail: () => open.shift()!.reject(new Error("503")),
    leave,
  };
}

test("a change that lands during a query's first fetch is asked about once it answers", async () => {
  // With no data to show meanwhile the fetch in flight can't be restarted,
  // and its answer may predate the change: the page kept that answer, as
  // fresh, until the next message for the key. At end of night none comes.
  const frame = { location: "local", camera: "lsstcam", date: "2026-04-10" };
  const cases: [LiveMessage["type"], readonly unknown[]][] = [
    ["channelData", queryKeys.datePayload("local", "lsstcam", "2026-04-10")],
    ["calendarUpdate", queryKeys.calendar("local", "lsstcam")],
    ["dayChange", queryKeys.calendar("local", "lsstcam")],
    ["nightReport", queryKeys.nightReport("local", "lsstcam", "2026-04-10")],
  ];
  for (const [type, key] of cases) {
    const qc = new QueryClient();
    const q = slowQuery(qc, key);
    expect([type, q.asked()]).toEqual([type, 1]);
    // Two messages while the first fetch is out: still one request.
    applyLiveMessage(qc, { type, ...frame });
    applyLiveMessage(qc, { type, ...frame });
    // Nor does another query's answer arriving meanwhile set it off.
    qc.setQueryData(["some", "other", "query"], 1);
    expect([type, q.asked()]).toEqual([type, 1]);

    q.answer(1); // worked out before the change
    await vi.waitFor(() => expect([type, q.asked()]).toEqual([type, 2]));
    q.answer(2);
    await vi.waitFor(() => expect([type, q.data()]).toEqual([type, 2]));
    // One follow-up for both messages, and none after it.
    expect([type, q.asked()]).toEqual([type, 2]);
    q.leave();
  }
});

test("a first fetch that no message overtook is not asked for twice", async () => {
  const qc = new QueryClient();
  const q = slowQuery(qc, queryKeys.datePayload("local", "lsstcam", "2026-04-10"));
  // A message for another date is no reason to ask this one again.
  applyLiveMessage(qc, {
    type: "channelData",
    location: "local",
    camera: "lsstcam",
    date: "2026-04-09",
  });
  q.answer(1);
  await vi.waitFor(() => expect(q.data()).toBe(1));
  expect(q.asked()).toBe(1);
  q.leave();
});

test("an overtaken first fetch that fails, or whose page leaves, is not followed up", async () => {
  const frame = { location: "local", camera: "lsstcam", date: "2026-04-10" };
  const key = queryKeys.datePayload("local", "lsstcam", "2026-04-10");

  // Failed: there is no answer to be out of date, and the page says so.
  let qc = new QueryClient();
  let q = slowQuery(qc, key);
  applyLiveMessage(qc, { type: "channelData", ...frame });
  q.fail();
  await vi.waitFor(() => expect(qc.getQueryState(key)?.status).toBe("error"));
  expect(q.asked()).toBe(1);
  // The next message is a fresh try, with nothing left over from the last.
  applyLiveMessage(qc, { type: "channelData", ...frame });
  expect(q.asked()).toBe(2);
  q.answer(5);
  await vi.waitFor(() => expect(q.data()).toBe(5));
  expect(q.asked()).toBe(2);
  q.leave();

  // Removed from the cache with its fetch still out.
  qc = new QueryClient();
  q = slowQuery(qc, key);
  applyLiveMessage(qc, { type: "channelData", ...frame });
  q.leave();
  qc.removeQueries({ queryKey: key });
  q.answer(1);
  await Promise.resolve();
  expect(q.asked()).toBe(1);
  expect(qc.getQueryData(key)).toBeUndefined();
});

test("on the tab's first open, only live data already answered is asked for again", async () => {
  const qc = new QueryClient();
  const counts: Record<string, number> = {};
  const hold = (key: readonly unknown[], pending = false) => {
    const name = String(key[0]);
    const observer = new QueryObserver(qc, {
      queryKey: key,
      queryFn: () => {
        counts[name] = (counts[name] ?? 0) + 1;
        return pending ? new Promise<number>(() => {}) : Promise.resolve(1);
      },
    });
    return observer.subscribe(() => {});
  };
  const leave = [
    hold(queryKeys.datePayload("l", "c", "2026-04-10")),
    hold(queryKeys.calendar("l", "c")),
    hold(queryKeys.metadata("l", "c", "2026-04-10")),
    hold(queryKeys.nightReport("l", "c", "2026-04-10")),
    // Config doesn't change, so it isn't asked for again.
    hold(queryKeys.camera("l", "c")),
    hold(queryKeys.locations()),
    // Still on its way: any change from here on is announced.
    hold(queryKeys.datePayload("l", "c", "2026-04-09"), true),
  ];
  await vi.waitFor(() =>
    expect(qc.getQueryData(queryKeys.locations())).toBe(1),
  );
  expect(counts).toEqual({
    datePayload: 2,
    calendar: 1,
    metadata: 1,
    nightReport: 1,
    camera: 1,
    locations: 1,
  });

  refreshLiveDataHeld(qc);
  await vi.waitFor(() => expect(qc.isFetching()).toBe(1));
  expect(counts).toEqual({
    datePayload: 3,
    calendar: 2,
    metadata: 2,
    nightReport: 2,
    camera: 1,
    locations: 1,
  });
  leave.forEach((l) => l());
});

test("calendarUpdate refreshes the calendar and the date it names", () => {
  // The store sends one when a date appears or is pruned. A pruned date's
  // grid is still on screen in any tab that had it open, and only a refetch
  // of its payload clears it.
  const qc = new QueryClient();
  const calls = spyInvalidate(qc);
  const msg: LiveMessage = {
    type: "calendarUpdate",
    location: "local",
    camera: "lsstcam",
  };
  applyLiveMessage(qc, { ...msg, date: "2026-04-10" });
  expect(
    calls.map((c) => JSON.stringify((c[0] as { queryKey: unknown }).queryKey)),
  ).toEqual([
    JSON.stringify(queryKeys.calendar("local", "lsstcam")),
    JSON.stringify(queryKeys.datePayload("local", "lsstcam", "2026-04-10")),
  ]);

  // With no date named there is only the calendar to refresh.
  calls.length = 0;
  applyLiveMessage(qc, msg);
  expect(
    calls.map((c) => JSON.stringify((c[0] as { queryKey: unknown }).queryKey)),
  ).toEqual([JSON.stringify(queryKeys.calendar("local", "lsstcam"))]);
});

test("perDay invalidates the date payload and the calendar", () => {
  const qc = new QueryClient();
  const calls = spyInvalidate(qc);
  applyLiveMessage(qc, {
    type: "perDay",
    location: "local",
    camera: "auxtel",
    date: "2026-04-10",
  });
  const keys = calls.map((c) =>
    JSON.stringify((c[0] as { queryKey: unknown }).queryKey),
  );
  expect(keys).toContain(
    JSON.stringify(queryKeys.datePayload("local", "auxtel", "2026-04-10")),
  );
  // A movie usually lands on a date the calendar already has, so no
  // calendarUpdate follows — but it adds a night to per_day_dates, which the
  // per-day viewer follows.
  expect(keys).toContain(JSON.stringify(queryKeys.calendar("local", "auxtel")));
});

test("messages without location/camera are ignored", () => {
  const qc = new QueryClient();
  const calls = spyInvalidate(qc);
  applyLiveMessage(qc, { type: "channelData" });
  expect(calls).toHaveLength(0);
});

// The three below name a camera and a date, so that it is the type alone
// that leaves the page's data as it was.
const NAMED = { location: "local", camera: "lsstcam", date: "2026-04-10" };

test("a frame the server refused goes to the debug log, and nowhere else", () => {
  const qc = new QueryClient();
  const calls = spyInvalidate(qc);
  applyLiveMessage(qc, { type: "error", ...NAMED, message: "no such topic" });
  expect(debugLog).toHaveBeenCalledWith("ws.error", "no such topic");
  expect(calls).toEqual([]);
});

test("a heartbeat refreshes nothing", () => {
  const qc = new QueryClient();
  const calls = spyInvalidate(qc);
  applyLiveMessage(qc, { type: "heartbeat", ...NAMED });
  expect(calls).toEqual([]);
});

test("a type this page has never heard of is ignored", () => {
  // The types are generated from the server's, so this can't be written
  // without a cast. It can still arrive: a tab left open across a deploy
  // is an older page talking to a newer server.
  const qc = new QueryClient();
  const calls = spyInvalidate(qc);
  const type = "addedSinceThisBuild" as LiveMessage["type"];
  expect(() => applyLiveMessage(qc, { type, ...NAMED })).not.toThrow();
  expect(calls).toEqual([]);
});

const keysOf = (calls: unknown[][]) =>
  calls.map((c) => JSON.stringify((c[0] as { queryKey: unknown }).queryKey));

test("nightReport refreshes that night's summary; without a date, nothing", () => {
  const qc = new QueryClient();
  const calls = spyInvalidate(qc);
  const msg: LiveMessage = {
    type: "nightReport",
    location: "local",
    camera: "lsstcam",
  };
  applyLiveMessage(qc, msg);
  expect(calls).toEqual([]);
  applyLiveMessage(qc, { ...msg, date: "2026-04-10" });
  expect(keysOf(calls)).toEqual([
    JSON.stringify(queryKeys.nightReport("local", "lsstcam", "2026-04-10")),
  ]);
});

test("dayChange refreshes the calendar so the new night appears", () => {
  const qc = new QueryClient();
  const calls = spyInvalidate(qc);
  applyLiveMessage(qc, { type: "dayChange", location: "local", camera: "lsstcam" });
  expect(keysOf(calls)).toEqual([
    JSON.stringify(queryKeys.calendar("local", "lsstcam")),
  ]);
});

test("site-wide snapshots without a payload store an empty one", () => {
  const qc = new QueryClient();
  applyLiveMessage(qc, { type: "detectorStatus" });
  applyLiveMessage(qc, { type: "controlReadback" });
  expect(qc.getQueryData(queryKeys.detectorStatus())).toEqual({});
  expect(qc.getQueryData(queryKeys.controlReadback())).toEqual({});
  // Nor do they say anything about Redis, so nothing is recorded of it.
  expect(qc.getQueryData(queryKeys.detectorWritten())).toEqual({});
  expect(qc.getQueryData(queryKeys.redisLink())).toBeUndefined();
});

describe("how fresh the site-wide snapshots are", () => {
  const NOW = Date.UTC(2026, 10, 24, 14, 5, 0);
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(NOW);
  });
  afterEach(() => vi.useRealTimers());

  test("ages are placed on the tab's clock as the message arrives", () => {
    // The server sends ages, not times, so its clock and the tab's needn't
    // agree.
    const qc = new QueryClient();
    applyLiveMessage(qc, {
      type: "detectorStatus",
      data: {
        detectors: { sfmSet0: {} },
        ages: { sfmSet0: 90, otherQueues: 0.5 },
        redis: {
          configured: true,
          connected: true,
          changed_age_seconds: 600,
          read_age_seconds: 2,
        },
      },
    });
    expect(qc.getQueryData(queryKeys.detectorWritten())).toEqual({
      sfmSet0: NOW - 90_000,
      otherQueues: NOW - 500,
    });
    expect(qc.getQueryData(queryKeys.redisLink())).toEqual({
      configured: true,
      connected: true,
      changedAt: NOW - 600_000,
      readAt: NOW - 2000,
    });
  });

  test("either message carries the link, and the later one stands", () => {
    const qc = new QueryClient();
    applyLiveMessage(qc, {
      type: "detectorStatus",
      data: {
        redis: {
          configured: true,
          connected: true,
          changed_age_seconds: 600,
          read_age_seconds: 2,
        },
      },
    });
    applyLiveMessage(qc, {
      type: "controlReadback",
      data: {
        controls: {},
        redis: {
          configured: true,
          connected: false,
          changed_age_seconds: 1,
          read_age_seconds: null,
        },
      },
    });
    const down = {
      configured: true,
      connected: false,
      changedAt: NOW - 1000,
      readAt: null,
    };
    expect(qc.getQueryData(queryKeys.redisLink())).toEqual(down);
    // One without it (an older server) leaves that alone.
    applyLiveMessage(qc, { type: "controlReadback", data: { controls: {} } });
    expect(qc.getQueryData(queryKeys.redisLink())).toEqual(down);
  });
});
