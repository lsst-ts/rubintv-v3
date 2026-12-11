import {
  useEffect,
  useEffectEvent,
  useRef,
  type ComponentProps,
  type Ref,
  type SyntheticEvent,
} from "react";
import { useReconnects } from "../lib/LiveContext";

// <img>/<video> for media served through the S3 proxy, which ask again for
// one that didn't arrive. The proxy declares each object's length and cuts
// the connection if it can't send all of it, so a download that stops short
// is a failed one: the browser shows none of it and doesn't cache it. That
// leaves nothing to tell apart or piece together here; a failed load is
// tried again, once at the time and once more whenever the tab's connection
// to the server comes back.

// An <img> that asks once more for an image whose load fails, since a break
// in the transfer is usually over by then. Only when that fails too does the
// caller's onError run, so placeholders and spinners behave as they do for a
// plain <img>, one request later.
//
// An image that isn't on screen is asked for again when the tab's connection
// to the server comes back: the outage that cost it is over, and nothing
// else would ask for the same URL a second time. That goes for one that
// failed, and for one still loading, which over a connection that died
// without closing would hang for minutes more.
export function ProxiedImg({
  src,
  onError,
  onLoad,
  ref,
  ...rest
}: ComponentProps<"img"> & { src: string }) {
  const reconnects = useReconnects();
  const seenReconnects = useRef(reconnects);
  const el = useRef<HTMLImageElement | null>(null);
  const setEl = (node: HTMLImageElement | null) => {
    el.current = node;
    return passRef(ref, node);
  };
  // The src that loaded, and the src whose failed load has had its retry.
  const loaded = useRef<string | null>(null);
  const retried = useRef<string | null>(null);

  const handleError = (e: SyntheticEvent<HTMLImageElement>) => {
    if (retried.current !== src) {
      retried.current = src;
      // Setting the same address again starts the request over.
      e.currentTarget.src = src;
      return;
    }
    onError?.(e);
  };

  const handleLoad = (e: SyntheticEvent<HTMLImageElement>) => {
    loaded.current = src;
    onLoad?.(e);
  };

  // The connection is back: have another go at an image that isn't there.
  // One still loading, or a lazy one that hasn't begun, has its request
  // started over, which leaves a lazy one waiting to scroll into view.
  // An effect event, so that only a reconnect starts it: a new src starts
  // over by itself.
  const askAgain = useEffectEvent(() => {
    const img = el.current;
    if (!img) return;
    if (loaded.current === src || (img.complete && img.naturalWidth > 0)) return;
    img.src = src;
  });
  useEffect(() => {
    if (seenReconnects.current === reconnects) return;
    seenReconnects.current = reconnects;
    askAgain();
  }, [reconnects]);

  return (
    <img {...rest} ref={setEl} src={src} onLoad={handleLoad} onError={handleError} />
  );
}

// Hand an element to a ref the caller passed, whichever kind it is.
function passRef<T>(ref: Ref<T> | undefined, node: T | null) {
  if (typeof ref === "function") return ref(node);
  if (ref) ref.current = node;
}

// A <video> that is loaded again when the tab's connection comes back, if
// it failed, or has nothing to show yet for a load still under way. The
// browser makes its own attempts at a movie whose transfer breaks (Chrome
// for about half a minute) before it reports an error; the frames it did
// play stay on screen.
export function ProxiedVideo({
  src,
  onError,
  ref,
  ...rest
}: ComponentProps<"video"> & { src: string }) {
  const reconnects = useReconnects();
  const seenReconnects = useRef(reconnects);
  const el = useRef<HTMLVideoElement | null>(null);
  const setEl = (node: HTMLVideoElement | null) => {
    el.current = node;
    return passRef(ref, node);
  };
  // The src whose load failed, to try on a reconnect.
  const failed = useRef<string | null>(null);
  // An effect event, so that only a reconnect starts it: a new src loads
  // by itself.
  const loadAgain = useEffectEvent(() => {
    const video = el.current;
    if (!video) return;
    const stuck =
      video.readyState === HTMLMediaElement.HAVE_NOTHING &&
      video.networkState === HTMLMediaElement.NETWORK_LOADING;
    if (failed.current !== src && !stuck) return;
    failed.current = null;
    video.load();
  });
  useEffect(() => {
    if (seenReconnects.current === reconnects) return;
    seenReconnects.current = reconnects;
    loadAgain();
  }, [reconnects]);
  const handleError = (e: SyntheticEvent<HTMLVideoElement>) => {
    failed.current = src;
    onError?.(e);
  };
  return <video {...rest} ref={setEl} src={src} onError={handleError} />;
}
