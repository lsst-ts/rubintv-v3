import { api } from "./api";
import { BASE } from "./basePath";

// Names go into URLs as path segments. The ones in use today are plain, so a
// URL built without escaping them looks the same; these are the names that
// tell the two apart. A metadata ETag always needs it: it comes in quotes.

const AWKWARD = "a b/c?d#e%f";
const ESCAPED = "a%20b%2Fc%3Fd%23e%25f";

function recordFetches(): string[] {
  const urls: string[] = [];
  globalThis.fetch = ((url: string) => {
    urls.push(url);
    return Promise.resolve({ ok: true, json: () => Promise.resolve({}) });
  }) as unknown as typeof fetch;
  return urls;
}

test("every name in a request's path is escaped", async () => {
  const urls = recordFetches();
  await api.location(AWKWARD);
  await api.camera(AWKWARD, AWKWARD);
  await api.calendar(AWKWARD, AWKWARD);
  await api.datePayload(AWKWARD, AWKWARD, AWKWARD);
  await api.nightReport(AWKWARD, AWKWARD, AWKWARD);
  await api.restartWorkers(AWKWARD);
  const root = `${BASE}/api/locations/${ESCAPED}`;
  expect(urls).toEqual([
    root,
    `${root}/cameras/${ESCAPED}`,
    `${root}/cameras/${ESCAPED}/calendar`,
    `${root}/cameras/${ESCAPED}/dates/${ESCAPED}`,
    `${root}/cameras/${ESCAPED}/nightly-summary/${ESCAPED}`,
    `${BASE}/api/detectors/${ESCAPED}/restart`,
  ]);
});

test("the metadata version asked from is escaped, and left out when there is none", async () => {
  const urls = recordFetches();
  await api.metadataChanges("summit", "lsstcam", "2026-04-10", null);
  await api.metadataChanges("summit", "lsstcam", "2026-04-10", '"abc-2"');
  const path = `${BASE}/api/locations/summit/cameras/lsstcam/metadata/2026-04-10/changes`;
  expect(urls).toEqual([path, `${path}?since=%22abc-2%22`]);
});

test("a reader given the query's abort signal passes it to the request", async () => {
  // Without it a request whose page has gone downloads to its end, and a
  // date's first metadata fetch is the whole document.
  const signals: (AbortSignal | undefined)[] = [];
  globalThis.fetch = ((_url: string, init?: RequestInit) => {
    signals.push(init?.signal ?? undefined);
    return Promise.resolve({ ok: true, json: () => Promise.resolve({}) });
  }) as unknown as typeof fetch;
  const { signal } = new AbortController();
  await api.location("s", signal);
  await api.camera("s", "c", signal);
  await api.calendar("s", "c", signal);
  await api.datePayload("s", "c", "d", signal);
  await api.metadataChanges("s", "c", "d", null, signal);
  await api.nightReport("s", "c", "d", signal);
  expect(signals).toHaveLength(6);
  expect(signals.every((s) => s === signal)).toBe(true);
  // It is optional: a caller without one makes a plain request.
  await api.camera("s", "c");
  expect(signals.at(-1)).toBeUndefined();
});

test("media URLs escape every segment", () => {
  const root = `${BASE}/api/locations/${ESCAPED}/cameras/${ESCAPED}`;
  expect(
    api.mediaUrl(AWKWARD, AWKWARD, AWKWARD, AWKWARD, AWKWARD, AWKWARD),
  ).toBe(`${root}/channels/${ESCAPED}/${ESCAPED}/${ESCAPED}/${ESCAPED}`);
  expect(
    api.nightReportPlotUrl(AWKWARD, AWKWARD, AWKWARD, AWKWARD, AWKWARD, AWKWARD),
  ).toBe(
    `${root}/nightly-summary/${ESCAPED}/plot/${ESCAPED}/${ESCAPED}?v=${ESCAPED}`,
  );
  // No version, no query.
  expect(api.nightReportPlotUrl("s", "c", "d", "g", "f.png")).toBe(
    `${BASE}/api/locations/s/cameras/c/nightly-summary/d/plot/g/f.png`,
  );
  expect(api.perDayMediaUrl("s", "c", AWKWARD, "d", "final", "mp4")).toBe(
    `${BASE}/api/locations/s/cameras/c/channels/${ESCAPED}/d/final/${ESCAPED}.mp4`,
  );
});
