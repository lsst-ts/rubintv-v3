import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { Link, MemoryRouter, Route, Routes } from "react-router-dom";
import { createQueryClient } from "../lib/queryClient";
import { DISCONNECT_GRACE_MS, LiveProvider } from "../lib/LiveContext";
import {
  dropLiveSocket,
  liveSockets,
  loseLiveConnection,
  openLiveSockets,
  wholeMetadata,
} from "../test-setup";
import { setDensity } from "../lib/prefs";
import { CameraTable } from "./CameraTable";

// The camera table's toolbar and states, rendered on its own (no app shell):
// row density (set in the NavMenu), the column picker's views (remembered per
// browser), column toggles and sorting, the metadata loading note,
// the "since last image" clock, and the filtered-empty notice. Most table
// flows run through the full router in routes.test.

const TODAY = "2026-04-11";

function stub({
  calendar = [TODAY, "2026-04-10"],
  camera = {} as Record<string, unknown>,
  metadata = {
    "10": { Exposure: 30, Filter: "z_20" },
    "11": { Exposure: 15, Filter: "r_03", "Date begin": "2026-04-11T03:00:00" },
  } as Record<string, unknown>,
} = {}) {
  globalThis.fetch = ((input: RequestInfo | URL) => {
    const url = String(input);
    let body: unknown = {};
    if (/\/cameras\/auxtel\/calendar$/.test(url)) {
      body = { dates: calendar };
    } else if (/\/cameras\/auxtel$/.test(url)) {
      body = {
        name: "auxtel",
        title: "AuxTel",
        channels: [],
        metadata_columns: { Exposure: "Exposure time", Filter: "Filter" },
        ...camera,
      };
    } else if (/\/metadata\//.test(url)) {
      body = wholeMetadata(metadata);
    } else if (/\/dates\//.test(url)) {
      body = {
        per_day: {},
        metadata: {},
        channels: { c: [10, 11] },
        extensions: {},
        has_night_report: false,
      };
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
  }) as unknown as typeof fetch;
}

beforeEach(() => {
  localStorage.clear();
  stub();
});
afterEach(() => vi.restoreAllMocks());
// The virtualizer settles each scroll on a 150ms timer that outlives the
// table; let the last one fire before the environment (and its window) goes.
afterAll(() => new Promise((resolve) => setTimeout(resolve, 200)));

function renderTable(path = `/local/auxtel?date=${TODAY}`) {
  return render(
    <QueryClientProvider client={createQueryClient()}>
      <LiveProvider>
        <MemoryRouter initialEntries={[path]}>
          <Routes>
            <Route path="/:location/:camera" element={<CameraTable />} />
          </Routes>
        </MemoryRouter>
      </LiveProvider>
    </QueryClientProvider>,
  );
}

const table = () => document.querySelector<HTMLElement>(".data-table")!;
const seqOrder = () =>
  [...document.querySelectorAll("td.seq")].map((td) => td.textContent);

test("the table takes its row density from the menu's setting", async () => {
  localStorage.setItem("rubintv.density", "compact");
  renderTable();
  await screen.findByText("10");
  expect(table().className).toContain("dens-compact");

  // Picked in the NavMenu, elsewhere in the shell: the table restyles in place.
  act(() => setDensity("regular"));
  expect(table().className).toContain("dens-regular");
});

test("the column picker's Reorder view is remembered", async () => {
  const { unmount } = renderTable();
  await screen.findByText("10");
  fireEvent.click(screen.getByRole("button", { name: /Columns/ }));
  fireEvent.click(screen.getByRole("tab", { name: "Reorder" }));

  expect(screen.getByText("Drag to reorder the shown columns")).toBeDefined();
  // The catalogue's search belongs to the Select view only.
  expect(screen.queryByLabelText("Search columns")).toBeNull();
  expect(localStorage.getItem("rubintv.colsMode")).toBe("reorder");

  unmount();
  renderTable();
  await screen.findByText("10");
  fireEvent.click(screen.getByRole("button", { name: /Columns/ }));
  expect(
    screen.getByRole("tab", { name: "Reorder" }).getAttribute("aria-selected"),
  ).toBe("true");
  fireEvent.click(screen.getByRole("tab", { name: "Select" }));
  expect(screen.getByLabelText("Search columns")).toBeDefined();
});

test("the picker view still works where storage is blocked", async () => {
  vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
    throw new Error("blocked");
  });
  vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
    throw new Error("blocked");
  });
  renderTable();
  await screen.findByText("10");
  fireEvent.click(screen.getByRole("button", { name: /Columns/ }));
  fireEvent.click(screen.getByRole("tab", { name: "Reorder" }));
  expect(screen.getByText("Drag to reorder the shown columns")).toBeDefined();
});

test("unticking a column in the picker hides it from the table", async () => {
  renderTable();
  await screen.findByText("z_20");
  // Exposure and Filter are configured; "Date begin" is data-only (hidden).
  fireEvent.click(screen.getByRole("button", { name: /Columns 2\/3/ }));
  const item = screen.getByText("Filter", { selector: ".scrolling-title-text" })
    .closest("label")!;
  fireEvent.click(within(item).getByRole("checkbox"));

  await waitFor(() => expect(screen.queryByText("z_20")).toBeNull());
  expect(screen.getByRole("button", { name: /Columns 1\/3/ })).toBeDefined();
  expect(item.className).toContain("dim");
});

test("columns found only in the data follow the configured ones, by name", async () => {
  // Whatever case their names are in, so "Alpha" doesn't sort ahead of
  // "beta" only for its capital.
  stub({
    metadata: {
      "10": { Exposure: 30, zeta: 1, beta: 2 },
      "11": { Filter: "r_03", Alpha: 3 },
    },
  });
  renderTable();
  await screen.findByText("r_03");
  fireEvent.click(screen.getByRole("button", { name: /Columns 2\/5/ }));
  const offered = [...document.querySelectorAll(".scrolling-title-text")].map(
    (el) => el.textContent,
  );
  expect(offered.slice(-3)).toEqual(["Alpha", "beta", "zeta"]);
});

test("clicking a column label sorts by it, then reverses", async () => {
  renderTable();
  await screen.findByText("10");
  expect(seqOrder()).toEqual(["11", "10"]); // default: newest first

  const exposure = screen.getByRole("button", { name: /^Exposure/ });
  fireEvent.click(exposure); // descending: 30 (seq 10) first
  await waitFor(() => expect(seqOrder()).toEqual(["10", "11"]));
  fireEvent.click(exposure); // ascending
  await waitFor(() => expect(seqOrder()).toEqual(["11", "10"]));
});

test("another night starts from the default order, not the last night's sort", async () => {
  // A sort is for the night it was made on: the column it names may not
  // exist on the next, and a table opened on a new night reads newest first.
  render(
    <QueryClientProvider client={createQueryClient()}>
      <LiveProvider>
        <MemoryRouter initialEntries={[`/local/auxtel?date=${TODAY}`]}>
          <Link to="/local/auxtel?date=2026-04-10">the night before</Link>
          <Routes>
            <Route path="/:location/:camera" element={<CameraTable />} />
          </Routes>
        </MemoryRouter>
      </LiveProvider>
    </QueryClientProvider>,
  );
  await screen.findByText("10");
  fireEvent.click(screen.getByRole("button", { name: /^Exposure/ }));
  await waitFor(() => expect(seqOrder()).toEqual(["10", "11"]));

  fireEvent.click(screen.getByRole("link", { name: "the night before" }));
  await waitFor(() => expect(seqOrder()).toEqual(["11", "10"]));
});

test("the table says metadata is loading until it arrives", async () => {
  // The grid comes from the date payload and doesn't wait for the metadata.
  let land!: (response: unknown) => void;
  const fetchStub = globalThis.fetch;
  globalThis.fetch = ((input: RequestInfo | URL) =>
    /\/metadata\//.test(String(input))
      ? new Promise<unknown>((resolve) => (land = resolve))
      : fetchStub(input)) as typeof fetch;
  renderTable();
  await screen.findByText("10");
  expect(screen.getByText("loading metadata…").role).toBe("status");
  expect(
    screen.getByRole("button", { name: /Download metadata/ }),
  ).toHaveProperty("disabled", true);

  const body = wholeMetadata({ "10": { Exposure: 30 } });
  act(() => land({ ok: true, json: () => Promise.resolve(body) }));
  await screen.findByText("30");
  expect(screen.queryByText("loading metadata…")).toBeNull();
  expect(
    screen.getByRole("button", { name: /Download metadata/ }),
  ).toHaveProperty("disabled", false);
});

test("the table says so when its metadata can't be fetched", async () => {
  const fetchStub = globalThis.fetch;
  globalThis.fetch = ((input: RequestInfo | URL) =>
    /\/metadata\//.test(String(input))
      ? Promise.resolve({ ok: false, status: 503 })
      : fetchStub(input)) as typeof fetch;
  renderTable();
  // Still a table: the rows are there, only their metadata is missing. The
  // query retries once (after a second) before it reports the failure.
  await screen.findByText("10");
  const notice = await screen.findByText(
    "metadata unavailable",
    {},
    { timeout: 4000 },
  );
  expect(notice.role).toBe("status");
});

test("today's table shows the camera's time-since-last-image clock", async () => {
  stub({
    camera: { time_since_clock: { label: "Since last image" } },
  });
  renderTable();
  expect(await screen.findByText(/Since last image/)).toBeDefined();
});

test("a past night shows no time-since clock", async () => {
  stub({
    camera: { time_since_clock: { label: "Since last image" } },
  });
  renderTable("/local/auxtel?date=2026-04-10");
  await screen.findByText("10");
  expect(screen.queryByText(/Since last image/)).toBeNull();
});

test("the time-since clock counts from the last exposure that has a time", async () => {
  // Seq 11's image has landed and its metadata row hasn't (or has, without
  // a "Date begin" yet): the clock keeps counting from seq 10, not going
  // blank until the row arrives.
  for (const newest of [{}, { "11": { Exposure: 15, "Date begin": "" } }]) {
    stub({
      camera: { time_since_clock: { label: "Since last image" } },
      metadata: {
        "10": { Exposure: 30, "Date begin": "2026-04-11T02:59:00" },
        ...newest,
      },
    });
    const { unmount } = renderTable();
    await screen.findByText("11", { selector: "td.seq" });
    expect(await screen.findByText(/Since last image/)).toBeDefined();
    unmount();
  }
});

test("with no exposure's time known there is no time-since clock", async () => {
  stub({
    camera: { time_since_clock: { label: "Since last image" } },
    metadata: { "10": { Exposure: 30 }, "11": { Exposure: 15 } },
  });
  renderTable();
  await screen.findByText("30");
  expect(screen.getByText("UTC")).toBeDefined();
  expect(screen.queryByText(/Since last image/)).toBeNull();
});

test("filters that match nothing say so rather than showing no data", async () => {
  // Seeded from the URL: a Seq.No range with no rows in it.
  renderTable(`/local/auxtel?date=${TODAY}&seq_filter=gte50`);
  expect(
    await screen.findByText("No rows match the active filter."),
  ).toBeDefined();
});

test("a filter that leaves out the newest exposure marks no row as newest", async () => {
  const marked = () =>
    [...document.querySelectorAll("tr.newest td.seq")].map((td) => td.textContent);
  const { unmount } = renderTable();
  await screen.findByText("10", { selector: "td.seq" });
  expect(marked()).toEqual(["11"]);
  unmount();

  // Seq 11 is still the night's newest: 10 is only the newest on show.
  renderTable(`/local/auxtel?date=${TODAY}&seq_filter=lte10`);
  await screen.findByText("10", { selector: "td.seq" });
  expect(seqOrder()).toEqual(["10"]);
  expect(marked()).toEqual([]);
});

test("a locked column is shown ticked and can't be unticked", async () => {
  stub({ camera: { locked_columns: ["Filter"] } });
  renderTable();
  await screen.findByText("z_20");
  fireEvent.click(screen.getByRole("button", { name: /Columns/ }));
  const item = screen
    .getByText("Filter", { selector: ".scrolling-title-text" })
    .closest("label")!;
  expect(item.className).toContain("locked");
  expect(item.getAttribute("title")).toBe("Always shown when present");
  const box = within(item).getByRole("checkbox") as HTMLInputElement;
  expect(box.checked).toBe(true);
  expect(box.disabled).toBe(true);
});

test("the toolbar's jump buttons take the table to either end", async () => {
  renderTable();
  await screen.findByText("10");
  const top = screen.getByRole<HTMLButtonElement>("button", {
    name: "Jump to top",
  });
  const bottom = screen.getByRole<HTMLButtonElement>("button", {
    name: "Jump to bottom",
  });
  // jsdom has no layout: give the table room to scroll, and raise the scroll
  // events a browser would.
  const wrap = document.querySelector<HTMLElement>(".table-wrap")!;
  Object.defineProperty(wrap, "scrollHeight", { value: 4000 });
  Object.defineProperty(wrap, "clientHeight", { value: 600 });
  const scrolled = () =>
    act(() => {
      wrap.dispatchEvent(new Event("scroll"));
    });
  scrolled();
  expect([top.disabled, bottom.disabled]).toEqual([true, false]);

  fireEvent.click(bottom);
  expect(wrap.scrollTop).toBe(4000);
  scrolled();
  expect([top.disabled, bottom.disabled]).toEqual([false, true]);

  fireEvent.click(top);
  expect(wrap.scrollTop).toBe(0);
  scrolled();
  expect([top.disabled, bottom.disabled]).toEqual([true, false]);
});

test("with no table drawn, both jump buttons are off", async () => {
  renderTable(`/local/auxtel?date=${TODAY}&seq_filter=gte50`);
  await screen.findByText("No rows match the active filter.");
  for (const name of ["Jump to top", "Jump to bottom"]) {
    expect(
      screen.getByRole<HTMLButtonElement>("button", { name }).disabled,
    ).toBe(true);
  }
});

// A date picked from a calendar the page already has, with the server gone:
// neither its rows nor its metadata can be fetched (`fail` says how the
// requests end). Everything else the page asks for still answers, as it was
// loaded before.
function failDate(date: string, fail: () => Promise<unknown>) {
  const answers = globalThis.fetch;
  globalThis.fetch = ((input: RequestInfo | URL) =>
    String(input).includes(`/${date}`) ? fail() : answers(input)) as typeof fetch;
  return () => {
    globalThis.fetch = answers;
  };
}

test("a date that can't be fetched gives the server as the reason, not an empty night", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    const restore = failDate("2026-04-10", () => Promise.reject(new TypeError("Failed to fetch")));
    renderTable("/local/auxtel?date=2026-04-10");
    act(() => openLiveSockets());
    // With the tab's connection still up, all it knows is the request.
    const notice = await screen.findByRole("alert", {}, { timeout: 5000 });
    expect(notice.textContent).toBe(
      "Can't load 2026-04-10: the server didn't answer. Reload the page to try again.",
    );
    expect(screen.queryByText(/No data for/)).toBeNull();

    // The connection drops: the reason is the server, at once (the header
    // waits out a grace before saying so), and it will mend itself.
    act(() => dropLiveSocket());
    expect(screen.getByRole("alert").textContent).toBe(
      "Can't load 2026-04-10: the server is unreachable. It will load when the connection is back.",
    );

    // The server returns: the retry connects, and fetches the date again.
    restore();
    act(() => vi.advanceTimersByTime(500));
    act(() => liveSockets().at(-1)!.open());
    expect(await screen.findByText("10")).toBeDefined();
    expect(screen.queryByRole("alert")).toBeNull();
  } finally {
    vi.useRealTimers();
  }
});

test("a date the server answers with an error says which", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    failDate("2026-04-10", () => Promise.resolve({ ok: false, status: 502 }));
    renderTable("/local/auxtel?date=2026-04-10");
    act(() => openLiveSockets());
    const notice = await screen.findByRole("alert", {}, { timeout: 5000 });
    expect(notice.textContent).toBe(
      "Can't load 2026-04-10: the server answered with an error (HTTP 502). Reload the page to try again.",
    );
  } finally {
    vi.useRealTimers();
  }
});

test("leaving the table stops its requests still in flight, but not the metadata", async () => {
  // The camera, its calendar and the date's rows, none answered yet. The
  // metadata download is left to finish: the image page a user goes to
  // next reads the same document (see useMetadata).
  const asked = new Map<string, AbortSignal | null | undefined>();
  globalThis.fetch = ((input: RequestInfo | URL, init?: RequestInit) => {
    const what = String(input).match(/\/(calendar|dates|metadata)\b/)?.[1];
    asked.set(what ?? "camera", init?.signal);
    return new Promise(() => {});
  }) as unknown as typeof fetch;
  const { unmount } = renderTable();
  await waitFor(() =>
    expect([...asked.keys()].sort()).toEqual([
      "calendar",
      "camera",
      "dates",
      "metadata",
    ]),
  );
  const stopped = () =>
    Object.fromEntries(
      [...asked].map(([what, signal]) => [what, signal?.aborted ?? false]),
    );
  expect(stopped()).toEqual({
    calendar: false,
    camera: false,
    dates: false,
    metadata: false,
  });
  unmount();
  expect(stopped()).toEqual({
    calendar: true,
    camera: true,
    dates: true,
    metadata: false,
  });
});

// The camera's own page (no date in the URL) with its calendar request
// failing as `fail` says; everything else answers.
function failCalendar(fail: () => Promise<unknown>) {
  const answers = globalThis.fetch;
  globalThis.fetch = ((input: RequestInfo | URL) =>
    String(input).endsWith("/calendar") ? fail() : answers(input)) as typeof fetch;
  return () => {
    globalThis.fetch = answers;
  };
}

test("a calendar that can't be fetched says so, not that the camera has no data", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    const restore = failCalendar(() => Promise.resolve({ ok: false, status: 503 }));
    renderTable("/local/auxtel");
    act(() => openLiveSockets());
    const notice = await screen.findByRole("alert", {}, { timeout: 5000 });
    expect(notice.textContent).toBe(
      "Can't load this camera's dates: the server answered with an error (HTTP 503). Reload the page to try again.",
    );
    expect(screen.queryByText(/No dates with data/)).toBeNull();

    // With the connection down too, the reason is the server, and the
    // reconnect asks again.
    act(() => dropLiveSocket());
    expect(screen.getByRole("alert").textContent).toBe(
      "Can't load this camera's dates: the server is unreachable. It will load when the connection is back.",
    );
    restore();
    act(() => vi.advanceTimersByTime(500));
    act(() => liveSockets().at(-1)!.open());
    expect(await screen.findByText("10")).toBeDefined();
    expect(screen.queryByRole("alert")).toBeNull();
  } finally {
    vi.useRealTimers();
  }
});

test("a calendar that loads with no dates is still just a camera with no data", async () => {
  stub({ calendar: [] });
  renderTable("/local/auxtel");
  const notice = await screen.findByText("No dates with data for this camera yet.");
  expect(notice.getAttribute("role")).toBeNull();
});

test("a date that loads with no rows is still just empty", async () => {
  stub({ metadata: {} });
  const answers = globalThis.fetch;
  globalThis.fetch = ((input: RequestInfo | URL) =>
    String(input).includes("/dates/")
      ? Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ per_day: {}, metadata: {}, channels: {}, extensions: {} }),
        })
      : answers(input)) as typeof fetch;
  renderTable("/local/auxtel?date=2026-04-10");
  expect((await screen.findByText("No data for 2026-04-10.")).getAttribute("role")).toBeNull();
});

test("a disconnected tab is flagged by a warning triangle beside the clock", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  const mark = () => screen.queryByRole("img", { name: /^Disconnected/ });
  try {
    // In the shell the topbar carries the notice until the table scrolls it
    // away (the CSS shows the triangle only then), so it points back up.
    const shell = renderTable();
    act(() => openLiveSockets());
    await screen.findByText("10");
    expect(mark()).toBeNull();
    loseLiveConnection(DISCONNECT_GRACE_MS);
    expect(mark()!.getAttribute("title")).toMatch(/Scroll up to see the header/);
    expect(mark()!.className).toBe("conn-mark conn-mark--inline");
    // On the toolbar's line, just ahead of the UTC clock.
    expect(mark()!.parentElement!.className).toBe("cam-toolbar");
    expect(mark()!.nextElementSibling!.textContent).toMatch(/^UTC/);
    act(() => liveSockets().at(-1)!.open());
    expect(mark()).toBeNull();
    shell.unmount();

    // A headerless embed has no header to scroll up to.
    renderTable(`/local/auxtel?date=${TODAY}&headerless=true`);
    act(() => openLiveSockets());
    await screen.findByText("10");
    loseLiveConnection(DISCONNECT_GRACE_MS);
    expect(mark()!.getAttribute("title")).toMatch(/keeps trying to reconnect/);
  } finally {
    vi.useRealTimers();
  }
});
