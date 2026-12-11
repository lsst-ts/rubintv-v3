import { act, render, screen, waitFor } from "@testing-library/react";
import { QueryClientProvider, type QueryClient } from "@tanstack/react-query";
import { createQueryClient } from "../lib/queryClient";
import { LoadingBanner } from "./LoadingBanner";
import type { StatusResponse } from "../lib/types";

// The client behind the last renderWith, for a test that polls again.
let qc: QueryClient;

function renderWith(
  status: Partial<StatusResponse>,
  props: { location?: string; camera?: string } = {},
) {
  const payload: StatusResponse = {
    ready: true,
    cache_enabled: true,
    warm_start: false,
    historical_loading: false,
    s3_healthy: true,
    s3_slow: false,
    s3_last_cycle_seconds: 0.8,
    poll_stalled: false,
    last_poll_age_seconds: 2,
    locations: [],
    redis: {
      configured: false,
      connected: false,
      changed_age_seconds: null,
      read_age_seconds: null,
    },
    cameras: [],
    ...status,
  };
  globalThis.fetch = (() =>
    Promise.resolve({
      ok: true,
      json: () => Promise.resolve(payload),
    })) as unknown as typeof fetch;
  qc = createQueryClient();
  return render(
    <QueryClientProvider client={qc}>
      <LoadingBanner {...props} />
    </QueryClientProvider>,
  );
}

const cam = (over: Partial<StatusResponse["cameras"][number]>) => ({
  location: "loc",
  camera: "cam",
  location_title: "Loc",
  camera_title: "Cam",
  recent_ready: false,
  full_complete: false,
  image_count: 0,
  ...over,
});

// One location's own poll, as the server reports it beside the summary.
const loc = (
  location: string,
  over: Partial<StatusResponse["locations"][number]> = {},
): StatusResponse["locations"][number] => ({
  location,
  location_title: location.toUpperCase(),
  s3_healthy: true,
  s3_slow: false,
  s3_last_cycle_seconds: 0.8,
  poll_stalled: false,
  last_poll_age_seconds: 2,
  historical_loading: false,
  ...over,
});

// The visible pill carries a short label; the fuller sentence lives in the
// title tooltip on the same status element. Assert on the tooltip so the
// wording-level intent stays covered.
const pillTitle = async () =>
  (await screen.findByRole("status")).getAttribute("title");

// The status has arrived and the component has drawn from it. "Nothing is
// shown" says something only after that: before it, nothing is shown
// whatever the status holds.
const landed = () =>
  waitFor(() =>
    expect(qc.getQueryState(["status"])?.status).toBe("success"),
  );

test("shows the site-wide pill while history is loading (no camera)", async () => {
  renderWith({ historical_loading: true });
  expect(await pillTitle()).toMatch(/Loading historical data/);
});

test("renders nothing once history has loaded (no camera)", async () => {
  renderWith({ historical_loading: false });
  await landed();
  expect(screen.queryByRole("status")).toBeNull();
});

test("scopes to the current camera: full wording before recent is ready", async () => {
  renderWith(
    { historical_loading: true, cameras: [cam({})] },
    { location: "loc", camera: "cam" },
  );
  expect(await pillTitle()).toMatch(/older dates may be incomplete/);
});

test("softens wording once the recent window is ready", async () => {
  renderWith(
    { historical_loading: true, cameras: [cam({ recent_ready: true })] },
    { location: "loc", camera: "cam" },
  );
  expect(await pillTitle()).toMatch(/Recent dates are ready/);
});

test("on a warm start, calls the scan a refresh rather than a cold load", async () => {
  renderWith(
    { historical_loading: true, warm_start: true, cameras: [cam({})] },
    { location: "loc", camera: "cam" },
  );
  expect(await pillTitle()).toMatch(/Refreshing historical data/);
  expect(await pillTitle()).not.toMatch(/older dates may be incomplete/);
});

test("warm start refresh wording also applies site-wide (no camera)", async () => {
  renderWith({ historical_loading: true, warm_start: true });
  expect(await pillTitle()).toMatch(/Refreshing historical data/);
});

test("reflects a stalled refresh when S3 is unreachable (no camera)", async () => {
  renderWith({
    historical_loading: true,
    warm_start: true,
    s3_healthy: false,
  });
  const pill = await screen.findByRole("status");
  expect(pill.textContent).toMatch(/Refresh stalled/);
  expect(pill.getAttribute("title")).toMatch(/Can't reach S3/);
  expect(pill.className).toMatch(/scan-stalled/);
});

test("stalled wording overrides the per-camera recent/older distinction", async () => {
  renderWith(
    {
      historical_loading: true,
      s3_healthy: false,
      cameras: [cam({ recent_ready: true })],
    },
    { location: "loc", camera: "cam" },
  );
  expect(await pillTitle()).toMatch(/Can't reach S3/);
});

test("clears once the current camera's full sweep completes", async () => {
  renderWith(
    {
      // Other cameras may still be loading site-wide…
      historical_loading: true,
      cameras: [cam({ recent_ready: true, full_complete: true })],
    },
    { location: "loc", camera: "cam" },
  );
  // …but the camera in view is done, so no pill for it.
  await landed();
  expect(screen.queryByRole("status")).toBeNull();
});

test("goes quiet while the server can't be reached, and returns with it", async () => {
  // The last answer is kept when a poll fails, and would go on claiming a
  // scan in progress.
  renderWith({ historical_loading: true });
  expect((await screen.findByRole("status")).textContent).toBe("Loading dates");
  const reachable = globalThis.fetch;

  // A 4xx is not retried, so the failure shows as soon as it is polled.
  globalThis.fetch = (() =>
    Promise.resolve({ ok: false, status: 403 })) as unknown as typeof fetch;
  await act(() => qc.refetchQueries({ queryKey: ["status"] }));
  await waitFor(() => expect(screen.queryByRole("status")).toBeNull());

  globalThis.fetch = reachable;
  await act(() => qc.refetchQueries({ queryKey: ["status"] }));
  expect((await screen.findByRole("status")).textContent).toBe("Loading dates");
});

test("another location's unreachable bucket doesn't stall this camera's pill", async () => {
  // Each location is scanned on its own: the summary says S3 is unreachable
  // somewhere, but this camera's location is being scanned.
  renderWith(
    {
      historical_loading: true,
      s3_healthy: false,
      locations: [loc("loc"), loc("other", { s3_healthy: false })],
      cameras: [cam({ recent_ready: true })],
    },
    { location: "loc", camera: "cam" },
  );
  expect(await pillTitle()).toMatch(/Recent dates are ready/);
});

test("a location's own unreachable bucket does", async () => {
  renderWith(
    {
      historical_loading: true,
      s3_healthy: false,
      locations: [loc("loc", { s3_healthy: false }), loc("other")],
      cameras: [cam({ recent_ready: true })],
    },
    { location: "loc", camera: "cam" },
  );
  expect(await pillTitle()).toMatch(/Can't reach S3/);
});

test("a location's page goes by that location's history, not the site's", async () => {
  const status: Partial<StatusResponse> = {
    historical_loading: true,
    locations: [loc("loc"), loc("other", { historical_loading: true })],
  };
  const done = renderWith(status, { location: "loc" });
  await landed();
  expect(screen.queryByRole("status")).toBeNull();
  done.unmount();
  renderWith(status, { location: "other" });
  expect(await pillTitle()).toMatch(/Loading historical data/);
});

test("site-wide, one unreachable location doesn't stall the others' refresh", async () => {
  const status = (others: boolean): Partial<StatusResponse> => ({
    historical_loading: true,
    warm_start: true,
    s3_healthy: false,
    locations: [
      loc("loc", { historical_loading: others }),
      loc("other", { historical_loading: true, s3_healthy: false }),
    ],
  });
  // While a location that can reach its bucket is still loading, it is a
  // refresh...
  const going = renderWith(status(true));
  expect((await screen.findByRole("status")).textContent).toBe("Refreshing");
  going.unmount();
  // ...and a stall once the only one left can't.
  renderWith(status(false));
  expect((await screen.findByRole("status")).textContent).toBe("Refresh stalled");
});
