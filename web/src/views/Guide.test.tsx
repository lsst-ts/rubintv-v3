import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { BASE } from "../lib/basePath";
import { createQueryClient } from "../lib/queryClient";
import { Guide } from "./Guide";
import type { GuideBlocksOut, GuideConfigOut, ProgramNamesOut } from "../lib/types";

// The view mounts the vendored d3 timeline into jsdom; d3 and astronomy-engine
// are pure JS so the SVG really renders (with the 800px minimum width, since
// jsdom reports no layout).

// jsdom's window.scrollTo only logs "not implemented"; the timeline scrolls
// to today's row on mount and to a block on selection.
beforeEach(() => {
  window.scrollTo = () => {};
});

const config: GuideConfigOut = {
  enabled: true,
  instruments: [
    {
      name: "lsstcam",
      location: "summit",
      camera: "lsstcam",
      image_viewer_link: "http://fits.example/{dayObs}_{seqNum:06}",
      quicklook_viewer_link: null,
    },
  ],
  day_start_utc_hour: 12,
  max_gap_minutes: 15,
};

// Two blocks on the 2025-04-12 observing night (UTC 12:00 rollover): one of
// 40 minutes, one of 2 minutes (hidden by the 5-minute filter).
const blocks: GuideBlocksOut = {
  instrument: "lsstcam",
  blocks: [
    {
      program: "BLOCK-T1",
      begin: "2025-04-13T01:00:00.000Z",
      end: "2025-04-13T01:40:00.000Z",
      seq_num_0: 10,
      seq_num_1: 50,
      day_obs: 20250412,
      day_obs_end: 20250412,
      n_exposures: 41,
      nights: [],
    },
    {
      program: "BLOCK-T2",
      begin: "2025-04-13T02:00:00.000Z",
      end: "2025-04-13T02:02:00.000Z",
      seq_num_0: 51,
      seq_num_1: 52,
      day_obs: 20250412,
      day_obs_end: 20250412,
      n_exposures: 2,
      nights: [],
    },
  ],
  loading: false,
  updated_at: "2025-04-13T03:00:00Z",
  // ConsDB was read a moment ago: the guide is current.
  checked_at: new Date().toISOString(),
  exposures: 43,
  error: null,
};

const programs: ProgramNamesOut = {
  names: { "BLOCK-T1": "A named block" },
  aliases: {},
  source: "snapshot",
  updated_at: null,
  error: null,
};

function mockApi(overrides: { config?: GuideConfigOut; blocks?: GuideBlocksOut } = {}) {
  const table: Record<string, unknown> = {
    "/guide": overrides.config ?? config,
    "/guide/lsstcam/blocks": overrides.blocks ?? blocks,
    "/guide/programs": programs,
  };
  globalThis.fetch = ((url: string) => {
    const path = url.replace(/^.*\/api/, "");
    const body = table[path];
    return Promise.resolve({
      ok: body !== undefined,
      status: body === undefined ? 404 : 200,
      json: () => Promise.resolve(body ?? { detail: "not found" }),
    });
  }) as unknown as typeof fetch;
}

function renderGuide(path = "/guide") {
  return render(
    <QueryClientProvider client={createQueryClient()}>
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route path="/guide" element={<Guide />} />
          <Route path="/guide/:instrument" element={<Guide />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

test("draws the blocks and reports the count", async () => {
  mockApi();
  const { container } = renderGuide();
  await waitFor(() =>
    expect(container.querySelectorAll("rect.block").length).toBeGreaterThan(0),
  );
  // The 2-minute block is filtered out, so exactly one rect on the timeline.
  expect(container.querySelectorAll("rect.block")).toHaveLength(1);
  expect(screen.getByRole("status").textContent).toContain("2 blocks");
  // A row per day from the first block through six months of future.
  expect(container.querySelectorAll(".y-axis .tick").length).toBeGreaterThan(150);
});

test("clicking a block fills the info panel with its details and links", async () => {
  mockApi();
  const { container } = renderGuide();
  const block = await waitFor(() => {
    const el = container.querySelector("rect.block");
    if (!el) throw new Error("no block yet");
    return el;
  });
  fireEvent.click(block);
  expect(screen.getByText("Block Information")).toBeDefined();
  expect(screen.getByText("BLOCK-T1")).toBeDefined();
  expect(screen.getByText("A named block")).toBeDefined();
  // The seq range links into the camera table, filtered to those exposures.
  // It opens in a new tab, outside the router, so it carries the app prefix.
  const range = screen.getByText("10 - 50") as HTMLAnchorElement;
  expect(range.tagName).toBe("A");
  expect(range.getAttribute("href")).toBe(
    `${BASE}/summit/lsstcam?date=2025-04-12&seq_filter=between10_50`,
  );
  // The observing day is the link to that night's camera page; the new-tab
  // icon is part of each link's accessible name.
  // (getByRole: the same date is also a y-axis tick label.)
  const rubintv = screen.getByRole("link", {
    name: "2025-04-12 (opens in a new tab)",
  }) as HTMLAnchorElement;
  expect(rubintv.getAttribute("href")).toBe(`${BASE}/summit/lsstcam?date=2025-04-12`);
  expect(screen.getByText("External links:")).toBeDefined();
  expect(screen.queryByText("RubinTV")).toBeNull();
  const fits = screen.getByText("FITS image viewer") as HTMLAnchorElement;
  expect(fits.getAttribute("href")).toBe("http://fits.example/20250412_000010");
  // Every link in the panel opens in a new tab and shows the icon saying so;
  // only the external ones withhold the referrer.
  const links = Array.from(container.querySelectorAll<HTMLAnchorElement>(".guide-panel-content a"));
  expect(links).toEqual([rubintv, range, fits]);
  for (const a of links) {
    expect(a.getAttribute("target")).toBe("_blank");
    expect(a.querySelector("svg.guide-newtab")).not.toBeNull();
  }
  expect(links.map((a) => a.getAttribute("rel"))).toEqual([
    "noopener",
    "noopener",
    "noopener noreferrer",
  ]);
});

test("an instrument with no camera page gets no links into the table", async () => {
  // Its seq range and observing day are still shown, as plain text.
  mockApi({
    config: {
      ...config,
      instruments: [{ ...config.instruments[0], location: null, camera: null }],
    },
  });
  const { container } = renderGuide();
  const block = await waitFor(() => {
    const el = container.querySelector("rect.block");
    if (!el) throw new Error("no block yet");
    return el;
  });
  fireEvent.click(block);
  expect(screen.getByText("Block Information")).toBeDefined();
  expect(screen.getByText("10 - 50").tagName).not.toBe("A");
  expect(container.querySelectorAll(".guide-panel-content a")).toHaveLength(0);
});

test("a guide that has never been updated says so", async () => {
  mockApi({ blocks: { ...blocks, updated_at: null } });
  renderGuide();
  await waitFor(() =>
    expect(screen.getByRole("status").textContent).toContain("updated never"),
  );
});

test("search finds programs by description and selects them", async () => {
  mockApi();
  const { container } = renderGuide();
  await waitFor(() =>
    expect(container.querySelectorAll("rect.block").length).toBeGreaterThan(0),
  );
  const input = screen.getByLabelText("Search programs") as HTMLInputElement;
  fireEvent.input(input, { target: { value: "named" } });
  const hit = await screen.findByText("BLOCK-T1", { selector: ".search-program" });
  fireEvent.click(hit);
  expect(screen.getByText("Block Information")).toBeDefined();
  expect(container.querySelector("rect.block.selected")).not.toBeNull();
});

test("a block across the day rollover is summarised once, under its first day", async () => {
  mockApi({
    blocks: {
      ...blocks,
      blocks: [
        {
          program: "BLOCK-T3",
          begin: "2025-04-13T11:00:00.000Z",
          end: "2025-04-13T13:00:00.000Z",
          seq_num_0: 60,
          seq_num_1: 90,
          day_obs: 20250412,
          day_obs_end: 20250413,
          n_exposures: 101,
          nights: [
            { day_obs: 20250412, seq_num_0: 60, seq_num_1: 70 },
            { day_obs: 20250413, seq_num_0: 1, seq_num_1: 90 },
          ],
        },
      ],
    },
  });
  const { container } = renderGuide();
  const parts = await waitFor(() => {
    const els = container.querySelectorAll("rect.block");
    if (els.length === 0) throw new Error("no blocks yet");
    return els;
  });
  // One rect either side of the 12:00 UTC rollover.
  expect(parts).toHaveLength(2);
  fireEvent.dblClick(parts[1]);
  expect(screen.getByText("Program Summary")).toBeDefined();
  const items = container.querySelectorAll<HTMLElement>(".guide-block-item");
  expect(items).toHaveLength(1);
  expect(items[0].dataset.day).toBe("2025-04-12");
  expect(Array.from(items[0].children).map((c) => c.textContent)).toEqual([
    "BLOCK-T3",
    "60–90",
    "2.00",
  ]);
  // Listed under its first night.
  expect(container.querySelector(".guide-block-night-head")!.textContent).toBe("2025-04-12");
  // The summary row selects both parts.
  fireEvent.click(items[0]);
  expect(container.querySelectorAll("rect.block.flash")).toHaveLength(2);
});

test("a block across day_obs rollovers links each night's part of its seq range", async () => {
  mockApi({
    config: {
      ...config,
      instruments: [
        { ...config.instruments[0], quicklook_viewer_link: "http://ql.example/{dayObs}_{seqNum:06}" },
      ],
    },
    blocks: {
      ...blocks,
      blocks: [
        {
          program: "BLOCK-T4",
          begin: "2025-04-13T11:00:00.000Z",
          end: "2025-04-15T11:00:00.000Z",
          seq_num_0: 300,
          seq_num_1: 4,
          day_obs: 20250412,
          day_obs_end: 20250414,
          n_exposures: 1404,
          nights: [
            { day_obs: 20250412, seq_num_0: 300, seq_num_1: 420 },
            { day_obs: 20250413, seq_num_0: 1, seq_num_1: 980 },
            { day_obs: 20250414, seq_num_0: 1, seq_num_1: 4 },
          ],
        },
      ],
    },
  });
  const { container } = renderGuide();
  const parts = await waitFor(() => {
    const els = container.querySelectorAll("rect.block");
    if (els.length === 0) throw new Error("no blocks yet");
    return els;
  });
  expect(parts).toHaveLength(3);
  const item = (label: string) =>
    Array.from(container.querySelectorAll(".info-item")).find(
      (el) => el.querySelector(".info-label")?.textContent === label,
    )!;
  const links = (label: string) =>
    Array.from(item(label).querySelectorAll("a")).map((a) => [
      a.textContent!.trim(),
      a.getAttribute("href"),
    ]);
  const open = vi.spyOn(window, "open").mockReturnValue(null);
  for (const [i, part] of Array.from(parts).entries()) {
    fireEvent.click(part);
    // Seq numbers restart each night, so whichever night's part is clicked
    // the panel links each night and that night's own seq range.
    expect(links("Observation Days:")).toEqual([
      ["2025-04-12", `${BASE}/summit/lsstcam?date=2025-04-12`],
      ["2025-04-13", `${BASE}/summit/lsstcam?date=2025-04-13`],
      ["2025-04-14", `${BASE}/summit/lsstcam?date=2025-04-14`],
    ]);
    expect(links("Sequence Ranges:")).toEqual([
      ["300 - 420", `${BASE}/summit/lsstcam?date=2025-04-12&seq_filter=between300_420`],
      ["1 - 980", `${BASE}/summit/lsstcam?date=2025-04-13&seq_filter=between1_980`],
      ["1 - 4", `${BASE}/summit/lsstcam?date=2025-04-14&seq_filter=between1_4`],
    ]);
    // O opens the range on the night clicked.
    fireEvent.keyDown(document, { key: "o" });
    expect(open).toHaveBeenLastCalledWith(links("Sequence Ranges:")[i][1], "_blank", "noopener");
    // Both viewer links, Quick Look first, open the block's first exposure:
    // a later night's own date with seq_num_0 would be some other exposure.
    expect(links("External links:")).toEqual([
      ["Quick Look viewer", "http://ql.example/20250412_000300"],
      ["FITS image viewer", "http://fits.example/20250412_000300"],
    ]);
  }
  open.mockRestore();
});

test("the FITS image viewer link is shown only on the summit and base networks", async () => {
  // A USDF deployment: Quick Look (on the RSP) still works there, the CCS
  // image viewer does not.
  mockApi({
    config: {
      ...config,
      instruments: [
        {
          ...config.instruments[0],
          location: "usdf",
          quicklook_viewer_link: "http://ql.example/{dayObs}_{seqNum:06}",
        },
      ],
    },
  });
  const { container } = renderGuide();
  const block = await waitFor(() => {
    const el = container.querySelector("rect.block");
    if (!el) throw new Error("no block yet");
    return el;
  });
  fireEvent.click(block);
  expect(screen.getByText("Quick Look viewer")).toBeDefined();
  expect(screen.queryByText("FITS image viewer")).toBeNull();
});

test("lists the instruments when there is more than one, marking the current one", async () => {
  mockApi({
    config: {
      ...config,
      instruments: [
        config.instruments[0],
        { ...config.instruments[0], name: "latiss", camera: "auxtel" },
      ],
    },
  });
  renderGuide();
  const nav = await screen.findByRole("navigation", { name: "Instrument" });
  const links = Array.from(nav.querySelectorAll("a"));
  expect(links.map((a) => a.textContent)).toEqual(["LSSTCAM", "LATISS"]);
  expect(links[0].getAttribute("aria-current")).toBe("page");
  expect(links[1].getAttribute("aria-current")).toBeNull();
  expect(links[1].getAttribute("href")).toBe("/guide/latiss");
});

test("says why when a read fails and the blocks are the last known", async () => {
  // Whatever failed, in the backend's words: not every failure is an
  // unreachable ConsDB.
  const error = "the guide could not be updated (KeyError)";
  mockApi({ blocks: { ...blocks, error } });
  renderGuide();
  const pill = await screen.findByText(/Showing last known blocks —/);
  expect(pill.getAttribute("title")).toBe(error);
  expect(pill.querySelector(".guide-pill-detail")!.textContent).toBe(error);
  expect(screen.queryByText(/blocks · updated/)).toBeNull();
});

test("says when ConsDB has not been read for a while, though nothing failed", async () => {
  // A backend that has gone quiet: no error, and no successful read for
  // more than five minutes. "updated <when the blocks last changed>" would
  // read the same as it does on a quiet afternoon.
  const checked = new Date(Date.now() - 6 * 60_000).toISOString();
  mockApi({ blocks: { ...blocks, checked_at: checked } });
  renderGuide();
  const pill = await screen.findByText(/ConsDB not read since/);
  expect(pill.textContent).toContain(checked.slice(0, 16).replace("T", " ") + " UTC");
  expect(screen.queryByText(/blocks · updated/)).toBeNull();
});

test("a guide read within the last few minutes, or not read yet, is not called behind", async () => {
  const recent = new Date(Date.now() - 4 * 60_000).toISOString();
  mockApi({ blocks: { ...blocks, checked_at: recent } });
  const first = renderGuide();
  expect(await screen.findByText(/2 blocks · updated 2025-04-13 03:00 UTC/)).toBeDefined();
  expect(screen.queryByText(/not read since/)).toBeNull();
  first.unmount();

  // From a cache, before the first read of this run has finished.
  mockApi({ blocks: { ...blocks, checked_at: null } });
  renderGuide();
  expect(await screen.findByText(/2 blocks · updated/)).toBeDefined();
  expect(screen.queryByText(/not read since/)).toBeNull();
});

test("shows the sweep progress while the backend is still loading", async () => {
  mockApi({ blocks: { ...blocks, blocks: [], loading: true, exposures: 1234 } });
  renderGuide();
  expect(await screen.findByText(/Sweeping ConsDB/)).toBeDefined();
  expect(screen.getByText(/1,234 exposures/)).toBeDefined();
  expect(screen.queryByText(/Sweep stalled/)).toBeNull();
});

test("shows an error that stops the first sweep, in place of the progress", async () => {
  // A wrong token or URL at start: the backend is still "loading", and its
  // error is the only sign that the count is not about to move.
  const error = "ConsDB HTTP 401: Unauthorized";
  mockApi({ blocks: { ...blocks, blocks: [], loading: true, exposures: 0, error } });
  renderGuide();
  const pill = await screen.findByText(/Sweep stalled at 0 exposures, retrying/);
  expect(pill.getAttribute("title")).toBe(error);
  expect(pill.querySelector(".guide-pill-detail")!.textContent).toBe(error);
  expect(screen.queryByText(/Sweeping ConsDB/)).toBeNull();
  expect(screen.queryByText(/showing last known blocks/)).toBeNull();
});

describe("how often the blocks are asked for", () => {
  // The backend's reply, counted. Fake timers from before the render, so
  // react-query's refetch timer is one of them.
  function countBlockFetches(reply: GuideBlocksOut) {
    mockApi({ blocks: reply });
    const inner = globalThis.fetch;
    const calls = { blocks: 0 };
    globalThis.fetch = ((url: string, ...rest: unknown[]) => {
      if (url.endsWith("/guide/lsstcam/blocks")) calls.blocks += 1;
      return (inner as (...args: unknown[]) => unknown)(url, ...rest);
    }) as unknown as typeof fetch;
    return calls;
  }
  const sweeping = { ...blocks, blocks: [], loading: true, exposures: 1234 };

  beforeEach(() => {
    vi.useFakeTimers();
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  test("every 5 s while the first sweep is filling in", async () => {
    const calls = countBlockFetches(sweeping);
    renderGuide();
    await act(() => vi.advanceTimersByTimeAsync(100));
    expect(screen.getByText(/Sweeping ConsDB/)).toBeDefined();
    expect(calls.blocks).toBe(1);
    await act(() => vi.advanceTimersByTimeAsync(5_000));
    expect(calls.blocks).toBe(2);
  });

  test("once a minute while an error has the sweep stopped", async () => {
    const calls = countBlockFetches({ ...sweeping, error: "ConsDB unreachable: timed out" });
    renderGuide();
    await act(() => vi.advanceTimersByTimeAsync(100));
    expect(screen.getByText(/Sweep stalled at 1,234 exposures/)).toBeDefined();
    expect(calls.blocks).toBe(1);
    await act(() => vi.advanceTimersByTimeAsync(55_000));
    expect(calls.blocks).toBe(1);
    await act(() => vi.advanceTimersByTimeAsync(5_000));
    expect(calls.blocks).toBe(2);
  });
});

test("explains when the guide is not configured", async () => {
  mockApi({ config: { ...config, enabled: false, instruments: [] } });
  renderGuide();
  expect(await screen.findByText(/not configured on this deployment \(no ConsDB endpoint\)/)).toBeDefined();
  expect(screen.queryByText(/switched off/)).toBeNull();
});

test("says the guide is switched off, and why, when a setting can't be used", async () => {
  // Configured, so not "not configured": someone asked for the guide here
  // and a setting stopped it. The page names the setting.
  const error = "invalid guide start day: '2025/04/01' is not a YYYY-MM-DD date";
  mockApi({ config: { ...config, enabled: false, instruments: [], error } });
  renderGuide();
  expect(await screen.findByText(/switched off on this deployment/)).toBeDefined();
  expect(screen.getByText(error).tagName).toBe("CODE");
  expect(screen.getByText(/once the setting is corrected/)).toBeDefined();
  expect(screen.queryByText(/not configured/)).toBeNull();
});

test("an unknown instrument in the URL is reported", async () => {
  mockApi();
  renderGuide("/guide/nope");
  expect(await screen.findByText(/No guide for instrument/)).toBeDefined();
});
