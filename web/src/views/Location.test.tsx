import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { RouterProvider, createMemoryRouter } from "react-router-dom";
import { createQueryClient } from "../lib/queryClient";
import { LiveProvider } from "../lib/LiveContext";
import { openLiveSockets, reconnectLive } from "../test-setup";
import { routes } from "../routes";

// A location payload with two cameras: one whose primary channel has a latest
// image, one without. Everything else the view reads defaults to empty.
function locationPayload() {
  return {
    name: "local",
    title: "Local",
    has_cluster_status: false,
    camera_groups: [
      {
        label: "Main",
        cameras: [
          {
            name: "lsstcam",
            title: "LSSTCam",
            online: true,
            latest_date: "2026-04-10",
            primary_image:
              "/locations/local/cameras/lsstcam/channels/witness_detector/2026-04-10/000002/image.jpg",
          },
          {
            name: "auxtel",
            title: "AuxTel",
            online: true,
            latest_date: "2026-04-10",
            primary_image: null,
          },
        ],
      },
    ],
  };
}

// Point the location endpoint at a custom camera list (defaults to the two
// image-loading cameras above).
function stubLocation(cameras?: unknown[]) {
  const payload = locationPayload();
  if (cameras) payload.camera_groups[0].cameras = cameras as never;
  globalThis.fetch = ((input: RequestInfo | URL) => {
    const url = String(input);
    let body: unknown = { camera_groups: [] };
    if (url.endsWith("/api/locations/local")) {
      body = payload;
    } else if (url.endsWith("/api/locations")) {
      // The location list must name "local", or the route guard reads the URL
      // as pointing at a location this deployment doesn't have and 404s.
      body = [{ name: "local", title: "Local" }];
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
  }) as unknown as typeof fetch;
}

beforeEach(() => stubLocation());

function renderAt(path: string) {
  const router = createMemoryRouter(routes, { initialEntries: [path] });
  return render(
    <QueryClientProvider client={createQueryClient()}>
      <LiveProvider>
        <RouterProvider router={router} />
      </LiveProvider>
    </QueryClientProvider>,
  );
}

test("a camera with a primary image renders it with the shared loading treatment", async () => {
  renderAt("/local");
  // The card thumbnail is the primary-channel image's shrunk copy. In jsdom
  // the load event never fires, so we observe the loading state: the same
  // fade-in class and spinner overlay the Channels grid uses.
  const img = (await screen.findByAltText("")) as HTMLImageElement;
  expect(img.getAttribute("src")).toMatch(
    /\/channels\/witness_detector\/2026-04-10\/000002\/thumb\/image\.jpg$/,
  );
  expect(img.className).toContain("cam-thumb-img");
  expect(img.className).toContain("chc-img-loading");
  // The shared spinner overlay is present while loading.
  expect(screen.getByLabelText("Loading image")).toBeDefined();
});

test("a thumbnail the browser already holds shows at once", async () => {
  const held = vi
    .spyOn(HTMLImageElement.prototype, "complete", "get")
    .mockReturnValue(true);
  try {
    renderAt("/local");
    const img = (await screen.findByAltText("")) as HTMLImageElement;
    expect(img.className).not.toContain("chc-img-loading");
    expect(screen.queryByLabelText("Loading image")).toBeNull();
  } finally {
    held.mockRestore();
  }
});

test("a camera with no primary image shows the placeholder, not a broken image", async () => {
  renderAt("/local");
  // AuxTel has no primary_image, so its thumb is the shared empty placeholder
  // and it renders no <img>.
  expect(await screen.findByText("no recent frame")).toBeDefined();
  const imgs = screen.getAllByAltText("");
  // Only lsstcam (with an image) contributes an <img>; auxtel does not.
  await waitFor(() => expect(imgs.length).toBe(1));
});

test("distinguishes a stale camera from one that has never had data", async () => {
  stubLocation([
    // A fixed past date is reliably before the current observing day → stale.
    {
      name: "cam_stale",
      title: "Stale Cam",
      online: true,
      latest_date: "2020-01-01",
      primary_image: null,
    },
    // No data ever → nodata.
    {
      name: "cam_nodata",
      title: "Nodata Cam",
      online: true,
      latest_date: null,
      primary_image: null,
    },
  ]);
  renderAt("/local");

  // The two states read differently: "stale" vs "no data".
  const stale = await screen.findByText("stale");
  const nodata = await screen.findByText("no data");
  // Stale carries the amber modifier; nodata falls through to the neutral dot.
  expect(stale.className).toContain("stale");
  expect(nodata.className).not.toContain("stale");

  // Both remain navigable (only config-offline cameras aren't) — each card is
  // a link to its camera.
  expect(screen.getByRole("link", { name: /Stale Cam/ })).toBeDefined();
  expect(screen.getByRole("link", { name: /Nodata Cam/ })).toBeDefined();
});

test("a thumbnail drops its spinner once loaded, or its image once broken", async () => {
  stubLocation([
    {
      name: "a",
      title: "Cam A",
      online: true,
      latest_date: "2026-04-10",
      primary_image: "/locations/local/cameras/a/channels/x/2026-04-10/000001/image.jpg",
    },
    {
      name: "b",
      title: "Cam B",
      online: true,
      latest_date: "2026-04-10",
      primary_image: "/locations/local/cameras/b/channels/x/2026-04-10/000001/image.jpg",
    },
  ]);
  renderAt("/local");
  await waitFor(() => expect(screen.getAllByAltText("")).toHaveLength(2));
  const [a, b] = screen.getAllByAltText("");
  expect(screen.getAllByLabelText("Loading image")).toHaveLength(2);

  fireEvent.load(a);
  await waitFor(() =>
    expect(screen.getAllByLabelText("Loading image")).toHaveLength(1),
  );
  expect(a.className).not.toContain("chc-img-loading");

  // A frame that fails to load, and again when retried, falls back to the
  // placeholder.
  fireEvent.error(b);
  fireEvent.error(b);
  expect(await screen.findByText("no recent frame")).toBeDefined();
  expect(screen.getAllByAltText("")).toHaveLength(1);
});

test("a thumbnail that failed is tried again once the tab's connection is back", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    renderAt("/local");
    act(() => openLiveSockets());
    const thumb = await screen.findByAltText("");
    fireEvent.error(thumb);
    fireEvent.error(thumb);
    await waitFor(() => expect(screen.queryByAltText("")).toBeNull());

    // Back as a fresh <img>, so the browser asks for it again.
    reconnectLive();
    const img = await screen.findByAltText("");
    expect(img.getAttribute("src")).toMatch(/\/000002\/thumb\/image\.jpg$/);
    expect(img.className).toContain("chc-img-loading");
  } finally {
    vi.useRealTimers();
  }
});

test("an offline camera is shown but not navigable", async () => {
  stubLocation([
    {
      name: "off",
      title: "Off Cam",
      online: false,
      latest_date: "2026-04-10",
      primary_image: "/locations/local/cameras/off/channels/x/2026-04-10/000001/image.jpg",
    },
  ]);
  renderAt("/local");
  const label = await screen.findByText("offline");
  expect(label.getAttribute("title")).toMatch(/disabled in the configuration/);
  // No thumbnail fetch for it: the placeholder says why.
  expect(screen.getByText("no recent data")).toBeDefined();
  expect(screen.queryByRole("link", { name: /Off Cam/ })).toBeNull();
  expect(screen.getByText("Off Cam").closest(".cam-card")?.className).toContain(
    "off",
  );
});

test("a location with cluster status offers it under Apps", async () => {
  const inner = globalThis.fetch;
  globalThis.fetch = ((input: RequestInfo | URL, init?: RequestInit) => {
    if (!String(input).endsWith("/api/locations/local")) {
      return inner(input, init);
    }
    return Promise.resolve(inner(input, init)).then(async (r) => {
      const body = { ...(await r.json()), has_cluster_status: true };
      return { ok: true, json: () => Promise.resolve(body) };
    });
  }) as unknown as typeof fetch;
  renderAt("/local");
  const card = await screen.findByRole("link", { name: /Cluster status/ });
  expect(card.getAttribute("href")).toBe("/detectors");
  expect(screen.getByText("Apps")).toBeDefined();
  // The card is a way to the page, with no claim of its own that the cluster
  // is live: this page has no word of Redis either way.
  expect(card.textContent).toBe("Cluster status");
  expect(card.querySelector(".cam-card-status")).toBeNull();
});

// A fetch that answers `suffix` URLs with `body` (or, with `ok` false, a 403:
// the query client doesn't retry those) and leaves the rest to the stub
// already in place.
function overrideFetch(suffix: string, body: () => Promise<unknown>, ok = true) {
  const inner = globalThis.fetch;
  globalThis.fetch = ((input: RequestInfo | URL) =>
    String(input).endsWith(suffix)
      ? Promise.resolve({ ok, status: ok ? 200 : 403, json: body })
      : inner(input)) as unknown as typeof fetch;
}

test("a deployment's only location carries the brand band above its cameras", async () => {
  // Hold the cameras back, to see the band while the page is still loading.
  let release!: (payload: unknown) => void;
  const cameras = new Promise((resolve) => (release = resolve));
  overrideFetch("/api/locations/local", () => cameras);
  renderAt("/local");

  // The stubbed deployment has the one location, so this page is where it
  // opens, and the logo and the memorial head it.
  const logo = await screen.findByRole("img", { name: "RubinTV" });
  expect(screen.getByText(/In memory of Simon Krughoff/)).toBeDefined();
  expect(screen.queryByText("LSSTCam")).toBeNull();

  await act(async () => release(locationPayload()));
  const group = await screen.findByText("Main");
  // The band is above the camera groups, and it is the very element that was
  // there before they arrived: had it been remounted, an intro in progress
  // would have been cut off.
  expect(screen.getByRole("img", { name: "RubinTV" })).toBe(logo);
  expect(
    logo.compareDocumentPosition(group) & Node.DOCUMENT_POSITION_FOLLOWING,
  ).toBeTruthy();
});

test("where there are other locations the band stays on the launcher", async () => {
  overrideFetch("/api/locations", () =>
    Promise.resolve([
      { name: "local", title: "Local" },
      { name: "tts", title: "TTS" },
    ]),
  );
  renderAt("/local");
  await screen.findByText("LSSTCam");
  expect(screen.queryByRole("img", { name: "RubinTV" })).toBeNull();
});

test("a location that can't be loaded says so, under the band", async () => {
  overrideFetch("/api/locations/local", () => Promise.resolve({}), false);
  renderAt("/local");
  expect((await screen.findByText("Could not load location.")).role).toBe("alert");
  expect(screen.getByRole("img", { name: "RubinTV" })).toBeDefined();
});

// ── Keeping the cards current ────────────────────────────────────────────
// The labels and frames come from one request, which the page repeats: on
// coming back to it, and once a minute while it stays open.

const frame = (date: string, seq: string) =>
  `/locations/local/cameras/lsstcam/channels/witness_detector/${date}/${seq}/image.jpg`;

// One camera whose card the server answers for afresh at each request, so a
// test can move it on; `requests()` counts the answers so far.
function stubMovingCamera(start: { latest_date: string; primary_image: string }) {
  const cam = { name: "lsstcam", title: "LSSTCam", online: true, ...start };
  let count = 0;
  overrideFetch("/api/locations/local", () => {
    count += 1;
    const payload = locationPayload();
    payload.camera_groups[0].cameras = [{ ...cam }];
    return Promise.resolve(payload);
  });
  return { cam, requests: () => count };
}

const passTime = (ms: number) =>
  act(() => {
    vi.advanceTimersByTime(ms);
  });

test("the cards catch up with the cameras while the page stays open", async () => {
  // 03:00 UTC on the observing day 2026-04-10; the camera's last night is the
  // one before, until its first exposure of tonight lands.
  vi.useFakeTimers({ shouldAdvanceTime: true, now: Date.UTC(2026, 3, 11, 3) });
  try {
    const { cam } = stubMovingCamera({
      latest_date: "2026-04-09",
      primary_image: frame("2026-04-09", "000950"),
    });
    renderAt("/local");
    expect(await screen.findByText("stale")).toBeDefined();
    expect(screen.getByAltText("").getAttribute("src")).toContain("/000950/");

    cam.latest_date = "2026-04-10";
    cam.primary_image = frame("2026-04-10", "000001");
    passTime(61_000);
    expect(await screen.findByText("live")).toBeDefined();
    expect(screen.getByAltText("").getAttribute("src")).toMatch(
      /\/2026-04-10\/000001\/thumb\/image\.jpg$/,
    );
  } finally {
    vi.useRealTimers();
  }
});

test("coming back to the page asks for the cards again", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true, now: Date.UTC(2026, 3, 11, 3) });
  try {
    const { cam, requests } = stubMovingCamera({
      latest_date: "2026-04-09",
      primary_image: frame("2026-04-09", "000950"),
    });
    const router = createMemoryRouter(routes, { initialEntries: ["/local"] });
    render(
      <QueryClientProvider client={createQueryClient()}>
        <LiveProvider>
          <RouterProvider router={router} />
        </LiveProvider>
      </QueryClientProvider>,
    );
    expect(await screen.findByText("stale")).toBeDefined();
    expect(requests()).toBe(1);

    // Away, to a page that asks for no location: nothing is fetched there.
    await act(() => router.navigate("/status"));
    cam.latest_date = "2026-04-10";
    passTime(45_000);
    expect(requests()).toBe(1);

    await act(() => router.navigate("/local"));
    expect(await screen.findByText("live")).toBeDefined();
    expect(requests()).toBe(2);
  } finally {
    vi.useRealTimers();
  }
});

test("a camera stops reading live when the observing day moves on", async () => {
  // A minute before the noon-UTC rollover, with data for the day that is
  // about to end. The server's answer doesn't change; the day does.
  vi.useFakeTimers({
    shouldAdvanceTime: true,
    now: Date.UTC(2026, 3, 11, 11, 59),
  });
  try {
    stubMovingCamera({
      latest_date: "2026-04-10",
      primary_image: frame("2026-04-10", "000950"),
    });
    renderAt("/local");
    expect(await screen.findByText("live")).toBeDefined();
    passTime(121_000);
    expect(await screen.findByText("stale")).toBeDefined();
  } finally {
    vi.useRealTimers();
  }
});

test("a refresh that fails leaves the cards as they were", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true, now: Date.UTC(2026, 3, 11, 3) });
  try {
    renderAt("/local");
    await screen.findByText("LSSTCam");
    // From here the server refuses the request (a 403, which isn't retried).
    let refused = 0;
    const inner = globalThis.fetch;
    globalThis.fetch = ((input: RequestInfo | URL) => {
      if (!String(input).endsWith("/api/locations/local")) return inner(input);
      refused += 1;
      return Promise.resolve({ ok: false, status: 403, json: async () => ({}) });
    }) as unknown as typeof fetch;
    passTime(61_000);
    await waitFor(() => expect(refused).toBeGreaterThan(0));
    await act(async () => {});
    expect(screen.getByText("LSSTCam")).toBeDefined();
    expect(screen.queryByRole("alert")).toBeNull();
  } finally {
    vi.useRealTimers();
  }
});
