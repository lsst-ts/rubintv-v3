import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { RouterProvider, createMemoryRouter } from "react-router-dom";
import { createQueryClient } from "./lib/queryClient";
import { LiveProvider } from "./lib/LiveContext";
import {
  openLiveSockets,
  pushLiveMessage,
  reconnectLive,
  sentLiveFrames,
  wholeMetadata,
} from "./test-setup";
import { routes } from "./routes";

// Views fetch on mount; in jsdom those calls fail, but headings still render
// from the route, which is what we assert (the URL resolves to the view).
beforeEach(() => {
  // Path-aware stub: /locations returns an array; detail endpoints return
  // an object with empty collections. Enough for views to render headings.
  globalThis.fetch = ((input: RequestInfo | URL) => {
    const url = String(input);
    const body = url.endsWith("/api/locations")
      ? []
      : {
          dates: [],
          values: {},
          camera_groups: [],
          channels: [],
          per_day: {},
          metadata: {},
          detectors: [],
          menus: [],
        };
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
  }) as unknown as typeof fetch;
});

// The route guard (useRouteValid) 404s a URL whose :location isn't in
// /api/locations, so every test's stub must advertise the location it
// navigates to. Most stubs here predate the guard and return a generic object
// for /api/locations; rather than restate the location list in each, wrap the
// active stub so that one endpoint always includes the path's own location.
// A stub that returns a real array (the Home/landing tests) is left alone —
// those assert on the list itself.
function seedLocationForPath(path: string) {
  const name = path.split("/").filter(Boolean)[0];
  if (!name) return;
  const inner = globalThis.fetch;
  globalThis.fetch = ((input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (!url.endsWith("/api/locations")) return inner(input, init);
    return Promise.resolve(inner(input, init)).then(async (resp) => {
      const body = await resp.json();
      // Already a populated list: the test is asserting on it, so keep it.
      const seeded =
        Array.isArray(body) && body.length > 0 ? body : [{ name, title: name }];
      return { ok: true, json: () => Promise.resolve(seeded) };
    });
  }) as unknown as typeof fetch;
}

function renderAt(path: string) {
  seedLocationForPath(path);
  const router = createMemoryRouter(routes, { initialEntries: [path] });
  const result = render(
    <QueryClientProvider client={createQueryClient()}>
      <LiveProvider>
        <RouterProvider router={router} />
      </LiveProvider>
    </QueryClientProvider>,
  );
  return { ...result, router };
}

test("channel deep link resolves to the channel view", async () => {
  renderAt("/local/lsstcam/witness_detector?seq=1&date=2026-04-10");
  // The channel view's heading includes the channel name.
  expect(await screen.findByText(/witness_detector/)).toBeDefined();
});

// Single-location deployments (summit/base/tucson) skip the landing page and
// drop straight into that location, so users don't face a one-button Home.
test("a single-location deployment redirects Home to that location", async () => {
  globalThis.fetch = ((input: RequestInfo | URL) => {
    const url = String(input);
    const body = url.endsWith("/api/locations")
      ? [{ name: "summit", title: "Summit" }]
      : { camera_groups: [], has_cluster_status: false };
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
  }) as unknown as typeof fetch;

  const { router } = renderAt("/");
  await waitFor(() => expect(router.state.location.pathname).toBe("/summit"));
});

// With more than one location, Home stays put and lists the grouped sections.
test("a multi-location deployment shows the grouped landing", async () => {
  globalThis.fetch = ((input: RequestInfo | URL) => {
    const url = String(input);
    const body = url.endsWith("/api/locations")
      ? [
          { name: "summit-usdf", title: "Summit" },
          { name: "base-usdf", title: "Base", is_teststand: true },
        ]
      : { camera_groups: [], has_cluster_status: false };
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
  }) as unknown as typeof fetch;

  const { router } = renderAt("/");
  // The launcher groups the sites into "Choose a location" (processing) and
  // "Test-stand locations", each a grid of location cards.
  expect(await screen.findByText("Choose a location")).toBeDefined();
  expect(await screen.findByText("Test-stand locations")).toBeDefined();
  expect(await screen.findByText("Summit")).toBeDefined();
  expect(await screen.findByText("Base")).toBeDefined();
  expect(router.state.location.pathname).toBe("/");
});

// The guide is reached from Home's Apps section and from the nav menu, and
// both offer it only when the deployment has a ConsDB to build it from.
test.each([{ enabled: true }, { enabled: false }])(
  "Home and the menu link to the guide only when it's enabled ($enabled)",
  async ({ enabled }) => {
    globalThis.fetch = ((input: RequestInfo | URL) => {
      const url = String(input);
      const body = url.endsWith("/api/locations")
        ? [
            { name: "summit-usdf", title: "Summit" },
            { name: "base-usdf", title: "Base" },
          ]
        : url.endsWith("/api/guide")
          ? { enabled, instruments: [], day_start_utc_hour: 12, max_gap_minutes: 15 }
          : { camera_groups: [], has_cluster_status: false };
      return Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
    }) as unknown as typeof fetch;

    const client = createQueryClient();
    const router = createMemoryRouter(routes, { initialEntries: ["/"] });
    render(
      <QueryClientProvider client={client}>
        <LiveProvider>
          <RouterProvider router={router} />
        </LiveProvider>
      </QueryClientProvider>,
    );
    // Wait for the guide's config itself, so a missing link below is its
    // answer rather than a fetch still in flight.
    await waitFor(() =>
      expect(client.getQueryState(["guide", "config"])?.status).toBe("success"),
    );
    expect(await screen.findByText("Summit")).toBeDefined();
    fireEvent.click(screen.getByRole("button", { name: "Menu" }));

    const href = enabled ? "/guide" : null;
    const card = screen.queryByRole("link", { name: /^Observing guide/ });
    expect(card?.getAttribute("href") ?? null).toBe(href);
    const item = screen.queryByRole("menuitem", { name: "Observing guide" });
    expect(item?.getAttribute("href") ?? null).toBe(href);
  },
);

test("channels route renders the channel browser, grouped by cadence", async () => {
  globalThis.fetch = ((input: RequestInfo | URL) => {
    const url = String(input);
    let body: unknown = { ok: true };
    if (/\/cameras\/lsstcam$/.test(url)) {
      body = {
        name: "lsstcam",
        title: "LSSTCam",
        channels: [
          { name: "monitor", title: "Monitor", label: "raw", per_day: false },
          {
            name: "day_movie",
            title: "Day Movie",
            label: "stitched",
            per_day: true,
          },
        ],
      };
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
  }) as unknown as typeof fetch;

  renderAt("/local/lsstcam/channels");
  // Cadence groups, one card per channel, each linking to its live viewer.
  expect(await screen.findByText("Image channels")).toBeDefined();
  expect(screen.getByText("Per night")).toBeDefined();
  const monitor = screen.getByRole("link", { name: /Monitor/ });
  expect(monitor.getAttribute("href")).toBe("/local/lsstcam/monitor/current");
  expect(screen.getByRole("link", { name: /Day Movie/ })).toBeDefined();
});

test("channel browser advances its cards on a live channelData message", async () => {
  // The grid subscribes to the camera topic; a channelData frame must
  // invalidate the date payload so each card re-resolves to the newest seq.
  // Without the subscription (the bug) the cards froze on their first fetch
  // while the table kept updating. The date payload's monitor seq advances
  // 250 -> 252 between the initial fetch and the post-message refetch.
  let latestSeq = 250;
  globalThis.fetch = ((input: RequestInfo | URL) => {
    const url = String(input);
    let body: unknown = { ok: true };
    if (/\/cameras\/lsstcam\/calendar$/.test(url)) {
      body = { dates: ["2026-04-10"] };
    } else if (/\/cameras\/lsstcam$/.test(url)) {
      body = {
        name: "lsstcam",
        title: "LSSTCam",
        channels: [
          { name: "monitor", title: "Monitor", label: "raw", per_day: false },
        ],
      };
    } else if (/\/dates\//.test(url)) {
      body = {
        date: "2026-04-10",
        per_day: {},
        metadata: {},
        channels: { monitor: [250, latestSeq] },
        extensions: { monitor: { default: "png", exceptions: {} } },
      };
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
  }) as unknown as typeof fetch;

  renderAt("/local/lsstcam/channels");

  // The card first shows seq 250 (its src encodes the zero-padded seq).
  const img = await screen.findByRole("img", { name: "Monitor latest" });
  await waitFor(() =>
    expect(img.getAttribute("src")).toContain("/000250/thumb/image.png"),
  );

  // Open the connection so the view's queued subscribe frame flushes.
  act(() => openLiveSockets());

  // The grid must subscribe to the camera topic — that subscription is what
  // tells the server to send this camera's updates to the tab. (A pushed
  // message alone can't prove this: applyLiveMessage invalidates regardless
  // of who subscribed, so the seq assertion below would pass even
  // unsubscribed; this is the check that actually guards the fix.)
  await waitFor(() =>
    expect(sentLiveFrames()).toContainEqual({
      action: "subscribe",
      topic: "camera",
      location: "local",
      camera: "lsstcam",
    }),
  );

  // A new exposure lands: the next date-payload fetch will carry seq 252, and
  // a channelData frame for this camera/date invalidates it.
  latestSeq = 252;
  act(() =>
    pushLiveMessage({
      type: "channelData",
      location: "local",
      camera: "lsstcam",
      date: "2026-04-10",
    }),
  );

  // The same <img> element now points at the newer exposure — no reload.
  await waitFor(() =>
    expect(img.getAttribute("src")).toContain("/000252/thumb/image.png"),
  );
});

test("channel /current route follows the newest exposure", async () => {
  // Calendar's newest date is 2026-04-10; the monitor channel's highest seq in
  // that date's payload is 252, so the live view should render that image.
  globalThis.fetch = ((input: RequestInfo | URL) => {
    const url = String(input);
    let body: unknown = { ok: true };
    if (/\/cameras\/auxtel\/calendar$/.test(url)) {
      body = { dates: ["2026-04-10", "2026-04-09"] };
    } else if (/\/cameras\/auxtel$/.test(url)) {
      body = {
        name: "auxtel",
        title: "AuxTel",
        // The URL under test addresses the monitor channel, so the camera must
        // advertise it — the route guard 404s a channel the camera doesn't have.
        channels: [
          { name: "monitor", title: "Monitor", label: "raw", per_day: false },
        ],
        image_viewer_link:
          "http://ccs.lsst.org/view?image=AT_O_{dayObs}_{seqNum:06}&raft=R00",
      };
    } else if (/\/dates\//.test(url)) {
      body = {
        per_day: {},
        metadata: {},
        channels: { monitor: [250, 251, 252] },
        extensions: { monitor: { default: "png", exceptions: {} } },
      };
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
  }) as unknown as typeof fetch;

  renderAt("/local/auxtel/monitor/current");
  const img = await screen.findByRole("img", { name: /monitor 252/ });
  expect(img.getAttribute("src")).toContain(
    "/channels/monitor/2026-04-10/000252/image.png",
  );
  // Live badge present; no "jump to current" link in live mode.
  expect(screen.getByText("LIVE")).toBeDefined();
  expect(screen.queryByRole("link", { name: "Jump to current" })).toBeNull();
  // Back arrow steps to the older seq (251); there is no newer arrow at the
  // latest exposure, so it never links to the image on screen.
  const back = screen.getByRole("link", { name: /Previous \(251\)/ });
  expect(back.getAttribute("href")).toContain("seq=251");
  expect(screen.queryByRole("link", { name: /^Next/ })).toBeNull();
  // The image viewer link no longer lives in the channel sidebar — it moved to
  // the camera table as a per-row link (covered separately below).
  expect(
    screen.queryByRole("link", { name: "Open in image viewer" }),
  ).toBeNull();
});

// AuxTel with a per-day movies channel whose movies stop on 2024-10-23, long
// before the camera's newest date (2026-04-10). Records every date payload
// fetched so a test can tell which night the viewer resolved to.
function stubPerDayMovies() {
  const payloadDates: string[] = [];
  const movieNights = ["2024-10-23", "2024-10-22"];
  globalThis.fetch = ((input: RequestInfo | URL) => {
    const url = String(input);
    let body: unknown = { ok: true };
    const dateMatch = /\/dates\/([0-9-]+)/.exec(url);
    if (/\/cameras\/auxtel\/calendar$/.test(url)) {
      body = {
        dates: ["2026-04-10", "2026-04-09", ...movieNights],
        channel_latest: { monitor: "2026-04-10", movies: "2024-10-23" },
        per_day_dates: { movies: movieNights },
      };
    } else if (/\/cameras\/auxtel$/.test(url)) {
      body = {
        name: "auxtel",
        title: "AuxTel",
        channels: [
          { name: "monitor", title: "Monitor", per_day: false },
          {
            name: "movies",
            title: "Tonight's Movie",
            label: "Movie for ",
            per_day: true,
          },
        ],
      };
    } else if (dateMatch) {
      payloadDates.push(dateMatch[1]);
      const hasMovie = movieNights.includes(dateMatch[1]);
      body = {
        // "stills" isn't a configured channel: an artifact with no viewer.
        per_day: hasMovie
          ? {
              movies: { seq: "final", ext: "mp4" },
              stills: { seq: "final", ext: "jpg" },
            }
          : {},
        metadata: {},
        channels: { monitor: [3, 1, 7] },
        extensions: {},
      };
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
  }) as unknown as typeof fetch;
  return payloadDates;
}

test("per-day channel /current plays the channel's newest movie", async () => {
  const payloadDates = stubPerDayMovies();
  renderAt("/local/auxtel/movies/current");
  // The movie lives in the payload's per_day map (not its seq channels) and
  // on the channel's own newest night, not the camera's — the bug left this
  // view blank, resolving seqs on 2026-04-10.
  await waitFor(() =>
    expect(document.querySelector("video")?.getAttribute("src")).toContain(
      "/channels/movies/2024-10-23/final/movies.mp4",
    ),
  );
  const src = document.querySelector("video")?.getAttribute("src");
  expect(screen.getByText("LIVE")).toBeDefined();
  // Fitted like All Sky's lone movie, with no exposure-metadata sidebar.
  expect(document.querySelector(".media-stage--fit video")).not.toBeNull();
  expect(document.querySelector(".metadata-sidebar")).toBeNull();
  const download = screen.getByRole("link", { name: "Download movie" });
  expect(download.getAttribute("href")).toBe(src);
  // The caption spans the night's exposures and opens that night's table.
  const exposures = screen.getByRole("link", { name: /Exposures #1/ });
  expect(exposures.textContent).toBe("Exposures #1#7");
  expect(exposures.getAttribute("href")).toBe("/local/auxtel?date=2024-10-23");
  // Resolved straight to the channel's night; never fetched the camera's newest.
  expect(payloadDates).not.toContain("2026-04-10");
});

test("a past night's table links its per-day movie to the movie viewer", async () => {
  stubPerDayMovies();
  const { router } = renderAt("/local/auxtel?date=2024-10-23");
  // The per-day strip's movie is a link to that night in its viewer (it was
  // a bare "movies: final" label, leaving no way to a past night's movie
  // from its table); the label reads as a prefix to the date.
  const link = await screen.findByRole("link", { name: "Movie for 2024-10-23" });
  expect(link.getAttribute("href")).toBe("/local/auxtel/movies?date=2024-10-23");
  // An artifact on a channel with no viewer stays a plain label.
  expect(screen.getByText("stills: final").tagName).toBe("SPAN");

  fireEvent.click(link);
  await waitFor(() =>
    expect(router.state.location.pathname).toBe("/local/auxtel/movies"),
  );
  await waitFor(() =>
    expect(document.querySelector("video")?.getAttribute("src")).toContain(
      "/channels/movies/2024-10-23/final/movies.mp4",
    ),
  );
});

test("the table's date picker marks the nights with a movie", async () => {
  // Found from the Table, without going via Channels -> the movie's own
  // picker: the exposure picker marks the movie nights, keyed with the
  // channel's title. (Picking one opens its table, whose strip links on.)
  stubPerDayMovies();
  renderAt("/local/auxtel?date=2024-10-23");
  fireEvent.click(await screen.findByRole("button", { name: /2024-10-23/ }));
  const dialog = await screen.findByRole("dialog", {
    name: "Choose date: AuxTel",
  });
  // The calendar may land after the picker opens; the marks follow it.
  const night = await within(dialog).findByTitle(
    "2024-10-23 · has data · Tonight's Movie",
  );
  expect(night.className).toContain("has-per-day");
  expect(
    within(dialog).getByTitle("2024-10-22 · has data · Tonight's Movie")
      .className,
  ).toContain("has-per-day");
  expect(
    within(dialog).getByText("Tonight's Movie").closest(".dp-title-key"),
  ).not.toBeNull();
});

test("a movie viewer's own picker carries no per-night marks", async () => {
  // Every day it offers is a movie night, so a mark would say nothing.
  stubPerDayMovies();
  renderAt("/local/auxtel/movies?date=2024-10-23");
  fireEvent.click(await screen.findByRole("button", { name: /2024-10-23/ }));
  const dialog = await screen.findByRole("dialog", {
    name: "Choose date: Tonight's Movie",
  });
  await within(dialog).findByTitle("2024-10-23 · movie");
  expect(dialog.querySelector(".has-per-day, .dp-title-key")).toBeNull();
});

test("per-day channel on a night without its artifact says so", async () => {
  stubPerDayMovies();
  renderAt("/local/auxtel/movies?date=2026-04-10");
  expect(
    await screen.findByText("No Tonight's Movie for 2026-04-10."),
  ).toBeDefined();
  expect(document.querySelector("video")).toBeNull();
  expect(screen.getByRole("link", { name: "Jump to current" })).toBeDefined();
});

test("per-day channel's date stepper walks the channel's nights in place", async () => {
  stubPerDayMovies();
  const { router } = renderAt("/local/auxtel/movies?date=2026-04-10");
  // On a per-day channel page the shell's picker ranges over the channel's
  // movie nights: stepping back from 2026-04-10 skips the camera's 2026-04-09
  // (no movie) to 2024-10-23, and stays in the movie viewer, not the Table.
  const prev = await screen.findByRole("button", {
    name: "Previous night with a movie",
  });
  await waitFor(() => expect((prev as HTMLButtonElement).disabled).toBe(false));
  fireEvent.click(prev);
  await waitFor(() =>
    expect(router.state.location.search).toBe("?date=2024-10-23"),
  );
  expect(router.state.location.pathname).toBe("/local/auxtel/movies");
  await waitFor(() =>
    expect(document.querySelector("video")?.getAttribute("src")).toContain(
      "/channels/movies/2024-10-23/final/movies.mp4",
    ),
  );
  // Only one date picker on the page: the shell's, marked as listing the
  // channel's movie nights rather than the camera's exposure dates.
  expect(document.querySelectorAll(".date-cluster")).toHaveLength(1);
  fireEvent.click(screen.getByRole("button", { name: /2024-10-23/ }));
  const dialog = screen.getByRole("dialog", {
    name: "Choose date: Tonight's Movie",
  });
  expect(within(dialog).getByText("nights with a movie")).toBeDefined();
});

// AuxTel's monitor channel, whose image transfers are cut off after three
// bytes for as long as the returned `link.broken` is left set.
function stubCutShortMonitor() {
  const link = { broken: true };
  globalThis.fetch = ((input: RequestInfo | URL) => {
    const url = String(input);
    if (url.includes("/channels/monitor/")) {
      let sent = false;
      const body = new ReadableStream<Uint8Array>({
        pull(ctl) {
          if (!sent) {
            sent = true;
            ctl.enqueue(new Uint8Array([1, 2, 3]));
          } else if (link.broken) ctl.error(new TypeError("network error"));
          else ctl.close();
        },
      });
      return Promise.resolve({
        ok: true,
        status: 200,
        headers: new Headers({ "content-type": "image/png" }),
        body,
      });
    }
    let body: unknown = { ok: true };
    if (/\/cameras\/auxtel\/calendar$/.test(url)) {
      body = { dates: ["2026-04-10"] };
    } else if (/\/cameras\/auxtel$/.test(url)) {
      body = {
        name: "auxtel",
        title: "AuxTel",
        channels: [{ name: "monitor", title: "Monitor", per_day: false }],
      };
    } else if (/\/dates\//.test(url)) {
      body = {
        per_day: {},
        metadata: {},
        channels: { monitor: [251, 252] },
        extensions: { monitor: { default: "png", exceptions: {} } },
      };
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
  }) as unknown as typeof fetch;
  return link;
}

test("a cut-short image keeps what arrived and the shell offers a reload", async () => {
  // The <img> fails (the proxy aborted the transfer); ProxiedImg fetches the
  // URL, gets three bytes before the connection drops, shows them, and the
  // topbar raises its notice — which navigating away clears.
  stubCutShortMonitor();
  const { router } = renderAt("/local/auxtel/monitor?seq=252&date=2026-04-10");
  const img = await screen.findByRole("img", { name: /monitor 252/ });
  expect(screen.queryByRole("button", { name: /Download interrupted/ })).toBeNull();
  fireEvent.error(img);
  expect(
    await screen.findByRole("button", { name: /Download interrupted · Reload/ }),
  ).toBeDefined();
  expect(img.getAttribute("src")).toMatch(/^blob:/);

  // The notice belongs to the page it was raised on.
  await act(() => router.navigate("/local/auxtel/monitor?seq=251&date=2026-04-10"));
  await waitFor(() =>
    expect(screen.queryByRole("button", { name: /Download interrupted/ })).toBeNull(),
  );
});

test("a cut-short image is fetched again once the tab's connection is back", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    const link = stubCutShortMonitor();
    renderAt("/local/auxtel/monitor?seq=252&date=2026-04-10");
    act(() => openLiveSockets());
    const img = await screen.findByRole("img", { name: /monitor 252/ });
    fireEvent.error(img);
    await screen.findByRole("button", { name: /Download interrupted/ });
    const partial = img.getAttribute("src");

    // The whole image replaces the part, and the offer to reload goes.
    link.broken = false;
    reconnectLive();
    await waitFor(() => expect(img.getAttribute("src")).not.toBe(partial));
    expect(img.getAttribute("src")).toMatch(/^blob:/);
    expect(screen.queryByRole("button", { name: /Download interrupted/ })).toBeNull();
  } finally {
    vi.useRealTimers();
  }
});

// A camera configured with all three per-row link templates, one date with a
// single seq carrying a "controller" metadata value (which feeds the
// {controller:default=O} placeholder).
function mockPerRowLinkCamera() {
  globalThis.fetch = ((input: RequestInfo | URL) => {
    const url = String(input);
    let body: unknown = { ok: true };
    if (/\/cameras\/auxtel\/calendar$/.test(url)) {
      body = { dates: ["2026-04-10"] };
    } else if (/\/cameras\/auxtel$/.test(url)) {
      body = {
        name: "auxtel",
        title: "AuxTel",
        channels: [{ name: "monitor", title: "Monitor Image", per_day: false }],
        metadata_columns: {},
        image_viewer_link:
          "http://ccs.lsst.org/view?image=AT_{controller:default=O}_{dayObs}_{seqNum:06}",
        quicklook_viewer_link:
          "https://usdf-rsp.slac.stanford.edu/q/{dayObs}{seqNum:05}",
        copy_row_template:
          'dataId = {"day_obs": {dayObs}, "seq_num": {seqNum}}',
      };
    } else if (/\/metadata\//.test(url)) {
      body = wholeMetadata({ "252": { controller: "C" } });
    } else if (/\/dates\//.test(url)) {
      body = {
        per_day: {},
        metadata: {},
        channels: { monitor: [252] },
        extensions: { monitor: { default: "png", exceptions: {} } },
      };
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
  }) as unknown as typeof fetch;
}

test("camera table shows per-row viewer, quicklook, and copy-row controls", async () => {
  mockPerRowLinkCamera();
  // The summit resolves the image viewer's internal host, so its column shows.
  renderAt("/summit/auxtel?date=2026-04-10");

  // The channel column header shows the human title, not the ref name. Scope to
  // the <th> (columnheader role): the angled-header overlay also draws the
  // label in a sibling layer, so a plain text query would match twice.
  expect(
    await screen.findByRole("columnheader", { name: "Monitor Image" }),
  ).toBeDefined();
  expect(screen.queryByText("monitor")).toBeNull();

  // Per-row action columns (viewer/quicklook/copy) have no header label.
  expect(screen.queryByRole("columnheader", { name: "Viewer" })).toBeNull();
  expect(screen.queryByRole("columnheader", { name: "Quicklook" })).toBeNull();

  // Viewer link fills the row's controller ("C"), the 8-digit date, and the
  // zero-padded seq. The controller comes from metadata, which lands a beat
  // after the grid (its own fetch), so wait for the filled href.
  const viewer = await screen.findByRole("link", { name: "Viewer" });
  await waitFor(() =>
    expect(viewer.getAttribute("href")).toBe(
      "http://ccs.lsst.org/view?image=AT_C_20260410_000252",
    ),
  );
  // Quicklook fills {seqNum:05}.
  const quicklook = screen.getByRole("link", { name: "Quicklook" });
  expect(quicklook.getAttribute("href")).toBe(
    "https://usdf-rsp.slac.stanford.edu/q/2026041000252",
  );
  // Copy-row button is present (its filled text rides on the title attribute).
  const copy = screen.getByRole("button", { name: "Copy row" });
  expect(copy.getAttribute("title")).toBe(
    'dataId = {"day_obs": 20260410, "seq_num": 252}',
  );

  // Download-metadata button is enabled once metadata has loaded; clicking it
  // builds a blob URL and triggers an anchor download.
  const createObjectURL = vi.fn(() => "blob:meta");
  const revokeObjectURL = vi.fn();
  globalThis.URL.createObjectURL = createObjectURL;
  globalThis.URL.revokeObjectURL = revokeObjectURL;
  const clicks: string[] = [];
  const realClick = HTMLAnchorElement.prototype.click;
  HTMLAnchorElement.prototype.click = function () {
    clicks.push((this as HTMLAnchorElement).download);
  };
  try {
    const download = screen.getByRole("button", { name: "Download metadata" });
    expect((download as HTMLButtonElement).disabled).toBe(false);
    download.click();
    expect(createObjectURL).toHaveBeenCalledOnce();
    expect(clicks).toEqual(["auxtel_2026-04-10_metadata.json"]);
    expect(revokeObjectURL).toHaveBeenCalledWith("blob:meta");
  } finally {
    HTMLAnchorElement.prototype.click = realClick;
  }
});

// The image viewer sits on the observatory's internal networks, so away from
// the summit and the base its column is dropped — the other per-row links,
// which point at public hosts, stay.
test("camera table hides the viewer link away from summit/base", async () => {
  mockPerRowLinkCamera();
  renderAt("/usdf/auxtel?date=2026-04-10");

  // Wait on a link that does survive, so the viewer's absence isn't just the
  // table not having rendered yet.
  const quicklook = await screen.findByRole("link", { name: "Quicklook" });
  expect(quicklook.getAttribute("href")).toBe(
    "https://usdf-rsp.slac.stanford.edu/q/2026041000252",
  );
  expect(screen.getByRole("button", { name: "Copy row" })).toBeDefined();
  expect(screen.queryByRole("link", { name: "Viewer" })).toBeNull();
});

// A camera whose mosaic_view_meta drives the live grid: one image tile
// (day_movie rendered as image here is irrelevant — media_type drives the
// element) and one metadata column. The newest seq is 252.
function mockMosaicCamera() {
  globalThis.fetch = ((input: RequestInfo | URL) => {
    const url = String(input);
    let body: unknown = { ok: true };
    if (/\/cameras\/lsstcam\/calendar$/.test(url)) {
      body = { dates: ["2026-04-10"] };
    } else if (/\/cameras\/lsstcam$/.test(url)) {
      body = {
        name: "lsstcam",
        title: "LSSTCam",
        channels: [{ name: "monitor", title: "Monitor", per_day: false }],
        mosaic_view_meta: [
          {
            channel: "monitor",
            media_type: "image",
            meta_columns: ["Exposure"],
          },
        ],
      };
    } else if (/\/metadata\//.test(url)) {
      body = wholeMetadata({ "252": { Exposure: 30 } });
    } else if (/\/dates\//.test(url)) {
      body = {
        per_day: {},
        metadata: {},
        channels: { monitor: [250, 251, 252] },
        extensions: { monitor: { default: "png", exceptions: {} } },
      };
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
  }) as unknown as typeof fetch;
}

test("mosaic suffix route wins over the channel catch-all", async () => {
  mockMosaicCamera();
  renderAt("/local/lsstcam/mosaic");
  // A live tile for the latest seq (252), with its chosen metadata column.
  const img = await screen.findByRole("img", { name: /Monitor 252/ });
  expect(img.getAttribute("src")).toContain(
    "/channels/monitor/2026-04-10/000252/image.png",
  );
  expect(screen.getByText("Exposure")).toBeDefined();
  // The value comes from metadata, which lands a beat after the tile.
  expect(await screen.findByText("30")).toBeDefined();
});

test("headerless=true hides the app shell (no breadcrumbs/tabs)", async () => {
  mockMosaicCamera();
  renderAt("/local/lsstcam/mosaic?headerless=true");
  // The tile still renders…
  await screen.findByRole("img", { name: /Monitor 252/ });
  // …but the app-shell chrome (breadcrumb nav, RubinTV crumb) is gone.
  expect(screen.queryByText("RubinTV")).toBeNull();
  expect(screen.queryByRole("navigation", { name: "Breadcrumb" })).toBeNull();
});

test("column picker defaults to configured columns and reset restores them", async () => {
  // One configured column (Exposure) + one data-only column (sky_mean) seen in
  // the metadata. Default shows only the configured one; the picker head's
  // count, search, and reset reflect that.
  globalThis.fetch = ((input: RequestInfo | URL) => {
    const url = String(input);
    let body: unknown = { ok: true };
    if (/\/cameras\/auxtel\/calendar$/.test(url)) {
      body = { dates: ["2026-04-10"] };
    } else if (/\/cameras\/auxtel$/.test(url)) {
      body = {
        name: "auxtel",
        title: "AuxTel",
        channels: [],
        metadata_columns: { Exposure: "Exposure time" },
      };
    } else if (/\/metadata\//.test(url)) {
      body = wholeMetadata({ "1": { Exposure: "30", sky_mean: "9000" } });
    } else if (/\/dates\//.test(url)) {
      body = { per_day: {}, metadata: {}, channels: {}, extensions: {} };
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
  }) as unknown as typeof fetch;

  renderAt("/local/auxtel?date=2026-04-10");

  // Default: 1 of 2 shown (only the configured Exposure column). The popover
  // count reads "<b>1</b> of 2" (the "of N" node sits beside the bold count).
  const toggle = await screen.findByRole("button", { name: /Columns 1\/2/ });
  fireEvent.click(toggle);
  expect(screen.getByText(/of 2/)).toBeDefined();

  // The search box filters the picker rows: "sky" matches the data-only column.
  const search = screen.getByLabelText("Search columns");
  fireEvent.change(search, { target: { value: "sky" } });
  expect(screen.getByText("sky_mean")).toBeDefined();
  // A non-matching query empties the list.
  fireEvent.change(search, { target: { value: "zzz" } });
  expect(screen.getByText(/no columns match/)).toBeDefined();
  fireEvent.change(search, { target: { value: "" } });

  // "all" shows both; "reset" returns to the configured default (1/2).
  fireEvent.click(screen.getByText("none"));
  await waitFor(() =>
    expect(screen.getByRole("button", { name: /Columns 0\/2/ })).toBeDefined(),
  );
  fireEvent.click(screen.getByText("all"));
  await waitFor(() =>
    expect(screen.getByRole("button", { name: /Columns 2\/2/ })).toBeDefined(),
  );
  fireEvent.click(screen.getByText("reset"));
  await waitFor(() =>
    expect(screen.getByRole("button", { name: /Columns 1\/2/ })).toBeDefined(),
  );
});

test("a metadata cell gets a colour class from its sibling _<col> indicator", async () => {
  globalThis.fetch = ((input: RequestInfo | URL) => {
    const url = String(input);
    let body: unknown = { ok: true };
    if (/\/cameras\/auxtel\/calendar$/.test(url)) {
      body = { dates: ["2026-04-10"] };
    } else if (/\/cameras\/auxtel$/.test(url)) {
      body = {
        name: "auxtel",
        title: "AuxTel",
        channels: [],
        metadata_columns: { Filter: "The filter" },
      };
    } else if (/\/metadata\//.test(url)) {
      // The "_Filter" indicator names the colour class for the Filter cell.
      body = wholeMetadata({ "7": { Filter: "z_20", _Filter: "bad" } });
    } else if (/\/dates\//.test(url)) {
      body = { per_day: {}, metadata: {}, channels: {}, extensions: {} };
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
  }) as unknown as typeof fetch;

  const { container } = renderAt("/local/auxtel?date=2026-04-10");
  const cell = await screen.findByText("z_20");
  expect(cell.tagName).toBe("TD");
  expect(cell.className).toContain("cell-bad");
  // The indicator key itself is not rendered as a column.
  expect(within(container).queryByText("_Filter")).toBeNull();
});

test("single-channel sidebar colours values, strips objects, and offers a download", async () => {
  globalThis.fetch = ((input: RequestInfo | URL) => {
    const url = String(input);
    let body: unknown = { ok: true };
    if (/\/cameras\/auxtel\/calendar$/.test(url)) {
      body = { dates: ["2026-04-10"] };
    } else if (/\/cameras\/auxtel$/.test(url)) {
      body = {
        name: "auxtel",
        title: "AuxTel",
        channels: [{ name: "monitor", title: "Monitor", per_day: false }],
        metadata_columns: {},
      };
    } else if (/\/metadata\//.test(url)) {
      body = wholeMetadata({
        "7": {
          Filter: "z_20",
          _Filter: "bad", // colour indicator for the Filter value
          Exposure: 30, // plain scalar, no colour
          Detail: { DISPLAY_VALUE: "x", extra: 1 }, // object value, stripped
        },
      });
    } else if (/\/dates\//.test(url)) {
      body = {
        per_day: {},
        metadata: {},
        channels: { monitor: [7] },
        extensions: { monitor: { default: "png", exceptions: {} } },
      };
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
  }) as unknown as typeof fetch;

  renderAt("/local/auxtel/monitor?seq=7&date=2026-04-10");

  // The Filter value carries the colour class named by its "_Filter" sibling.
  const filter = await screen.findByText("z_20");
  expect(filter.className).toContain("cell-bad");
  // A scalar without an indicator gets no colour class.
  expect(screen.getByText("30").className).not.toContain("cell-");
  // The "_Filter" indicator and the object value are not rendered as rows.
  expect(screen.queryByText("_Filter")).toBeNull();
  expect(screen.queryByText("Detail")).toBeNull();
  // The "open image in new tab" link points at the image and opens in a new tab.
  const openImage = screen.getByRole("link", {
    name: "Open image in new tab",
  });
  expect(openImage.getAttribute("href")).toContain(
    "/channels/monitor/2026-04-10/000007/image.png",
  );
  expect(openImage.getAttribute("target")).toBe("_blank");
  expect(openImage.getAttribute("download")).toBeNull();
});

test("single-channel metadata folds away and remembers its state globally", async () => {
  localStorage.removeItem("rubintv.channel.metaCollapsed");
  globalThis.fetch = ((input: RequestInfo | URL) => {
    const url = String(input);
    let body: unknown = { ok: true };
    if (/\/cameras\/auxtel\/calendar$/.test(url)) {
      body = { dates: ["2026-04-10"] };
    } else if (/\/cameras\/auxtel$/.test(url)) {
      body = {
        name: "auxtel",
        title: "AuxTel",
        channels: [{ name: "monitor", title: "Monitor", per_day: false }],
        metadata_columns: {},
      };
    } else if (/\/metadata\//.test(url)) {
      body = wholeMetadata({ "7": { Exposure: 30 } });
    } else if (/\/dates\//.test(url)) {
      body = {
        per_day: {},
        metadata: {},
        channels: { monitor: [7] },
        extensions: { monitor: { default: "png", exceptions: {} } },
      };
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
  }) as unknown as typeof fetch;

  const { unmount } = renderAt("/local/auxtel/monitor?seq=7&date=2026-04-10");

  // Open by default: the metadata value shows and a hide button is present.
  await screen.findByText("30");
  fireEvent.click(
    screen.getByRole("button", { name: "Hide exposure metadata" }),
  );

  // Collapsed: the values are gone, only the reopen button remains, and the
  // choice is persisted globally.
  expect(screen.queryByText("30")).toBeNull();
  expect(
    screen.getByRole("button", { name: "Show exposure metadata" }),
  ).toBeDefined();
  expect(localStorage.getItem("rubintv.channel.metaCollapsed")).toBe("true");

  // Remounting (a fresh visit) restores the collapsed state from storage.
  unmount();
  renderAt("/local/auxtel/monitor?seq=7&date=2026-04-10");
  await screen.findByRole("button", { name: "Show exposure metadata" });
  expect(screen.queryByText("30")).toBeNull();

  localStorage.removeItem("rubintv.channel.metaCollapsed");
});

test("single-channel view shows a strip linking sibling channels for the same exposure", async () => {
  globalThis.fetch = ((input: RequestInfo | URL) => {
    const url = String(input);
    let body: unknown = { ok: true };
    if (/\/cameras\/auxtel\/calendar$/.test(url)) {
      body = { dates: ["2026-04-10"] };
    } else if (/\/cameras\/auxtel$/.test(url)) {
      body = {
        name: "auxtel",
        title: "AuxTel",
        channels: [
          { name: "monitor", title: "Monitor", per_day: false },
          { name: "imexam", title: "ImExam", per_day: false },
          { name: "spec", title: "Spectrum", per_day: false },
        ],
        metadata_columns: {},
      };
    } else if (/\/metadata\//.test(url)) {
      body = wholeMetadata({ "7": { Exposure: 30 } });
    } else if (/\/dates\//.test(url)) {
      body = {
        per_day: {},
        metadata: {},
        // monitor + imexam carry seq 7; spec only has an earlier seq, so it
        // must not appear in the strip for this exposure.
        channels: { monitor: [7], imexam: [7], spec: [6] },
        extensions: {
          monitor: { default: "png", exceptions: {} },
          imexam: { default: "png", exceptions: {} },
        },
      };
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
  }) as unknown as typeof fetch;

  renderAt("/local/auxtel/monitor?seq=7&date=2026-04-10");

  const strip = await screen.findByRole("navigation", {
    name: "Channels for this exposure",
  });
  // The current channel is shown active (not a link); the sibling links to the
  // same seq+date; the channel without this seq is absent.
  const current = within(strip).getByText("Monitor");
  expect(current.getAttribute("aria-current")).toBe("page");
  expect(current.tagName).not.toBe("A");
  const sibling = within(strip).getByRole("link", { name: "ImExam" });
  expect(sibling.getAttribute("href")).toBe(
    "/local/auxtel/imexam?seq=7&date=2026-04-10",
  );
  expect(within(strip).queryByText("Spectrum")).toBeNull();
});

test("single-channel view shows a loading spinner until the image loads", async () => {
  globalThis.fetch = ((input: RequestInfo | URL) => {
    const url = String(input);
    let body: unknown = { ok: true };
    if (/\/cameras\/auxtel\/calendar$/.test(url)) {
      body = { dates: ["2026-04-10"] };
    } else if (/\/cameras\/auxtel$/.test(url)) {
      body = {
        name: "auxtel",
        title: "AuxTel",
        channels: [{ name: "monitor", title: "Monitor", per_day: false }],
        metadata_columns: {},
      };
    } else if (/\/metadata\//.test(url)) {
      body = wholeMetadata({ "7": { Exposure: 30 } });
    } else if (/\/dates\//.test(url)) {
      body = {
        per_day: {},
        metadata: {},
        channels: { monitor: [7] },
        extensions: { monitor: { default: "png", exceptions: {} } },
      };
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
  }) as unknown as typeof fetch;

  renderAt("/local/auxtel/monitor?seq=7&date=2026-04-10");

  // The image isn't loaded yet (jsdom never fires load on its own), so the
  // spinner is shown and the image carries the dimmed loading class.
  const img = await screen.findByRole("img", { name: /monitor 7/ });
  expect(screen.getByRole("status", { name: "Loading image" })).toBeDefined();
  expect(img.className).toContain("chv-img-loading");

  // Once the image fires load, the spinner clears and the dim is removed.
  fireEvent.load(img);
  await waitFor(() =>
    expect(screen.queryByRole("status", { name: "Loading image" })).toBeNull(),
  );
  expect(img.className).not.toContain("chv-img-loading");
});

test("date picker opens a year heatmap; selecting a data day sets ?date", async () => {
  globalThis.fetch = ((input: RequestInfo | URL) => {
    const url = String(input);
    let body: unknown = { ok: true };
    if (/\/cameras\/auxtel\/calendar$/.test(url)) {
      body = {
        dates: ["2026-04-10", "2025-08-30"],
        counts: { "2026-04-10": 1335, "2025-08-30": 171 },
        max_seq: { "2026-04-10": 1340, "2025-08-30": 174 },
      };
    } else if (/\/cameras\/auxtel$/.test(url)) {
      body = {
        name: "auxtel",
        title: "AuxTel",
        channels: [],
        metadata_columns: {},
      };
    } else if (/\/dates\//.test(url)) {
      body = { per_day: {}, metadata: {}, channels: {}, extensions: {} };
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
  }) as unknown as typeof fetch;

  const { router } = renderAt("/local/auxtel?date=2026-04-10");

  // Open the picker (defaults to the Months view) and switch to the heatmap.
  localStorage.removeItem("rubintv.datepicker.mode");
  const trigger = await screen.findByRole("button", { name: /2026-04-10/ });
  fireEvent.click(trigger);
  const dialog = await screen.findByRole("dialog", { name: /Choose date/ });
  fireEvent.click(within(dialog).getByRole("tab", { name: "Heatmap" }));
  // A year block per year with data is shown.
  expect(within(dialog).getByText("2026")).toBeDefined();
  expect(within(dialog).getByText("2025")).toBeDefined();

  // Clicking a heatmap day selects that date directly.
  const heatDay = within(dialog).getByTitle(/2025-08-30 · 171 exposures/);
  fireEvent.click(heatDay);
  await waitFor(() =>
    expect(router.state.location.search).toContain("date=2025-08-30"),
  );
});

test("All Sky date picker shows the has-data dot, not a max seq num", async () => {
  globalThis.fetch = ((input: RequestInfo | URL) => {
    const url = String(input);
    let body: unknown = { ok: true };
    if (/\/cameras\/allsky\/calendar$/.test(url)) {
      body = {
        dates: ["2026-04-10"],
        counts: { "2026-04-10": 25 },
        max_seq: { "2026-04-10": 25 },
      };
    } else if (/\/cameras\/allsky$/.test(url)) {
      body = {
        name: "allsky",
        title: "All Sky",
        live_view: true,
        channels: [],
        mosaic_view_meta: [],
      };
    } else if (/\/dates\//.test(url)) {
      body = { per_day: {}, metadata: {}, channels: {}, extensions: {} };
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
  }) as unknown as typeof fetch;

  localStorage.removeItem("rubintv.datepicker.mode"); // start on Months
  renderAt("/local/allsky?date=2026-04-10");
  const trigger = await screen.findByRole("button", { name: /2026-04-10/ });
  fireEvent.click(trigger);
  const dialog = await screen.findByRole("dialog", { name: /Choose date/ });
  // Month view — All Sky shows only the has-movie dot, no max seq, under a
  // heading naming the camera and what its days are.
  expect(within(dialog).getByTitle("2026-04-10 · movie")).toBeDefined();
  expect(within(dialog).queryByTitle(/max seq/)).toBeNull();
  expect(within(dialog).getByText("All Sky")).toBeDefined();
  expect(within(dialog).getByText("nights with a movie")).toBeDefined();
});

test("the shell holds back camera-specific header parts until the config lands", async () => {
  // Gate the camera config so the test controls when it lands; everything
  // else (calendar, payload) is served at once. The calendar plus a ?date= is
  // what used to make the shell draw a regular camera's date picker and Table
  // tab for All Sky (live-view: neither) while its config was in flight.
  let releaseCamera = () => {};
  const cameraGate = new Promise<void>((resolve) => {
    releaseCamera = resolve;
  });
  let calendarServed = false;
  globalThis.fetch = ((input: RequestInfo | URL) => {
    const url = String(input);
    let body: unknown = { ok: true };
    if (/\/cameras\/allsky\/calendar$/.test(url)) {
      calendarServed = true;
      body = { dates: ["2026-04-10"], counts: {}, max_seq: {} };
    } else if (/\/cameras\/allsky$/.test(url)) {
      return cameraGate.then(() => ({
        ok: true,
        json: () =>
          Promise.resolve({
            name: "allsky",
            title: "All Sky",
            live_view: true,
            channels: [],
            mosaic_view_meta: [],
          }),
      }));
    } else if (/\/dates\//.test(url)) {
      body = { per_day: {}, metadata: {}, channels: {}, extensions: {} };
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
  }) as unknown as typeof fetch;

  const { container } = renderAt("/local/allsky?date=2026-04-10");
  await waitFor(() => expect(calendarServed).toBe(true));
  // Pending: no picker, no tabs, no title — only invisible stand-ins holding
  // the title and tabs rows' height.
  expect(container.querySelector(".topbar-datepicker")).toBeNull();
  expect(screen.queryByRole("link", { name: "Table" })).toBeNull();
  expect(screen.queryByRole("heading", { level: 2 })).toBeNull();
  expect(container.querySelector(".title-row h2.is-pending")).not.toBeNull();
  expect(container.querySelector(".tabs .tab.is-pending")).not.toBeNull();

  // Landed: All Sky's own header — its title, and (live-view) still no
  // picker or tabs.
  releaseCamera();
  expect(
    await screen.findByRole("heading", { level: 2, name: "All Sky" }),
  ).toBeDefined();
  expect(container.querySelector(".topbar-datepicker")).toBeNull();
  expect(container.querySelector(".tabs")).toBeNull();
});

test("prev/next-day steppers move to adjacent dates with data", async () => {
  globalThis.fetch = ((input: RequestInfo | URL) => {
    const url = String(input);
    let body: unknown = { ok: true };
    if (/\/cameras\/auxtel\/calendar$/.test(url)) {
      // Newest-first: 04-10 (newest), 04-08, 04-05 (oldest).
      body = { dates: ["2026-04-10", "2026-04-08", "2026-04-05"] };
    } else if (/\/cameras\/auxtel$/.test(url)) {
      body = {
        name: "auxtel",
        title: "AuxTel",
        channels: [],
        metadata_columns: {},
      };
    } else if (/\/dates\//.test(url)) {
      body = { per_day: {}, metadata: {}, channels: {}, extensions: {} };
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
  }) as unknown as typeof fetch;

  const { router } = renderAt("/local/auxtel?date=2026-04-10");

  // On the newest date: "next day" (newer) is disabled; "previous day" enables
  // once the calendar loads.
  const next = await screen.findByRole("button", {
    name: /Next day with data/,
  });
  const prev = screen.getByRole("button", { name: /Previous day with data/ });
  expect((next as HTMLButtonElement).disabled).toBe(true);
  await waitFor(() => expect((prev as HTMLButtonElement).disabled).toBe(false));

  // Stepping to the previous day with data lands on 2026-04-08.
  fireEvent.click(prev);
  await waitFor(() =>
    expect(router.state.location.search).toContain("date=2026-04-08"),
  );
});

test("a ?seq_filter range narrows the table and surfaces as chips", async () => {
  globalThis.fetch = ((input: RequestInfo | URL) => {
    const url = String(input);
    let body: unknown = { ok: true };
    if (/\/cameras\/auxtel\/calendar$/.test(url)) {
      body = { dates: ["2026-04-10"] };
    } else if (/\/cameras\/auxtel$/.test(url)) {
      body = {
        name: "auxtel",
        title: "AuxTel",
        channels: [],
        metadata_columns: {},
      };
    } else if (/\/dates\//.test(url)) {
      body = {
        per_day: {},
        metadata: {},
        channels: { c: [10, 11, 12] },
        extensions: {},
      };
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
  }) as unknown as typeof fetch;

  renderAt("/local/auxtel?date=2026-04-10&seq_filter=gte11-lte12");
  // Only seqs in [11, 12] show; seq 10 is excluded by the URL range. Scope the
  // lookups to the table body: the same numbers also appear in the filter
  // chips above it, so an unscoped query is ambiguous.
  const tbody = await waitFor(() => {
    const b = document.querySelector("tbody") as HTMLElement;
    if (!within(b).queryByText("11")) throw new Error("not ready");
    return b;
  });
  expect(within(tbody).getByText("12")).toBeDefined();
  expect(within(tbody).queryByText("10")).toBeNull();
  // The range surfaces as removable filter chips.
  const chips = [...document.querySelectorAll(".filter-chip")].map(
    (c) => c.textContent,
  );
  expect(chips.some((t) => t?.includes("Seq.No") && t.includes("11"))).toBe(
    true,
  );
  expect(chips.some((t) => t?.includes("Seq.No") && t.includes("12"))).toBe(
    true,
  );
});

test("a ?seq_filter with a non-range operator (>) narrows the table", async () => {
  globalThis.fetch = ((input: RequestInfo | URL) => {
    const url = String(input);
    let body: unknown = { ok: true };
    if (/\/cameras\/auxtel\/calendar$/.test(url)) {
      body = { dates: ["2026-04-10"] };
    } else if (/\/cameras\/auxtel$/.test(url)) {
      body = {
        name: "auxtel",
        title: "AuxTel",
        channels: [],
        metadata_columns: {},
      };
    } else if (/\/dates\//.test(url)) {
      body = {
        per_day: {},
        metadata: {},
        channels: { c: [10, 11, 12] },
        extensions: {},
      };
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
  }) as unknown as typeof fetch;

  // "gt11" keeps only seq 12 — a non-range operator the range params couldn't carry.
  renderAt("/local/auxtel?date=2026-04-10&seq_filter=gt11");
  const body = await waitFor(() => {
    const b = document.querySelector("tbody") as HTMLElement;
    if (!within(b).queryByText("12")) throw new Error("not ready");
    return b;
  });
  expect(within(body).queryByText("10")).toBeNull();
  expect(within(body).queryByText("11")).toBeNull();
});

test("table filter narrows the rows and a chip clears it", async () => {
  globalThis.fetch = ((input: RequestInfo | URL) => {
    const url = String(input);
    let body: unknown = { ok: true };
    if (/\/cameras\/auxtel\/calendar$/.test(url)) {
      body = { dates: ["2026-04-10"] };
    } else if (/\/cameras\/auxtel$/.test(url)) {
      body = {
        name: "auxtel",
        title: "AuxTel",
        channels: [],
        metadata_columns: { Filter: "The filter" },
      };
    } else if (/\/metadata\//.test(url)) {
      body = wholeMetadata({
        "10": { Filter: "z_20" },
        "11": { Filter: "r_03" },
        "12": { Filter: "z_20" },
      });
    } else if (/\/dates\//.test(url)) {
      body = {
        per_day: {},
        metadata: {},
        channels: { c: [10, 11, 12] },
        extensions: {},
      };
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
  }) as unknown as typeof fetch;

  renderAt("/local/auxtel?date=2026-04-10");
  // All three seq rows present initially.
  expect(await screen.findByText("10")).toBeDefined();
  expect(screen.getByText("11")).toBeDefined();

  // Open the filter, pick the Filter column (default), set value "z_20", apply.
  fireEvent.click(screen.getByRole("button", { name: "Add or edit filters" }));
  const dialog = await screen.findByRole("dialog", { name: /Add filter/ });
  const value = within(dialog).getByLabelText("Filter value");
  fireEvent.change(value, { target: { value: "z_20" } });
  fireEvent.click(within(dialog).getByRole("button", { name: "add filter" }));

  // Only the z_20 rows (10, 12) remain; the r_03 row (11) is filtered out.
  await waitFor(() => expect(screen.queryByText("11")).toBeNull());
  expect(screen.getByText("10")).toBeDefined();
  expect(screen.getByText("12")).toBeDefined();
  // A chip shows the active filter; removing it restores all rows.
  const chip = document.querySelector(".filter-chip");
  expect(chip?.textContent).toContain("z_20");
  fireEvent.click(screen.getByTitle("Remove filter"));
  await waitFor(() => expect(screen.getByText("11")).toBeDefined());
});

test("filter bar counts rows and a chip edits its filter in place", async () => {
  globalThis.fetch = ((input: RequestInfo | URL) => {
    const url = String(input);
    let body: unknown = { ok: true };
    if (/\/cameras\/auxtel\/calendar$/.test(url)) {
      body = { dates: ["2026-04-10"] };
    } else if (/\/cameras\/auxtel$/.test(url)) {
      body = {
        name: "auxtel",
        title: "AuxTel",
        channels: [],
        metadata_columns: { Filter: "The filter" },
      };
    } else if (/\/metadata\//.test(url)) {
      body = wholeMetadata({
        "10": { Filter: "z_20" },
        "11": { Filter: "r_03" },
        "12": { Filter: "z_20" },
      });
    } else if (/\/dates\//.test(url)) {
      body = {
        per_day: {},
        metadata: {},
        channels: { c: [10, 11, 12] },
        extensions: {},
      };
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
  }) as unknown as typeof fetch;

  renderAt("/local/auxtel?date=2026-04-10");
  expect(await screen.findByText("11")).toBeDefined();

  fireEvent.click(screen.getByRole("button", { name: "Add or edit filters" }));
  const add = await screen.findByRole("dialog", { name: "Add filter" });
  fireEvent.change(within(add).getByLabelText("Filter value"), {
    target: { value: "z_20" },
  });
  fireEvent.click(within(add).getByRole("button", { name: "add filter" }));
  await waitFor(() => expect(screen.queryByText("11")).toBeNull());
  expect(screen.getByText("2 of 3 rows")).toBeDefined();

  // Clicking the chip opens the form seeded with the filter; updating it
  // replaces the filter rather than adding a second one.
  fireEvent.click(screen.getByTitle("Edit filter"));
  const edit = await screen.findByRole("dialog", { name: "Edit filter" });
  const value = within(edit).getByLabelText("Filter value") as HTMLInputElement;
  expect(value.value).toBe("z_20");
  fireEvent.change(value, { target: { value: "r_03" } });
  fireEvent.click(within(edit).getByRole("button", { name: "update filter" }));

  await waitFor(() => expect(screen.queryByText("10")).toBeNull());
  expect(screen.getByText("11")).toBeDefined();
  expect(document.querySelectorAll(".filter-chip")).toHaveLength(1);
  expect(screen.getByText("1 of 3 rows")).toBeDefined();
});

test("a Seq.No filter with a non-range operator (=) narrows the rows", async () => {
  globalThis.fetch = ((input: RequestInfo | URL) => {
    const url = String(input);
    let body: unknown = { ok: true };
    if (/\/cameras\/auxtel\/calendar$/.test(url)) {
      body = { dates: ["2026-04-10"] };
    } else if (/\/cameras\/auxtel$/.test(url)) {
      body = {
        name: "auxtel",
        title: "AuxTel",
        channels: [],
        metadata_columns: {},
      };
    } else if (/\/dates\//.test(url)) {
      body = {
        per_day: {},
        metadata: {},
        channels: { c: [10, 11, 12] },
        extensions: {},
      };
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
  }) as unknown as typeof fetch;

  const { router } = renderAt("/local/auxtel?date=2026-04-10");
  expect(await screen.findByText("10")).toBeDefined();

  // Open the filter, switch the column to Seq.No, choose "=", value 11.
  fireEvent.click(screen.getByRole("button", { name: "Add or edit filters" }));
  const dialog = await screen.findByRole("dialog", { name: /Add filter/ });
  const col = within(dialog).getByLabelText("Filter column");
  fireEvent.focus(col);
  fireEvent.change(col, { target: { value: "Seq" } });
  // The combo highlights the matched substring, so the label is split across
  // elements; match on the option's .name container instead.
  const seqOpt = await waitFor(() => {
    const el = [...dialog.querySelectorAll(".item .name")].find((n) =>
      n.textContent?.includes("Seq.No"),
    );
    if (!el) throw new Error("Seq.No option not yet present");
    return el;
  });
  fireEvent.click(seqOpt);
  fireEvent.change(within(dialog).getByLabelText("Operator"), {
    target: { value: "=" },
  });
  fireEvent.change(within(dialog).getByLabelText("Filter value"), {
    target: { value: "11" },
  });
  fireEvent.click(within(dialog).getByRole("button", { name: "add filter" }));

  // Only the seq-11 row remains — the "=" operator must actually apply.
  // Scope to the table body so the "11" in the filter chip isn't counted.
  const body = document.querySelector("tbody") as HTMLElement;
  await waitFor(() => expect(within(body).queryByText("10")).toBeNull());
  expect(within(body).getByText("11")).toBeDefined();
  expect(within(body).queryByText("12")).toBeNull();
  // The "=" filter is shareable: a bare value in ?seq_filter means equality.
  await waitFor(() =>
    expect(router.state.location.search).toContain("seq_filter=11"),
  );
});

test("column picker dismisses on Escape and on an outside click", async () => {
  // A camera + date whose metadata carries a column, so the picker has content.
  globalThis.fetch = ((input: RequestInfo | URL) => {
    const url = String(input);
    let body: unknown = { ok: true };
    if (/\/cameras\/auxtel\/calendar$/.test(url)) {
      body = { dates: ["2026-04-10"] };
    } else if (/\/cameras\/auxtel$/.test(url)) {
      body = {
        name: "auxtel",
        title: "AuxTel",
        channels: [],
        metadata_columns: {},
      };
    } else if (/\/metadata\//.test(url)) {
      body = wholeMetadata({ "1": { exposure_time: "30" } });
    } else if (/\/dates\//.test(url)) {
      body = { per_day: {}, metadata: {}, channels: {}, extensions: {} };
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
  }) as unknown as typeof fetch;

  renderAt("/local/auxtel?date=2026-04-10");
  const toggle = await screen.findByRole("button", { name: /Columns/ });

  // Escape closes it.
  fireEvent.click(toggle);
  expect(toggle.getAttribute("aria-expanded")).toBe("true");
  fireEvent.keyDown(document, { key: "Escape" });
  await waitFor(() =>
    expect(toggle.getAttribute("aria-expanded")).toBe("false"),
  );

  // An outside pointerdown closes it.
  fireEvent.click(toggle);
  expect(toggle.getAttribute("aria-expanded")).toBe("true");
  fireEvent.pointerDown(document.body);
  await waitFor(() =>
    expect(toggle.getAttribute("aria-expanded")).toBe("false"),
  );
});

test("night report renders folder tabs (text items + plot groups)", async () => {
  globalThis.fetch = ((input: RequestInfo | URL) => {
    const url = String(input);
    let body: unknown = { ok: true };
    if (/\/nightly-summary\//.test(url)) {
      body = {
        date: "2026-04-10",
        exists: true,
        text: [
          { type: "keyvalues", title: "Summary", content: { dome: "open" } },
        ],
        plots: [
          { key: "k1", group: "Seeing", filename: "seeing_vs_time.png" },
          { key: "k2", group: "Seeing", filename: "psf_fwhm.png" },
          { key: "k3", group: "Photometry", filename: "zeropoint.png" },
        ],
      };
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
  }) as unknown as typeof fetch;

  renderAt("/local/lsstcam/nightly-summary?date=2026-04-10");
  // One tab per text item, one per plot group.
  expect(await screen.findByRole("tab", { name: /Summary/ })).toBeDefined();
  expect(screen.getByRole("tab", { name: /Seeing/ })).toBeDefined();
  expect(screen.getByRole("tab", { name: /Photometry/ })).toBeDefined();
  // The first (Summary) tab's key/value content shows by default.
  expect(screen.getByText("dome")).toBeDefined();
});

test("the pre-rename night-report URL redirects to the Nightly Summary", async () => {
  const { router } = renderAt("/local/lsstcam/night-report?date=2026-04-10");
  await waitFor(() =>
    expect(router.state.location.pathname).toBe("/local/lsstcam/nightly-summary"),
  );
  expect(router.state.location.search).toBe("?date=2026-04-10");
  // The summary view itself (the default stub has no report), not the 404.
  expect(await screen.findByText("No summary for this date.")).toBeDefined();
});

test("a night report plot enlarges on click and closes again", async () => {
  globalThis.fetch = ((input: RequestInfo | URL) => {
    const url = String(input);
    const body = /\/nightly-summary\//.test(url)
      ? {
          date: "2026-04-10",
          exists: true,
          text: [],
          plots: [
            { key: "k1", group: "Seeing", filename: "seeing_vs_time.png" },
            { key: "k2", group: "Seeing", filename: "psf_fwhm.png" },
          ],
        }
      : { ok: true };
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
  }) as unknown as typeof fetch;

  renderAt("/local/lsstcam/nightly-summary?date=2026-04-10");
  const open = await screen.findByRole("button", {
    name: "Enlarge seeing_vs_time.png",
  });
  expect(screen.queryByRole("dialog")).toBeNull();

  // Opens the plot that was clicked, at the same URL the grid loaded.
  fireEvent.click(open);
  const dialog = screen.getByRole("dialog", { name: "seeing_vs_time.png" });
  const img = within(dialog).getByRole("img", { name: "seeing_vs_time.png" });
  expect(img.getAttribute("src")).toMatch(
    /\/nightly-summary\/2026-04-10\/plot\/Seeing\/seeing_vs_time\.png$/,
  );

  // A press alone doesn't close it (see PlotModal), nor does the caption, whose
  // filename stays selectable.
  fireEvent.pointerDown(img);
  fireEvent.click(within(dialog).getByText("seeing_vs_time.png"));
  expect(screen.queryByRole("dialog")).not.toBeNull();

  // A click on the plot closes it, as do Escape and the close button.
  fireEvent.click(img);
  expect(screen.queryByRole("dialog")).toBeNull();

  fireEvent.click(open);
  fireEvent.keyDown(document, { key: "Escape" });
  expect(screen.queryByRole("dialog")).toBeNull();

  fireEvent.click(open);
  fireEvent.click(screen.getByRole("button", { name: "Close" }));
  expect(screen.queryByRole("dialog")).toBeNull();
});

test("/status resolves to the scan-status view, not a location", async () => {
  renderAt("/status");
  expect(await screen.findByText("Scan status")).toBeDefined();
});

test("/detectors resolves to the cluster-status view, not a location", async () => {
  renderAt("/detectors");
  expect(
    await screen.findByRole("heading", { name: "Cluster Status" }),
  ).toBeDefined();
});

test("/admin resolves to the admin view, not a location", async () => {
  renderAt("/admin");
  expect(await screen.findByRole("heading", { name: "Admin" })).toBeDefined();
});

// Shared stub for the live_view (All Sky) tests: a camera reporting live_view
// with a stills (image) and movies (video) channel, a two-date calendar, and a
// date payload with integer seqs. The newest date (2026-04-10) is "current".
function stubAllSky() {
  globalThis.fetch = ((input: RequestInfo | URL) => {
    const url = String(input);
    let body: unknown = { ok: true };
    if (/\/cameras\/allsky\/calendar$/.test(url)) {
      body = { dates: ["2026-04-10", "2026-04-09"] };
    } else if (/\/cameras\/allsky$/.test(url)) {
      body = {
        name: "allsky",
        title: "All Sky",
        channels: [
          { name: "stills", title: "Current Image", per_day: false },
          { name: "movies", title: "Current Movie", per_day: false },
        ],
        live_view: true,
        mosaic_view_meta: [
          { channel: "stills", media_type: "image", meta_columns: [] },
          { channel: "movies", media_type: "video", meta_columns: [] },
        ],
      };
    } else if (/\/dates\//.test(url)) {
      body = {
        per_day: {},
        metadata: {},
        channels: { stills: [1, 2, 3], movies: [5, 8] },
        extensions: {
          stills: { default: "jpg", exceptions: {} },
          movies: { default: "mp4", exceptions: {} },
        },
      };
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
  }) as unknown as typeof fetch;
}

test("a live_view camera renders the live-view panel, not the table", async () => {
  // CameraTable should delegate to the AllSky panel for a live_view camera.
  stubAllSky();
  const { container } = renderAt("/local/allsky?date=2026-04-10");
  expect(await screen.findByText("All Sky")).toBeDefined();
  expect(container.querySelector(".live-view-media")).not.toBeNull();
  expect(container.querySelector("table.data-table")).toBeNull();
});

test("a live_view camera shows no Table or Channels tabs", async () => {
  stubAllSky();
  renderAt("/local/allsky?date=2026-04-10");
  // Wait for the panel to mount so tabs (if any) would have rendered.
  await screen.findByText("All Sky");
  expect(screen.queryByRole("link", { name: /^Table$/ })).toBeNull();
  expect(screen.queryByRole("link", { name: /^Channels/ })).toBeNull();
});

test("current All Sky date shows latest still and movie at their max seq", async () => {
  stubAllSky();
  // Newest date in the calendar -> live mode: still (seq 3) + movie (seq 8).
  renderAt("/local/allsky?date=2026-04-10");
  const still = await screen.findByRole("img", { name: /Current Image 3/ });
  expect(still.getAttribute("src")).toContain(
    "/channels/stills/2026-04-10/000003/image.jpg",
  );
  const movie = document.querySelector("video");
  expect(movie?.getAttribute("src")).toContain(
    "/channels/movies/2026-04-10/000008/image.mp4",
  );
  // The still opens in a new tab; the movie downloads. Each targets exactly
  // the media its tile shows.
  const openImage = screen.getByRole("link", { name: "Open image in new tab" });
  const dlMovie = screen.getByRole("link", { name: "Download movie" });
  expect(openImage.getAttribute("href")).toBe(still.getAttribute("src"));
  expect(openImage.getAttribute("target")).toBe("_blank");
  expect(openImage.hasAttribute("download")).toBe(false);
  expect(dlMovie.getAttribute("href")).toBe(movie?.getAttribute("src"));
  expect(dlMovie.hasAttribute("download")).toBe(true);
  // The live movie is captioned with its frame range, 1 -> its seq.
  expect(screen.getByTitle("Movie of frames 1 to 8").textContent).toBe("#1#8");
});

test("a link to today's All Sky waits for the calendar, not the final movie", async () => {
  // Hold the calendar back: until it lands the view can't tell today from a
  // past day, and must not guess "historical" (which would request a final
  // movie that doesn't exist yet) or claim there's no imagery.
  stubAllSky();
  const stubbed = globalThis.fetch;
  let releaseCalendar!: () => void;
  const calendarGate = new Promise<void>((r) => (releaseCalendar = r));
  globalThis.fetch = ((input: RequestInfo | URL) =>
    /\/calendar$/.test(String(input))
      ? calendarGate.then(() => stubbed(input))
      : stubbed(input)) as typeof fetch;

  renderAt("/local/allsky?date=2026-04-10");
  // Camera config has landed (title shown) while the calendar is pending.
  await screen.findByText("All Sky");
  expect(document.querySelector("video")).toBeNull();
  expect(screen.queryByText(/No imagery yet/)).toBeNull();

  releaseCalendar();
  await waitFor(() =>
    expect(document.querySelector("video")?.getAttribute("src")).toContain(
      "/channels/movies/2026-04-10/000008/image.mp4",
    ),
  );
});

test("historical All Sky date shows the final movie only, no stills", async () => {
  stubAllSky();
  // An older date -> historical mode: movie at the "final" sentinel, no still.
  renderAt("/local/allsky?date=2026-04-09");
  // The caption is a download link for the movie, in place of a title.
  const download = await screen.findByRole("link", { name: "Download movie" });
  const movie = document.querySelector("video");
  expect(movie?.getAttribute("src")).toContain(
    "/channels/movies/2026-04-09/final/movie.mp4",
  );
  expect(download.getAttribute("href")).toBe(movie?.getAttribute("src"));
  expect(download.hasAttribute("download")).toBe(true);
  expect(screen.queryByText("Current Movie")).toBeNull();
  // No stills tile for a past day.
  expect(screen.queryByText("Current Image")).toBeNull();
  expect(document.querySelector("img")).toBeNull();
});

test("home renders", async () => {
  renderAt("/");
  // The launcher home carries the brand (the one place it appears): the
  // RubinTV logo with the name beside it.
  const logo = await screen.findByRole("img", { name: "RubinTV" });
  expect(logo.textContent).toBe("RubinTV");
});

test("home sets the browser tab title to the app name", async () => {
  renderAt("/");
  await waitFor(() => expect(document.title).toBe("RubinTV"));
});

test("static pages set a reflective tab title", async () => {
  renderAt("/status");
  await waitFor(() => expect(document.title).toBe("Scan status · RubinTV"));

  renderAt("/admin");
  await waitFor(() => expect(document.title).toBe("Admin · RubinTV"));
});

test("the camera table sets a tab title from the camera and date", async () => {
  // Reuse the All Sky stub's sibling: a plain camera with a title and a date in
  // the URL. The default stub returns empty collections, so the camera config
  // (and thus its title) isn't available; assert the URL-param fallback + date.
  renderAt("/local/lsstcam?date=2026-04-10");
  await waitFor(() =>
    expect(document.title).toBe("lsstcam · 2026-04-10 · RubinTV"),
  );
});

test("camera table shows an empty-state notice, not the table, when a date has no data", async () => {
  // The default stub resolves the date payload with empty channels/metadata,
  // so there are no rows: show the tidy notice instead of a bare angled header.
  const { container } = renderAt("/local/lsstcam?date=2026-04-10");
  expect(await screen.findByText(/No data for 2026-04-10/)).toBeDefined();
  expect(container.querySelector("table.data-table")).toBeNull();
});

// The remembered camera-tab preference (rubintv.cameraTab) carries a user's
// Table/Channels choice to the next camera they open. A camera with a real
// (non-per-day) channel offers the Channels tab, and the location page has a
// card for it; the default stub's other endpoints stay empty.
function stubChannelCamera() {
  // Each date payload has one more exposure than the last, so a refetch
  // redraws the table.
  let payloads = 0;
  globalThis.fetch = ((input: RequestInfo | URL) => {
    const url = String(input);
    let body: unknown = { ok: true };
    if (/\/cameras\/lsstcam\/calendar$/.test(url)) {
      body = { dates: ["2026-04-10"] };
    } else if (/\/cameras\/lsstcam$/.test(url)) {
      body = {
        name: "lsstcam",
        title: "LSSTCam",
        channels: [{ name: "monitor", title: "Monitor", per_day: false }],
      };
    } else if (/\/dates\//.test(url)) {
      payloads += 1;
      body = {
        per_day: {},
        metadata: {},
        channels: { monitor: Array.from({ length: payloads }, (_, i) => i + 1) },
        extensions: {},
      };
    } else if (/\/api\/locations\/local$/.test(url)) {
      body = {
        name: "local",
        title: "Local",
        camera_groups: [
          {
            label: "Cameras",
            cameras: [
              {
                name: "lsstcam",
                title: "LSSTCam",
                online: true,
                latest_date: "2026-04-10",
                primary_image: null,
              },
            ],
          },
        ],
        has_cluster_status: false,
      };
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
  }) as unknown as typeof fetch;
}

const seqRows = () =>
  [...document.querySelectorAll("td.seq")].map((td) => td.textContent);

// Open the camera the way a user does, from its card on the location page.
async function openCameraFromItsCard() {
  const rendered = renderAt("/local");
  fireEvent.click(await screen.findByRole("link", { name: /LSSTCam/ }));
  return rendered;
}

test("a remembered Channels choice opens the next camera on its Channels tab", async () => {
  localStorage.setItem("rubintv.cameraTab", "channels");
  stubChannelCamera();
  // The card links to the bare base (Table) route: with the preference set
  // and this camera offering Channels, we redirect to the Channels tab.
  const { router } = await openCameraFromItsCard();
  await waitFor(() =>
    expect(router.state.location.pathname).toBe("/local/lsstcam/channels"),
  );
  expect(await screen.findByText("Image channels")).toBeDefined();
  localStorage.removeItem("rubintv.cameraTab");
});

test("a camera URL that is loaded, not followed, opens on the view it names", async () => {
  // A bookmark, a reload or a pasted link asks for the Table by its URL, so
  // the preference doesn't send it to Channels.
  localStorage.setItem("rubintv.cameraTab", "channels");
  stubChannelCamera();
  const { router } = renderAt("/local/lsstcam");
  await waitFor(() => expect(seqRows()).toEqual(["1"]));
  expect(router.state.location.pathname).toBe("/local/lsstcam");
  // The Table is this tab's choice now; what other tabs start from is not
  // changed by a page merely being loaded.
  expect(sessionStorage.getItem("rubintv.cameraTab")).toBe("table");
  expect(localStorage.getItem("rubintv.cameraTab")).toBe("channels");
  localStorage.removeItem("rubintv.cameraTab");
});

test("Back from Channels returns to the Table, which the next camera then opens on", async () => {
  localStorage.removeItem("rubintv.cameraTab");
  stubChannelCamera();
  const { router } = await openCameraFromItsCard();
  fireEvent.click(await screen.findByRole("link", { name: /^Channels/ }));
  await waitFor(() =>
    expect(router.state.location.pathname).toBe("/local/lsstcam/channels"),
  );
  // This tab now prefers Channels, and Back still reaches the Table.
  await act(() => router.navigate(-1));
  await waitFor(() => expect(seqRows().length).toBeGreaterThan(0));
  expect(router.state.location.pathname).toBe("/local/lsstcam");

  // Having come back to the Table, the tab opens its next camera there.
  await act(() => router.navigate("/local"));
  fireEvent.click(await screen.findByRole("link", { name: /LSSTCam/ }));
  await waitFor(() => expect(seqRows().length).toBeGreaterThan(0));
  expect(router.state.location.pathname).toBe("/local/lsstcam");
  localStorage.removeItem("rubintv.cameraTab");
});

test("Back to Channels makes it the view the next camera opens on", async () => {
  localStorage.removeItem("rubintv.cameraTab");
  stubChannelCamera();
  const { router } = await openCameraFromItsCard();
  fireEvent.click(await screen.findByRole("link", { name: /^Channels/ }));
  await screen.findByText("Image channels");
  // To the Table by its tab, which picks it; then Back, to Channels.
  fireEvent.click(screen.getByRole("link", { name: "Table" }));
  await waitFor(() => expect(seqRows().length).toBeGreaterThan(0));
  await act(() => router.navigate(-1));
  await screen.findByText("Image channels");

  await act(() => router.navigate("/local"));
  fireEvent.click(await screen.findByRole("link", { name: /LSSTCam/ }));
  await waitFor(() =>
    expect(router.state.location.pathname).toBe("/local/lsstcam/channels"),
  );
  localStorage.removeItem("rubintv.cameraTab");
});

test("a live-view camera's page is not a Table to come back to", async () => {
  // All Sky has neither tab; loading it leaves the tab's choice alone.
  sessionStorage.setItem("rubintv.cameraTab", "channels");
  stubAllSky();
  const { container } = renderAt("/local/allsky");
  await waitFor(() =>
    expect(container.querySelector(".live-view-media")).not.toBeNull(),
  );
  expect(sessionStorage.getItem("rubintv.cameraTab")).toBe("channels");
});

test("picking Channels in another browser tab doesn't move an open Table", async () => {
  localStorage.removeItem("rubintv.cameraTab");
  stubChannelCamera();
  const { router } = await openCameraFromItsCard();
  await waitFor(() => expect(seqRows()).toEqual(["1"]));

  // The other tab's choice lands in the storage every tab shares; then a new
  // exposure redraws this tab's table.
  localStorage.setItem("rubintv.cameraTab", "channels");
  act(() =>
    pushLiveMessage({
      type: "channelData",
      location: "local",
      camera: "lsstcam",
      date: "2026-04-10",
    }),
  );
  await waitFor(() => expect(seqRows().length).toBe(2));
  expect(router.state.location.pathname).toBe("/local/lsstcam");
  localStorage.removeItem("rubintv.cameraTab");
});

test("the default (Table) preference leaves the base route on the Table view", async () => {
  localStorage.removeItem("rubintv.cameraTab");
  stubChannelCamera();
  const { router } = renderAt("/local/lsstcam");
  // No stored preference → the table stays put (no redirect to /channels).
  expect(await screen.findByRole("link", { name: /^Channels/ })).toBeDefined();
  expect(router.state.location.pathname).toBe("/local/lsstcam");
});

test("a stored Channels preference does not hijack a deep link with params", async () => {
  localStorage.setItem("rubintv.cameraTab", "channels");
  stubChannelCamera();
  // A base route that already carries params (e.g. a shared ?date= link) must
  // render the table, not be redirected — the redirect only fires from a bare
  // camera visit so it never drops a deep link's query string.
  const { router } = renderAt("/local/lsstcam?date=2026-04-10");
  expect(await screen.findByRole("link", { name: /^Channels/ })).toBeDefined();
  expect(router.state.location.pathname).toBe("/local/lsstcam");
  localStorage.removeItem("rubintv.cameraTab");
});

test("clicking the Channels tab records the preference for the next camera", async () => {
  localStorage.removeItem("rubintv.cameraTab");
  stubChannelCamera();
  const { router } = renderAt("/local/lsstcam?date=2026-04-10");
  const channels = await screen.findByRole("link", { name: /^Channels/ });
  fireEvent.click(channels);
  await waitFor(() =>
    expect(router.state.location.pathname).toBe("/local/lsstcam/channels"),
  );
  expect(localStorage.getItem("rubintv.cameraTab")).toBe("channels");
  localStorage.removeItem("rubintv.cameraTab");
});

test("stepping the date from Channels stores Table as the wanted tab", async () => {
  // A date action (here the prev-day stepper) is inherently a Table action, so
  // it flips the remembered tab to Table and takes the user to that date's
  // Table — the next camera then opens on its Table too. Two dates so the
  // stepper is enabled.
  localStorage.setItem("rubintv.cameraTab", "channels");
  globalThis.fetch = ((input: RequestInfo | URL) => {
    const url = String(input);
    let body: unknown = { ok: true };
    if (/\/cameras\/lsstcam\/calendar$/.test(url)) {
      body = { dates: ["2026-04-10", "2026-04-08"] };
    } else if (/\/cameras\/lsstcam$/.test(url)) {
      body = {
        name: "lsstcam",
        title: "LSSTCam",
        channels: [{ name: "monitor", title: "Monitor", per_day: false }],
      };
    } else if (/\/dates\//.test(url)) {
      body = { per_day: {}, metadata: {}, channels: {}, extensions: {} };
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
  }) as unknown as typeof fetch;

  const { router } = renderAt("/local/lsstcam/channels?date=2026-04-10");
  const prev = await screen.findByRole("button", {
    name: /Previous day with data/,
  });
  await waitFor(() => expect((prev as HTMLButtonElement).disabled).toBe(false));
  fireEvent.click(prev);

  // Navigated to that date's Table, and Table is now the stored preference.
  await waitFor(() =>
    expect(router.state.location.pathname).toBe("/local/lsstcam"),
  );
  expect(localStorage.getItem("rubintv.cameraTab")).toBe("table");
  localStorage.removeItem("rubintv.cameraTab");
});

// ── URL validation / 404 ─────────────────────────────────────────────────
// Bad locations and cameras used to be accepted by the router and render a
// half-built shell (breadcrumbs and tabs for something that isn't there, with
// "Could not load" in the body). They now resolve to the 404 page.

test("an unknown location renders the 404 page, not a location shell", async () => {
  globalThis.fetch = ((input: RequestInfo | URL) => {
    const url = String(input);
    const body = url.endsWith("/api/locations")
      ? [{ name: "summit", title: "Summit" }]
      : { camera_groups: [] };
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
  }) as unknown as typeof fetch;

  // Note: renderAt's seeding leaves a populated list alone, so "nowhere" is
  // genuinely absent from the config here.
  renderAt("/nowhere");
  expect(await screen.findByText("No such location")).toBeDefined();
  expect(screen.getByText("404")).toBeDefined();
  // The name that failed is echoed, so a typo is obvious.
  expect(screen.getByText("nowhere")).toBeDefined();
  // The shell must not dress the 404 as the location it couldn't find.
  expect(screen.queryByRole("link", { name: "nowhere" })).toBeNull();
});

test("an unknown camera 404s and offers its location as the way back", async () => {
  globalThis.fetch = ((input: RequestInfo | URL) => {
    const url = String(input);
    if (url.endsWith("/api/locations")) {
      return Promise.resolve({
        ok: true,
        json: () => Promise.resolve([{ name: "local", title: "Local" }]),
      });
    }
    // The backend 404s an unknown camera; the guard reads that as "missing".
    if (/\/cameras\/nosuchcam$/.test(url)) {
      return Promise.resolve({
        ok: false,
        status: 404,
        json: () => Promise.resolve({}),
      });
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve({}) });
  }) as unknown as typeof fetch;

  renderAt("/local/nosuchcam");
  expect(await screen.findByText("No such camera")).toBeDefined();
  const back = screen.getByRole("link", { name: /Back to local/ });
  expect(back.getAttribute("href")).toBe("/local");
  // No tabs or date picker for a camera that doesn't exist.
  expect(screen.queryByRole("button", { name: /day with data/ })).toBeNull();
});

test("a channel the camera doesn't have 404s", async () => {
  globalThis.fetch = ((input: RequestInfo | URL) => {
    const url = String(input);
    let body: unknown = {};
    if (url.endsWith("/api/locations")) {
      body = [{ name: "local", title: "Local" }];
    } else if (/\/cameras\/auxtel$/.test(url)) {
      body = {
        name: "auxtel",
        title: "AuxTel",
        channels: [
          { name: "monitor", title: "Monitor", label: "raw", per_day: false },
        ],
      };
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
  }) as unknown as typeof fetch;

  renderAt("/local/auxtel/not_a_channel?seq=1&date=2026-04-10");
  expect(await screen.findByText("No such channel")).toBeDefined();
  // Back goes up to the camera, which does exist.
  expect(
    screen.getByRole("link", { name: /Back to auxtel/ }).getAttribute("href"),
  ).toBe("/local/auxtel");
});

test("a path matching no route at all renders the 404 with a way home", async () => {
  // Previously this matched nothing and the Layout rendered an empty outlet —
  // a blank page with no way back.
  renderAt("/local/auxtel/monitor/deeper/still");
  expect(await screen.findByText("Page not found")).toBeDefined();
  expect(screen.getByRole("link", { name: /Go to home/ })).toBeDefined();
});

// A valid deep link must never flash the 404 while the config that validates
// it is still in flight — the guard stays transparent until the answer is in.
test("a valid camera deep link never renders the 404 while config loads", async () => {
  let resolveLocations: (v: unknown) => void = () => {};
  const pending = new Promise((r) => {
    resolveLocations = r;
  });
  globalThis.fetch = ((input: RequestInfo | URL) => {
    const url = String(input);
    if (url.endsWith("/api/locations")) {
      return pending.then(() => ({
        ok: true,
        json: () => Promise.resolve([{ name: "local", title: "Local" }]),
      }));
    }
    let body: unknown = {};
    if (/\/cameras\/auxtel$/.test(url)) {
      body = { name: "auxtel", title: "AuxTel", channels: [] };
    } else if (/calendar$/.test(url)) {
      body = { dates: [] };
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
  }) as unknown as typeof fetch;

  renderAt("/local/auxtel");
  // While /api/locations is still in flight there is no 404 on screen.
  expect(screen.queryByText("404")).toBeNull();
  await act(async () => {
    resolveLocations(null);
    await pending;
  });
  // And none once it has answered and the page is up.
  await screen.findByText("No dates with data for this camera yet.");
  expect(screen.queryByText("404")).toBeNull();
});

// A transient failure of the config fetch is not evidence the URL is wrong;
// 404ing on a network blip would eject users from pages that really exist.
test("a failed locations fetch does not 404 a real page", async () => {
  globalThis.fetch = ((input: RequestInfo | URL) => {
    const url = String(input);
    if (url.endsWith("/api/locations")) {
      return Promise.reject(new Error("network down"));
    }
    let body: unknown = {};
    if (/\/cameras\/auxtel$/.test(url)) {
      body = { name: "auxtel", title: "AuxTel", channels: [] };
    } else if (/calendar$/.test(url)) {
      body = { dates: [] };
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
  }) as unknown as typeof fetch;

  renderAt("/local/auxtel");
  // The page itself, which is shown only once the guard has made up its
  // mind: after the fetch has failed and its one retry (a second later) has
  // too. Looking for no 404 before then finds none whatever the guard does.
  await screen.findByText("No dates with data for this camera yet.", undefined, {
    timeout: 10_000,
  });
  expect(screen.queryByText("404")).toBeNull();
}, 15_000);

test("a metadata change asks the server for the difference from the held version", async () => {
  // The page loads the document and its version over REST; when the server
  // says metadata.json was rewritten, the tab asks again citing that version
  // so the server can answer with just the difference, and applies it.
  const asked: (string | null)[] = [];
  globalThis.fetch = ((input: RequestInfo | URL) => {
    const url = String(input);
    let body: unknown = { ok: true };
    if (/\/cameras\/lsstcam\/calendar$/.test(url)) {
      body = { dates: ["2026-04-10"] };
    } else if (/\/cameras\/lsstcam$/.test(url)) {
      body = {
        name: "lsstcam",
        title: "LSSTCam",
        channels: [
          { name: "monitor", title: "Monitor", label: "raw", per_day: false },
        ],
        metadata_columns: { Exposure: "Exposure time" },
      };
    } else if (/\/metadata\/2026-04-10\/changes/.test(url)) {
      const since = new URL(url, "http://x").searchParams.get("since");
      asked.push(since);
      body =
        since === null
          ? wholeMetadata({ "250": { Exposure: 30 } }, '"v1"')
          : {
              etag: '"v2"',
              since,
              rows: { "250": { Exposure: 31 } },
              removed: [],
            };
    } else if (/\/dates\//.test(url)) {
      body = {
        date: "2026-04-10",
        per_day: {},
        metadata: {},
        channels: { monitor: [250] },
        extensions: { monitor: { default: "png", exceptions: {} } },
      };
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
  }) as unknown as typeof fetch;

  renderAt("/local/lsstcam?date=2026-04-10");
  await screen.findByRole("columnheader", { name: "Monitor" });
  expect(await screen.findByText("30")).toBeDefined();
  act(() => openLiveSockets());
  // The subscription is per camera: the date plays no part in it.
  await waitFor(() =>
    expect(sentLiveFrames()).toContainEqual({
      action: "subscribe",
      topic: "camera",
      location: "local",
      camera: "lsstcam",
    }),
  );

  const frame = { location: "local", camera: "lsstcam", date: "2026-04-10" };
  act(() => pushLiveMessage({ type: "metadata", ...frame }));
  expect(await screen.findByText("31")).toBeDefined();
  expect(asked).toEqual([null, '"v1"']);
});
