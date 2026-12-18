import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { BASE } from "../lib/basePath";
import { createQueryClient } from "../lib/queryClient";
import { queryKeys } from "../lib/liveQuery";
import { LiveProvider } from "../lib/LiveContext";
import { NightReport } from "./NightReport";

// The Nightly Summary's text tabs (paragraph, key/value and link sections),
// switching tabs, and keeping the chosen tab across a live refresh, and a
// live refresh reloading the plots that were redrawn. Plot groups and the
// enlarge dialog are in routes.test.

const REPORT = {
  date: "2026-04-10",
  exists: true,
  text: [
    { type: "multiline", title: "Night log", content: "Dome opened 23:10\nClouds 02:00" },
    {
      type: "links",
      title: "Links",
      content: [
        { text: "Logbook", url: "https://example.org/log" },
        { text: "Local page", url: "/rubintv/summit" },
        { text: "Sneaky", url: "javascript:alert(1)" },
        { text: "Capitals", url: "JavaScript:alert(1)" },
        { text: "Padded", url: "  javascript:alert(1)" },
        { text: "Data", url: "data:text/html,<script>alert(1)</script>" },
        { text: "Vbscript", url: "vbscript:msgbox(1)" },
        { text: "Elsewhere", url: "//elsewhere.example/x" },
        { text: "Bare", url: "elsewhere.example/x" },
        { text: "Backslash", url: "/\\elsewhere.example/x" },
        { text: "Tabbed", url: "/\t/elsewhere.example/x" },
        { text: "Broken", url: "/\\not a host/x" },
      ],
    },
    { type: "keyvalues", title: "Night log", content: { seeing: "0.7" } },
  ],
  plots: [{ key: "k1", group: "Seeing", filename: "fwhm.png", version: "a1" }],
};

// The camera's nights, newest first, and the nights whose report was asked
// for.
let nights = ["2026-04-10", "2026-04-09"];
let asked: string[] = [];
function stub() {
  nights = ["2026-04-10", "2026-04-09"];
  asked = [];
  globalThis.fetch = ((input: RequestInfo | URL) => {
    const url = String(input);
    let body: unknown = {};
    const report = /\/nightly-summary\/([0-9-]+)$/.exec(url);
    if (report) {
      asked.push(report[1]);
      body = REPORT;
    } else if (/\/calendar$/.test(url)) {
      body = { dates: nights };
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
  }) as unknown as typeof fetch;
}

function renderReport(
  qc = createQueryClient(),
  path = "/local/auxtel/nightly-summary?date=2026-04-10",
) {
  render(
    <QueryClientProvider client={qc}>
      <LiveProvider>
        <MemoryRouter initialEntries={[path]}>
          <Routes>
            <Route path="/:location/:camera/nightly-summary" element={<NightReport />} />
          </Routes>
        </MemoryRouter>
      </LiveProvider>
    </QueryClientProvider>,
  );
  return qc;
}

const tabs = () => screen.getAllByRole("tab").map((t) => t.textContent);
const panel = () => screen.getByRole("tabpanel");

beforeEach(stub);

test("each section gets a tab labelled with its kind; plots show their count", async () => {
  renderReport();
  await screen.findByRole("tab", { name: /Links/ });
  // Two sections share a title: both get tabs.
  expect(tabs()).toEqual(["Night logtext", "Linkslinks", "Night logkey/val", "Seeing1"]);
});

test("a paragraph section keeps its line breaks", async () => {
  renderReport();
  await screen.findByRole("tab", { name: /Links/ });
  expect(within(panel()).getByText("MULTILINE")).toBeDefined();
  expect(panel().querySelector("pre")?.textContent).toBe(
    "Dome opened 23:10\nClouds 02:00",
  );
});

test("links open in a new tab, and a script URL is rendered inert", async () => {
  renderReport();
  fireEvent.click(await screen.findByRole("tab", { name: /Links/ }));
  expect(within(panel()).getByText("LINKS")).toBeDefined();
  const link = (text: string) =>
    within(panel()).getByText(text).closest("a") as HTMLAnchorElement;

  expect(link("Logbook").getAttribute("href")).toBe("https://example.org/log");
  expect(link("Logbook").getAttribute("target")).toBe("_blank");
  expect(link("Local page").getAttribute("href")).toBe("/rubintv/summit");
  // Operator-authored text: a javascript: URL must not become a live href.
  // What passes is http(s) and paths on this site, so the other ways of
  // running script, and a link that only looks local, are turned away with
  // it without having to be named. A browser reads "/\host" and "/<TAB>/host"
  // as "//host", another site, so those only look local too.
  for (const text of [
    "Sneaky",
    "Capitals",
    "Padded",
    "Data",
    "Vbscript",
    "Elsewhere",
    "Bare",
    "Backslash",
    "Tabbed",
    "Broken",
  ]) {
    expect(link(text).hasAttribute("href"), text).toBe(false);
    expect(link(text).getAttribute("aria-disabled"), text).toBe("true");
  }
});

test("switching tabs shows that section; a live refresh keeps the choice", async () => {
  const qc = renderReport();
  const kv = (await screen.findAllByRole("tab", { name: /Night log/ }))[1];
  fireEvent.click(kv);
  expect(kv.getAttribute("aria-selected")).toBe("true");
  expect(within(panel()).getByText("KEY / VALUE")).toBeDefined();
  expect(within(panel()).getByText("0.7")).toBeDefined();

  // A refreshed report that still has the section keeps it selected...
  const key = queryKeys.nightReport("local", "auxtel", "2026-04-10");
  act(() => {
    qc.setQueryData(key, {
      ...REPORT,
      text: [...REPORT.text, { type: "multiline", title: "Late", content: "x" }],
    });
  });
  await screen.findByRole("tab", { name: /Late/ });
  expect(within(panel()).getByText("0.7")).toBeDefined();

  // ...and one without it falls back to the first tab.
  act(() => {
    qc.setQueryData(key, { ...REPORT, text: REPORT.text.slice(0, 1) });
  });
  await waitFor(() => expect(tabs()).toEqual(["Night logtext", "Seeing1"]));
  expect(within(panel()).getByText("MULTILINE")).toBeDefined();
});

test("a live refresh reloads a redrawn plot and leaves the others alone", async () => {
  // The producer redraws tonight's plots under the same keys, and the browser
  // keeps a plot's URL for an hour: only the version in the URL tells it one
  // has changed.
  const plots = [
    { key: "k1", group: "Seeing", filename: "fwhm.png", version: "a1" },
    { key: "k2", group: "Seeing", filename: "dimm.png", version: "b1" },
    { key: "k3", group: "Seeing", filename: "old.png", version: null },
  ];
  const key = queryKeys.nightReport("local", "auxtel", "2026-04-10");
  const qc = renderReport();
  fireEvent.click(await screen.findByRole("tab", { name: /Seeing/ }));
  act(() => {
    qc.setQueryData(key, { ...REPORT, plots });
  });
  const img = (name: string) => screen.getByAltText(name) as HTMLImageElement;
  const base = `${BASE}/api/locations/local/cameras/auxtel/nightly-summary/2026-04-10/plot/Seeing`;
  await waitFor(() => expect(img("dimm.png")).toBeDefined());
  expect(img("fwhm.png").getAttribute("src")).toBe(`${base}/fwhm.png?v=a1`);
  expect(img("dimm.png").getAttribute("src")).toBe(`${base}/dimm.png?v=b1`);
  // A plot no listing has given a version yet keeps its bare URL.
  expect(img("old.png").getAttribute("src")).toBe(`${base}/old.png`);

  const before = { fwhm: img("fwhm.png"), dimm: img("dimm.png") };
  act(() => {
    qc.setQueryData(key, {
      ...REPORT,
      plots: [{ ...plots[0], version: "a2" }, plots[1], plots[2]],
    });
  });
  await waitFor(() =>
    expect(img("fwhm.png").getAttribute("src")).toBe(`${base}/fwhm.png?v=a2`),
  );
  // The same element with a new src: what was drawn stays until the new
  // copy arrives.
  expect(img("fwhm.png")).toBe(before.fwhm);
  expect(img("dimm.png")).toBe(before.dimm);
  expect(img("dimm.png").getAttribute("src")).toBe(`${base}/dimm.png?v=b1`);
});

test("a report that disappears on refresh says there's none", async () => {
  const qc = renderReport();
  await screen.findByRole("tab", { name: /Links/ });
  act(() => {
    qc.setQueryData(queryKeys.nightReport("local", "auxtel", "2026-04-10"), {
      date: "2026-04-10",
      exists: false,
      text: [],
      plots: [],
    });
  });
  expect(await screen.findByText("No summary for this date.")).toBeDefined();
});

test("a URL that names no night opens the newest night's summary", async () => {
  // What an old /night_report bookmark meant, and where it now lands.
  renderReport(undefined, "/local/auxtel/nightly-summary");
  // Not "No summary" while it finds out which night is the newest.
  expect(screen.getByText("Loading…")).toBeDefined();
  await screen.findByRole("tab", { name: /Links/ });
  expect(asked).toEqual(["2026-04-10"]);
  expect(screen.getByText("2026-04-10")).toBeDefined();
});

test("a URL that names a night is not asked which is the newest", async () => {
  renderReport(undefined, "/local/auxtel/nightly-summary?date=2026-04-09");
  await screen.findByRole("tab", { name: /Links/ });
  expect(asked).toEqual(["2026-04-09"]);
});

test("with no night named and no nights at all there is no summary", async () => {
  nights = [];
  renderReport(undefined, "/local/auxtel/nightly-summary");
  expect(await screen.findByText("No summary for this date.")).toBeDefined();
  expect(asked).toEqual([]);
});

// Night-report objects are indexed, but none of them yields a section: the
// text object couldn't be read and no plots are up yet.
test("a report none of whose sections could be read says so", async () => {
  globalThis.fetch = (() =>
    Promise.resolve({
      ok: true,
      json: () =>
        Promise.resolve({ date: "2026-04-10", exists: true, text: [], plots: [] }),
    })) as unknown as typeof fetch;
  renderReport();
  expect(
    await screen.findByText(/none of its sections could be read/),
  ).toBeDefined();
  expect(screen.queryByRole("tab")).toBeNull();
});
