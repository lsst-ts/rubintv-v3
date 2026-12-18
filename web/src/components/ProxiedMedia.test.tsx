import type { ReactNode } from "react";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import { createQueryClient } from "../lib/queryClient";
import { LiveProvider } from "../lib/LiveContext";
import { openLiveSockets, reconnectLive } from "../test-setup";
import { ProxiedImg, ProxiedVideo } from "./ProxiedMedia";

// What the component assigns to an element's `src`, which is how it has the
// browser ask for an image again. React sets the attribute, not the
// property, so this sees only the component's own requests.
function watchSrc(img: HTMLElement) {
  const assigned = vi.fn();
  Object.defineProperty(img, "src", { set: assigned, configurable: true });
  return assigned;
}

function renderImg(onError = vi.fn(), onLoad = vi.fn()) {
  render(<ProxiedImg src="/api/x.png" alt="frame" onError={onError} onLoad={onLoad} />);
  const img = screen.getByRole("img", { name: "frame" });
  return { img, asked: watchSrc(img), onError, onLoad };
}

test("an image whose load fails is asked for once more", () => {
  // The proxy cut the transfer short, so the <img> failed. The break is
  // usually over by now: the same URL is requested again, and the caller
  // hears nothing of the first failure.
  const { img, asked, onError, onLoad } = renderImg();
  fireEvent.error(img);
  expect(asked.mock.calls).toEqual([["/api/x.png"]]);
  expect(onError).not.toHaveBeenCalled();

  fireEvent.load(img);
  expect(onLoad).toHaveBeenCalledTimes(1);
  expect(onError).not.toHaveBeenCalled();
});

test("an image that fails again fails as a plain <img> would", () => {
  // e.g. a 404: one extra request, then the caller's onError (placeholders,
  // spinners), and no more requests however often it fails.
  const { img, asked, onError } = renderImg();
  fireEvent.error(img);
  fireEvent.error(img);
  expect(onError).toHaveBeenCalledTimes(1);
  fireEvent.error(img);
  expect(asked).toHaveBeenCalledTimes(1);
});

test("the next frame's image gets a retry of its own", () => {
  // The viewer keeps the one <img> and gives it the next frame's URL.
  const frame = (src: string) => <ProxiedImg src={src} alt="frame" />;
  const { rerender } = render(frame("/api/000250.png"));
  const img = screen.getByRole("img", { name: "frame" });
  const asked = watchSrc(img);
  fireEvent.error(img);

  rerender(frame("/api/000251.png"));
  fireEvent.error(img);
  expect(asked.mock.calls).toEqual([["/api/000250.png"], ["/api/000251.png"]]);
});

test("a caller's ref is handed the element, whichever kind of ref it is", () => {
  const byObject = { current: null as HTMLImageElement | null };
  const byFunction = vi.fn();
  render(
    <>
      <ProxiedImg src="/api/a.png" alt="a" ref={byObject} />
      <ProxiedImg src="/api/b.png" alt="b" ref={byFunction} />
    </>,
  );
  expect(byObject.current).toBe(screen.getByRole("img", { name: "a" }));
  expect(byFunction).toHaveBeenCalledWith(screen.getByRole("img", { name: "b" }));
});

test("a movie's failure reaches the caller", () => {
  const onError = vi.fn();
  const { container } = render(<ProxiedVideo src="/api/m.mp4" onError={onError} />);
  fireEvent.error(container.querySelector("video") as HTMLVideoElement);
  expect(onError).toHaveBeenCalledTimes(1);
});

describe("once the tab's connection is back", () => {
  beforeEach(() => vi.useFakeTimers({ shouldAdvanceTime: true }));
  afterEach(() => vi.useRealTimers());

  // The media inside the tab's live connection, already open.
  function renderLive(media: ReactNode) {
    const view = render(
      <QueryClientProvider client={createQueryClient()}>
        <LiveProvider>{media}</LiveProvider>
      </QueryClientProvider>,
    );
    act(() => openLiveSockets());
    return view;
  }

  test("an image that couldn't be fetched is asked for again", () => {
    const onError = vi.fn();
    renderLive(<ProxiedImg src="/api/x.png" alt="frame" onError={onError} />);
    const img = screen.getByRole("img", { name: "frame" });
    const asked = watchSrc(img);
    fireEvent.error(img);
    fireEvent.error(img);
    expect(onError).toHaveBeenCalledTimes(1);

    // Still down for this try: the caller hears so, and it's tried next time.
    reconnectLive();
    expect(asked).toHaveBeenCalledTimes(2);
    fireEvent.error(img);
    expect(onError).toHaveBeenCalledTimes(2);
    expect(asked).toHaveBeenCalledTimes(2);

    reconnectLive();
    expect(asked).toHaveBeenCalledTimes(3);
    fireEvent.load(img);

    // There now, so a later reconnect leaves it alone.
    reconnectLive();
    expect(asked).toHaveBeenCalledTimes(3);
  });

  test("an image that loaded is left alone", () => {
    renderLive(
      <>
        <ProxiedImg src="/api/fine.png" alt="fine" />
        <ProxiedImg src="/api/cached.png" alt="cached" />
      </>,
    );
    const fine = screen.getByRole("img", { name: "fine" });
    fireEvent.load(fine);
    // One the browser had whole before any load event was seen.
    const cached = screen.getByRole("img", { name: "cached" });
    Object.defineProperty(cached, "complete", { value: true });
    Object.defineProperty(cached, "naturalWidth", { value: 640 });
    const asked = [watchSrc(fine), watchSrc(cached)];
    reconnectLive();
    expect(asked[0]).not.toHaveBeenCalled();
    expect(asked[1]).not.toHaveBeenCalled();
  });

  test("an image still loading has its request started over", () => {
    // A connection that died without closing fails nothing: the request just
    // never ends. In jsdom no image ever finishes loading, which is that. A
    // lazy image that hasn't scrolled into view looks the same, and starting
    // its request over leaves the browser to decide again whether to load it.
    const onError = vi.fn();
    renderLive(<ProxiedImg src="/api/x.png" alt="frame" onError={onError} />);
    const img = screen.getByRole("img", { name: "frame" });
    const asked = watchSrc(img);
    reconnectLive();
    expect(asked.mock.calls).toEqual([["/api/x.png"]]);

    // Should the new request fail, it still gets the one retry.
    fireEvent.error(img);
    expect(asked).toHaveBeenCalledTimes(2);
    expect(onError).not.toHaveBeenCalled();
  });

  test("a movie that failed, or has hung, is loaded again; others are not", () => {
    const load = vi
      .spyOn(HTMLMediaElement.prototype, "load")
      .mockImplementation(() => {});
    try {
      const { container } = renderLive(
        <>
          <ProxiedVideo src="/api/fine.mp4" />
          <ProxiedVideo src="/api/m.mp4" />
          <ProxiedVideo src="/api/hung.mp4" />
        </>,
      );
      const [, failed, hung] = container.querySelectorAll("video");
      fireEvent.error(failed);
      // Loading, with nothing to show for it yet.
      Object.defineProperty(hung, "networkState", {
        value: HTMLMediaElement.NETWORK_LOADING,
        configurable: true,
      });

      reconnectLive();
      expect(load.mock.contexts).toEqual([failed, hung]);
      // Loaded again, the failed one has nothing left to retry.
      Object.defineProperty(hung, "networkState", { value: 0 });
      reconnectLive();
      expect(load).toHaveBeenCalledTimes(2);
    } finally {
      load.mockRestore();
    }
  });
});
