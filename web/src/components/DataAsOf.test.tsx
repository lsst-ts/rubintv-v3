import { act, render, screen } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { createQueryClient } from "../lib/queryClient";
import { DISCONNECT_GRACE_MS, LiveProvider } from "../lib/LiveContext";
import { RETURN_GRACE_MS, STALE_AFTER_MS } from "../lib/lastPoll";
import { liveSockets, loseLiveConnection, openLiveSockets } from "../test-setup";
import { DataAsOf } from "./DataAsOf";

// 2026-11-20T15:00:00Z, so a poll 2 s old was at 14:59:58.
const NOW = Date.UTC(2026, 10, 20, 15, 0, 0);

// What the status endpoint answers next: an age, null before the server's
// first cycle, or "down" for a request that fails.
let answer: number | null | "down";

beforeEach(() => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.setSystemTime(NOW);
  answer = 2;
  globalThis.fetch = (() =>
    answer === "down"
      ? Promise.reject(new Error("unreachable"))
      : Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ last_poll_age_seconds: answer }),
        })) as unknown as typeof fetch;
});
afterEach(() => {
  vi.useRealTimers();
  // Quietly: announcing it would count as the tab coming back into view.
  reportVisibility("visible");
});

function reportVisibility(state: "visible" | "hidden") {
  Object.defineProperty(document, "visibilityState", {
    value: state,
    configurable: true,
  });
}

// Put the tab out of view or back in it, as the browser does.
function setVisibility(state: "visible" | "hidden") {
  reportVisibility(state);
  document.dispatchEvent(new Event("visibilitychange", { bubbles: true }));
}

function renderLabel(location?: string) {
  const view = render(
    <QueryClientProvider client={createQueryClient()}>
      <LiveProvider>
        <DataAsOf location={location} />
      </LiveProvider>
    </QueryClientProvider>,
  );
  act(() => openLiveSockets());
  return view;
}

const advance = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));

test("says nothing while the server's last poll is recent", async () => {
  // A time shown all the while read as the page's refresh rate. It is only
  // worth the room once it has something to report.
  const { container } = renderLabel();
  await advance(6000);
  expect(container.textContent).toBe("");
});

test("on a location's page it is that location's last poll", async () => {
  // Each location is polled on its own: the summary's time is that of the
  // one furthest behind, which needn't be the one in view.
  globalThis.fetch = (() =>
    Promise.resolve({
      ok: true,
      json: () =>
        Promise.resolve({
          last_poll_age_seconds: 600,
          locations: [
            { location: "summit", last_poll_age_seconds: 2 },
            { location: "base", last_poll_age_seconds: 600 },
          ],
        }),
    })) as unknown as typeof fetch;
  const summit = renderLabel("summit");
  await advance(1000);
  expect(summit.container.textContent).toBe("");
  summit.unmount();

  // A second or so has passed on the test's clock by now.
  renderLabel("base");
  const label = await screen.findByText(/^as of 14:50:0\d UTC · 10 min ago$/);
  expect(label.className).toBe("data-as-of is-stale");
});

test("says nothing before the server's first poll", async () => {
  answer = null;
  const { container } = renderLabel();
  await advance(1000);
  expect(container.textContent).toBe("");
});

test("a poll that stops being reported ages on the tab's clock", async () => {
  // The server goes away: its last answer is kept, and nothing arrives to
  // say it is old. The label works that out itself.
  const { container } = renderLabel();
  await advance(100);
  answer = "down";
  await advance(STALE_AFTER_MS);
  const label = screen.getByText(/^as of 14:59:58 UTC · \d+ s ago$/);
  expect(label.className).toContain("is-stale");
  expect(label.getAttribute("title")).toMatch(/Nothing newer than 14:59:58 UTC/);

  // The server comes back and the label goes.
  answer = 2;
  await advance(10_000);
  expect(container.textContent).toBe("");
});

test("a disconnected tab keeps the last time it had, though the server polls on", async () => {
  const { container } = renderLabel();
  await advance(100);
  loseLiveConnection(DISCONNECT_GRACE_MS);
  await advance(STALE_AFTER_MS);
  // The status polls kept succeeding; the page's data is no newer for it.
  const label = screen.getByText(/^as of \d\d:\d\d:\d\d UTC · \d+ s ago$/);
  expect(label.className).toContain("is-stale");
  const frozen = label.textContent!.slice(0, 18);
  await advance(10_000);
  expect(screen.getByText(/^as of/).textContent).toContain(frozen);

  // Back in touch, it catches up.
  act(() => liveSockets().at(-1)!.onopen?.());
  await advance(5000);
  expect(container.textContent).toBe("");
});

// The two below move the page's "back in view" time, which outlives a test,
// so they come last. Each makes its own return, and so doesn't lean on the
// other's.

test("a tab back in view isn't called late for the time it was out of view", async () => {
  // Out of view, the tab stops asking for the status, so the time it holds
  // grows as old as its absence. That says nothing of the server.
  const { container } = renderLabel();
  await advance(100);
  act(() => setVisibility("hidden"));
  await advance(60_000);

  act(() => setVisibility("visible"));
  expect(container.textContent).toBe("");
  // It asked again at once, and the answer is recent.
  await advance(100);
  expect(container.textContent).toBe("");
  await advance(RETURN_GRACE_MS + 1000);
  expect(container.textContent).toBe("");
});

test("a tab back in view to a server that doesn't answer says so after a wait", async () => {
  const { container } = renderLabel();
  await advance(100);
  act(() => setVisibility("hidden"));
  await advance(60_000);
  answer = "down";

  act(() => setVisibility("visible"));
  await advance(1000);
  expect(container.textContent).toBe("");
  await advance(RETURN_GRACE_MS);
  expect(screen.getByText(/^as of 14:59:58 UTC · \d+ s ago$/).className).toContain(
    "is-stale",
  );
});
