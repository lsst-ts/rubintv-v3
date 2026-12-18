import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { createQueryClient } from "../lib/queryClient";
import { LiveProvider } from "../lib/LiveContext";
import { Status } from "../views/Status";
import { GuideHealth } from "./GuideHealth";
import type { GuideStatus } from "../lib/types";

// The guide's box on the Status page, against a stub of the three endpoints
// it uses. `posts` records what was posted.

const minutesAgo = (n: number) => new Date(Date.now() - n * 60_000).toISOString();

const lsstcam: GuideStatus = {
  instrument: "lsstcam",
  running: true,
  loading: false,
  checked_at: minutesAgo(1),
  updated_at: "2025-04-13T03:00:00Z",
  swept_at: "2025-04-12T18:00:00Z",
  blocks: 1234,
  exposures: 56789,
  error: null,
};

let posts: string[];

function mockApi(guide: GuideStatus[], isAdmin = false, rebuildOk = true) {
  posts = [];
  globalThis.fetch = ((url: string, init?: RequestInit) => {
    const path = url.replace(/^.*\/api/, "");
    if (init?.method === "POST") {
      posts.push(path);
      return Promise.resolve({
        ok: rebuildOk,
        status: rebuildOk ? 200 : 403,
        json: () => Promise.resolve({ ok: true, detail: "reading the guide from ConsDB again" }),
      });
    }
    const body =
      path === "/guide/status"
        ? guide
        : path === "/admin/status"
          ? { is_admin: isAdmin, redis_enabled: false }
          : { ready: true, cameras: [], s3_healthy: true, s3_last_cycle_seconds: 0 };
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(body) });
  }) as unknown as typeof fetch;
}

function renderBox() {
  return render(
    <QueryClientProvider client={createQueryClient()}>
      <MemoryRouter>
        <GuideHealth />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

test("shows nothing on a deployment without the guide", async () => {
  mockApi([]);
  const { container } = renderBox();
  await waitFor(() => expect(posts).toEqual([]));
  expect(container.textContent).toBe("");
});

test("a guide that is reading ConsDB each minute is current, with what it holds", async () => {
  mockApi([lsstcam, { ...lsstcam, instrument: "latiss", blocks: 7, exposures: 80 }]);
  renderBox();
  expect(await screen.findByText("LSSTCAM")).toBeDefined();
  expect(screen.getByText("LATISS")).toBeDefined();
  expect(screen.getAllByText("Current")).toHaveLength(2);
  expect(screen.getByText("1,234 blocks from 56,789 exposures")).toBeDefined();
  expect(screen.getAllByText("Older nights last read in full: 2025-04-12 18:00 UTC")).toHaveLength(2);
  expect(screen.getByRole("link", { name: "Observing guide" }).getAttribute("href")).toBe("/guide");
  expect(screen.queryByRole("alert")).toBeNull();
});

test.each([
  {
    state: "has not read ConsDB for some minutes",
    over: { checked_at: minutesAgo(6) },
    label: "Behind",
    alert: null,
  },
  {
    state: "failed its last read",
    over: { error: "ConsDB HTTP 503" },
    label: "Not updating",
    alert: "ConsDB HTTP 503",
  },
  {
    state: "is on its first read",
    over: { loading: true, checked_at: null, swept_at: null, blocks: 0 },
    label: "Reading ConsDB…",
    alert: null,
  },
  {
    state: "has no task running",
    over: { running: false },
    label: "Stopped",
    alert: "Its background task has ended, so nothing is updating it. Restart RubinTV.",
  },
])("says so when the guide $state", async ({ over, label, alert }) => {
  mockApi([{ ...lsstcam, ...over }]);
  renderBox();
  expect(await screen.findByText(label)).toBeDefined();
  expect(screen.queryByText("Current")).toBeNull();
  expect(screen.queryByRole("alert")?.textContent ?? null).toBe(alert);
});

test("a first read shows that nothing has been read yet", async () => {
  mockApi([{ ...lsstcam, loading: true, checked_at: null, swept_at: null }]);
  renderBox();
  expect(await screen.findByText("ConsDB last read: not yet")).toBeDefined();
  expect(screen.getByText("Older nights last read in full: not yet")).toBeDefined();
});

test("an admin can have the guide read from ConsDB again", async () => {
  mockApi([lsstcam], true);
  renderBox();
  fireEvent.click(await screen.findByRole("button", { name: "Read the guide from ConsDB again" }));
  expect(posts).toEqual([]); // a second click confirms
  fireEvent.click(screen.getByRole("button", { name: "Read again — confirm?" }));
  await waitFor(() => expect(posts).toEqual(["/guide/rebuild"]));
  expect((await screen.findByRole("status")).textContent).toBe("reading the guide from ConsDB again");
});

test("a rebuild that is refused says so", async () => {
  mockApi([lsstcam], true, false);
  renderBox();
  fireEvent.click(await screen.findByRole("button", { name: "Read the guide from ConsDB again" }));
  fireEvent.click(screen.getByRole("button", { name: "Read again — confirm?" }));
  expect((await screen.findByRole("alert")).textContent).toBe("Could not start the read.");
});

test("someone who is not an admin sees the state but no button", async () => {
  mockApi([lsstcam], false);
  renderBox();
  expect(await screen.findByText("Current")).toBeDefined();
  expect(screen.queryByRole("button")).toBeNull();
});

test("the Status page carries the box", async () => {
  mockApi([lsstcam]);
  render(
    <QueryClientProvider client={createQueryClient()}>
      <LiveProvider>
        <MemoryRouter>
          <Status />
        </MemoryRouter>
      </LiveProvider>
    </QueryClientProvider>,
  );
  expect(await screen.findByText("LSSTCAM")).toBeDefined();
  expect(screen.getByRole("heading", { name: "Observing guide" })).toBeDefined();
});
