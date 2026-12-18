import { act } from "@testing-library/react";
// @ts-expect-error - the app's program has no Node types, and wants none.
import { transferableAbortController } from "node:util";
import { vi } from "vitest";
import type { LiveMessage } from "./lib/liveQuery";

// Two places where Node's globals and jsdom's meet badly. Both are the test
// environment's doing, not the app's: a browser has one of each.
//
// Storage. Node 25 and later have a localStorage of their own, which is
// undefined unless Node is given a file to keep it in, and the environment
// leaves a global Node already has where it is. Every test that touched
// storage failed there. jsdom's are the ones a page gets.
const page = (globalThis as unknown as { jsdom: { window: Window } }).jsdom
  .window;
for (const name of ["localStorage", "sessionStorage"] as const) {
  Object.defineProperty(globalThis, name, {
    value: page[name],
    configurable: true,
    writable: true,
  });
}

// Abort signals. The environment puts jsdom's AbortController in place of
// Node's, but Request is Node's (jsdom has none), and from Node 24 it takes
// only Node's own signals: "Expected signal to be an instance of
// AbortSignal". The data router makes a Request with a signal for every
// navigation, so each one failed. Nothing here hands a signal to the DOM,
// only to fetch and to Request, so Node's pair goes back in.
const nodeAbort = transferableAbortController() as AbortController;
globalThis.AbortController =
  nodeAbort.constructor as typeof AbortController;
globalThis.AbortSignal = nodeAbort.signal.constructor as typeof AbortSignal;

// Vitest setup. Stub WebSocket so the per-tab socket LiveProvider opens
// doesn't try a real network connection in jsdom.
//
// By default the stub stays quiet — it never fires `onopen`, matching the
// prior behaviour every existing test was written against (a socket that
// constructs but never connects). Live-update tests opt in via
// openLiveSockets(), which flips the connection to open so the view's queued
// subscribe frames flush; the stub records those frames and can push a server
// frame back through `onmessage`.
//
// Like a browser's, a new socket is CONNECTING and takes nothing until it
// opens. The views subscribe as they mount, before that, so in a browser
// their subscriptions reach the server only through the replay the tab does
// on open. A stub that was open from the start took them directly, and that
// replay could be broken with every test still passing.
class StubWebSocket {
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSED = 3;
  // Every socket opened during a test, newest last. Cleared between tests.
  static instances: StubWebSocket[] = [];
  readyState = StubWebSocket.CONNECTING;
  onopen: (() => void) | null = null;
  onclose: (() => void) | null = null;
  onmessage: ((ev: { data: string }) => void) | null = null;
  // Frames the view sent us (subscribe/unsubscribe), for assertions.
  sent: unknown[] = [];
  // Set once the app closes this socket (e.g. a tab tearing down its
  // connection), so a test can tell a socket the app abandoned.
  closed = false;

  constructor(public url = "") {
    StubWebSocket.instances.push(this);
  }

  send(data: string) {
    // A browser throws here; the app is meant to check first.
    if (this.readyState !== StubWebSocket.OPEN) {
      throw new DOMException("the socket is not open", "InvalidStateError");
    }
    try {
      this.sent.push(JSON.parse(data));
    } catch {
      this.sent.push(data);
    }
  }
  close() {
    this.closed = true;
    this.readyState = StubWebSocket.CLOSED;
  }
  // The server's side of the connection: accepting it, and dropping it.
  open() {
    this.readyState = StubWebSocket.OPEN;
    this.onopen?.();
  }
  drop() {
    this.readyState = StubWebSocket.CLOSED;
    this.onclose?.();
  }
}

// Open every socket this test has constructed, firing `onopen` so the view's
// queued subscribe frames flush and the connection reports "open". Opt-in so
// the default (never-connects) behaviour the rest of the suite relies on is
// untouched. Call inside act()/waitFor since it triggers a state update.
export function openLiveSockets(): void {
  for (const sock of StubWebSocket.instances) sock.open();
}

// Deliver a server frame to every socket (tests run one tab, so this is the
// single live connection). Mirrors the wire format: a JSON-encoded frame
// passed to `onmessage`, exactly as the real socket receives it. The frame
// is typed from the server's own message model (generated from
// ws/protocol.py), so a test can't send a type or a field the server never
// does; fields may be left out, as the page counts on none but the type. A
// frame that is wrong on purpose goes through pushRawLiveFrame.
export function pushLiveMessage(frame: LiveMessage): void {
  const json = JSON.stringify(frame);
  for (const sock of StubWebSocket.instances) {
    sock.onmessage?.({ data: json });
  }
}

// Every socket this test has constructed, oldest first — a reconnect shows up
// as a new entry.
export function liveSockets(): readonly StubWebSocket[] {
  return StubWebSocket.instances;
}

// Drop the current connection from the server side, as a backend restart or
// network blip would: fire `onclose` on the newest socket (older ones are
// already dead). Call inside act().
export function dropLiveSocket(): void {
  StubWebSocket.instances.at(-1)?.drop();
}

// Drop the connection and leave it down for `ms`. Past the shell's grace
// (DISCONNECT_GRACE_MS) the tab then counts as disconnected. Needs fake
// timers; under { shouldAdvanceTime: true } a test's awaits still settle.
// Open the socket first (openLiveSockets), or a slow run reaches the grace
// on its own, before the test has seen the connected page.
export function loseLiveConnection(ms: number): void {
  act(() => dropLiveSocket());
  act(() => {
    vi.advanceTimersByTime(ms);
  });
}

// A whole reconnect: drop the connection, sit out the retry's first backoff
// so the tab opens a new socket, and let that one connect. Same needs as
// loseLiveConnection.
export function reconnectLive(): void {
  loseLiveConnection(1000);
  act(() => StubWebSocket.instances.at(-1)?.open());
}

// Deliver a raw text frame, unparsed — for frames that aren't JSON at all.
export function pushRawLiveFrame(data: string): void {
  for (const sock of StubWebSocket.instances) sock.onmessage?.({ data });
}

// Drop sockets from prior tests so each test sees only its own connection.
export function resetLiveSockets(): void {
  StubWebSocket.instances = [];
}

// Frames the app sent over its socket(s) this test (subscribe / unsubscribe),
// in order. Lets a test assert that a view actually subscribed to its topic —
// the thing the server keys streaming off, which a direct pushLiveMessage
// can't stand in for.
export function sentLiveFrames(): unknown[] {
  return StubWebSocket.instances.flatMap((s) => s.sent);
}

// @ts-expect-error - assigning a stub over the DOM global for tests.
globalThis.WebSocket = StubWebSocket;

// Each test gets a fresh socket registry so pushLiveMessage only reaches the
// connection opened by the current render.
beforeEach(resetLiveSockets);

// Each test is a fresh browser tab as far as the camera-tab preference goes:
// a tab settles its own choice in sessionStorage the first time a camera page
// reads it (lib/cameraTabPref), which would otherwise carry into every later
// test in the file.
beforeEach(() => sessionStorage.removeItem("rubintv.cameraTab"));

// jsdom implements neither ResizeObserver nor the canvas 2D context. The
// Cluster Status view's canvas uses both; stub them so the component mounts
// (the canvas drawing itself isn't asserted in tests — structure is).
class StubResizeObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}
globalThis.ResizeObserver =
  StubResizeObserver as unknown as typeof ResizeObserver;

// jsdom gives every element a zero-size layout (no rendering engine), so the
// row virtualizer in the camera table reads offsetHeight 0 for both its scroll
// viewport and its rows, and renders nothing. @tanstack/react-virtual sizes
// from offsetWidth/offsetHeight, so report a tall, fixed viewport for the
// scroll container and a stable per-row height; the virtualizer then
// materializes rows the tests assert on. (In a browser these come from layout.)
const VIEWPORT_H = 2000;
const ROW_H = 36;
Object.defineProperty(HTMLElement.prototype, "offsetHeight", {
  configurable: true,
  get(this: HTMLElement) {
    if (this.classList?.contains("table-wrap")) return VIEWPORT_H;
    if (this.tagName === "TR") return ROW_H;
    return 0;
  },
});
Object.defineProperty(HTMLElement.prototype, "offsetWidth", {
  configurable: true,
  get() {
    return 0;
  },
});

if (!HTMLCanvasElement.prototype.getContext) {
  // Minimal stub: the canvas view bails out when getContext returns null.
  HTMLCanvasElement.prototype.getContext = (() =>
    null) as typeof HTMLCanvasElement.prototype.getContext;
}

// jsdom has no matchMedia; the theme toggle queries prefers-color-scheme and
// the brand intro prefers-reduced-motion. Stub it as "light, reduced motion"
// with no-op listeners: reduced motion so the Home logo renders finished
// rather than running its animation clock under every test that mounts it.
if (typeof window.matchMedia !== "function") {
  window.matchMedia = ((query: string) => ({
    matches: query.includes("prefers-reduced-motion"),
    media: query,
    onchange: null,
    addEventListener() {},
    removeEventListener() {},
    addListener() {},
    removeListener() {},
    dispatchEvent() {
      return false;
    },
  })) as typeof window.matchMedia;
}

/** What `/metadata/{date}/changes` answers a page that holds no version: the
 *  whole document. For the tests' fetch stubs. */
export function wholeMetadata(rows: Record<string, unknown>, etag = '"v1"') {
  return { etag, since: null, rows, removed: [] };
}
