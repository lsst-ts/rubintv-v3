import {
  Fragment,
  useEffect,
  useEffectEvent,
  useMemo,
  useRef,
  useState,
} from "react";
import { useQuery } from "@tanstack/react-query";
import { Link, useNavigate, useParams, useSearchParams } from "react-router-dom";
import { api } from "../lib/api";
import { debugLog } from "../lib/debug";
import { keepHeaderless } from "../lib/links";
import { useLiveDay } from "../lib/liveDay";
import { queryKeys } from "../lib/liveQuery";
import { STALE, staleTimeForDate } from "../lib/queryClient";
import { useLiveTopic, useReconnects } from "../lib/LiveContext";
import { useMetadata } from "../lib/useMetadata";
import { usePageTitle } from "../lib/usePageTitle";
import { cellFlagClass, formatCell } from "../lib/metaCells";
import { usePersistentToggle } from "../lib/usePersistentToggle";
import {
  ariaKeys,
  dialogOpen,
  keyHint,
  pageKeysPaused,
  pressed,
} from "../lib/shortcuts";
import {
  ViewerIcon,
  JumpToCurrentIcon,
  ArrowLeftIcon,
  ArrowRightIcon,
  ChevronDownIcon,
} from "../components/Icons";
import { LiveBadge, useLiveWord } from "../components/LiveBadge";
import { PerDayChannel } from "./PerDayChannel";
import { ProxiedImg, ProxiedVideo } from "../components/ProxiedMedia";

// How long a live view waits for one frame to load off screen before it
// gives that load up and starts again on the newest frame. Long enough that
// only a stuck request reaches it: a frame of a few megabytes arrives well
// inside it on any link a live view is usable over, and a load that is
// merely slow is better left to finish than started over.
export const LIVE_LOAD_LIMIT_MS = 60_000;

// How long a live view may be behind the newest frame before it says so.
export const LIVE_LAG_CUE_MS = 3_000;

// The single-channel route. A per-day channel (one artifact per night, e.g.
// Tonight's Movie) has no seqs to step through or exposure metadata to show,
// so it gets its own night-by-night viewer; every other channel gets the
// seq viewer below. Which one depends on the camera config, so nothing renders
// until that resolves (it's normally already cached by the shell).
export function Channel({ live = false }: { live?: boolean }) {
  const { location = "", camera = "", channel = "" } = useParams();
  const { data: cameraInfo, isPending } = useQuery({
    queryKey: queryKeys.camera(location, camera),
    queryFn: () => api.camera(location, camera),
    staleTime: STALE.config,
  });
  if (isPending) return null;
  const perDay = cameraInfo?.channels?.find((c) => c.name === channel)?.per_day;
  return perDay ? <PerDayChannel live={live} /> : <SeqChannel live={live} />;
}

// Single-channel image/video view with prev/next seq navigation and a
// metadata sidebar. Subscribes to the camera topic for live updates.
//
// Two modes:
//   * Fixed (default route, ?seq=&date=): shows exactly that exposure.
//   * Live ("/current" route): follows the latest exposure. The date resolves
//     to the newest calendar date (or, until this channel has a frame on it,
//     to the channel's own latest date) and the seq to the highest in that
//     date's payload, so a channelData live message — which invalidates the
//     payload — advances the image in place without touching the (stable)
//     URL. Any prev/next/table navigation links to a concrete ?seq=&date= URL,
//     dropping out of live mode.
function SeqChannel({ live }: { live: boolean }) {
  const { location = "", camera = "", channel = "" } = useParams();
  const [params] = useSearchParams();

  // Metadata sidebar collapse, remembered globally across channels/sessions.
  const [metaCollapsed, setMetaCollapsed] = usePersistentToggle(
    "rubintv.channel.metaCollapsed",
    false,
  );

  const { data: cameraInfo } = useQuery({
    queryKey: queryKeys.camera(location, camera),
    queryFn: () => api.camera(location, camera),
    staleTime: STALE.config,
  });

  // In live mode the date isn't in the URL — resolve it from the calendar.
  // The fixed route always carries an explicit date.
  const { data: calendar } = useQuery({
    queryKey: queryKeys.calendar(location, camera),
    queryFn: () => api.calendar(location, camera),
    staleTime: STALE.calendar,
    enabled: live,
  });
  // The camera's newest date is new from its first object of any kind:
  // another channel's frame, or the day's metadata alone. This channel may
  // have nothing on it for hours yet, so a live view stays on the channel's
  // own latest date (calendar.channel_latest) until the newest has a frame
  // of its own, rather than go blank at the start of each observing day.
  //
  // What says that frame has landed is the newest date's payload. The server
  // sends channelData for every new frame, which refetches the payload this
  // view holds; the calendar is not refetched for a frame on a date it
  // already lists, so its channel_latest alone would never move the view on.
  const newestDate = live ? (calendar?.dates[0] ?? "") : "";
  const { data: newestPayload } = useQuery({
    queryKey: queryKeys.datePayload(location, camera, newestDate),
    queryFn: () => api.datePayload(location, camera, newestDate),
    enabled: newestDate !== "",
    staleTime: newestDate ? staleTimeForDate(new Date(newestDate)) : 0,
  });
  const onNewestDate = (newestPayload?.channels[channel] ?? []).some(
    (n) => typeof n === "number",
  );
  const lastDate = calendar?.channel_latest?.[channel];
  const liveDate = onNewestDate || !lastDate ? newestDate : lastDate;
  const date = live ? liveDate : (params.get("date") ?? "");

  // Live updates for this camera: new frames, and new seqs' metadata rows.
  useLiveTopic({ topic: "camera", location, camera });

  const { data: payload } = useQuery({
    queryKey: queryKeys.datePayload(location, camera, date),
    queryFn: () => api.datePayload(location, camera, date),
    enabled: date !== "",
    staleTime: date ? staleTimeForDate(new Date(date)) : 0,
  });

  // Metadata for the sidebar, loaded exactly as the table does; see
  // useMetadata.
  const { metadata } = useMetadata(location, camera, date);

  const seqs = useMemo(() => {
    const present = (payload?.channels[channel] ?? []).filter(
      (n): n is number => typeof n === "number",
    );
    return present.sort((a, b) => a - b);
  }, [payload, channel]);

  // The newest exposure available. Live mode follows it; fixed mode pins the
  // URL's seq. seqs is ascending, so the last element is the newest.
  // A fixed link with a date but no seq (how the channel grid links a card
  // whose channel has no frame on the newest day — straight to its last known
  // plot) resolves to that date's newest seq, same as live mode would.
  const newestSeq = seqs.length > 0 ? seqs[seqs.length - 1] : 0;
  const targetSeq = live
    ? newestSeq
    : params.has("seq")
      ? Number(params.get("seq"))
      : newestSeq;

  const ext = payload?.extensions[channel];
  const fileExtFor = (s: number) =>
    ext?.exceptions?.[String(s)] ?? ext?.default ?? "png";
  const mediaFor = (s: number) =>
    api.mediaUrl(
      location,
      camera,
      channel,
      date,
      String(s).padStart(6, "0"),
      `image.${fileExtFor(s)}`,
    );

  const isVideoFor = (s: number) =>
    ["mp4", "webm", "mov"].includes(fileExtFor(s));

  // In live mode the payload can advance to a new seq before its image has
  // finished downloading and painting. If we showed the new seq immediately,
  // the visible image would still be the old one while the seq label and
  // prev/next links already pointed at the new exposure — so the back arrow
  // would look like it links to the image on screen.
  //
  // The latch: render the *loaded* seq (image + label + links always in lock
  // step), and promote to a newer target only after decoding its bitmap with
  // img.decode(), which resolves when the frame is ready to paint without
  // flicker. onLoad alone isn't enough — it can fire a paint before the swap,
  // and preloaded images fire it near-instantly. Videos have no decode step,
  // so they promote as soon as the target changes.
  //
  // The latch belongs to one spell of following one channel on one date. A
  // day_obs rollover, a channel switch, or a step back and a later Jump to
  // current starts with none, rather than hold the earlier spell's seq
  // against the new one's frames (a 404 frame and lost prev/next on a new
  // date, an old frame under LIVE after a jump).
  const latchKey = [location, camera, channel, date, live].join("|");
  const [latch, setLatch] = useState<{ key: string; seq: number } | null>(
    null,
  );
  const loadedSeq = latch?.key === latchKey ? latch.seq : null;

  // The one frame being loaded to take the latched one's place. One at a
  // time, and left to finish when a newer seq lands meanwhile: it is shown
  // though no longer the newest, and the newest by then is loaded next. Were
  // each new seq to restart the load, a link on which frames land faster than
  // they load would never show another, and loading them side by side would
  // split that link between them.
  const loading = useRef<{
    key: string;
    seq: number;
    reconnects: number;
    abandon: () => void;
  } | null>(null);
  const reconnects = useReconnects();
  // How many loads have run out of time; a change starts the next.
  const [overdue, setOverdue] = useState(0);
  // The seq being loaded, for the page to name (see `lagging`).
  const [loadingSeq, setLoadingSeq] = useState<number | null>(null);

  useEffect(() => {
    // A load is given up only when it has nothing left to show (its spell is
    // over, or its seq is gone from the night), or when it looks stuck, with
    // every later frame held behind it: the tab's connection has come back
    // since it began (over one that died without closing it would hang for
    // minutes), or it has taken LIVE_LOAD_LIMIT_MS (see the timer below).
    const under = loading.current;
    if (
      under &&
      (under.key !== latchKey ||
        under.seq > targetSeq ||
        under.reconnects !== reconnects)
    ) {
      under.abandon();
    }
    // Nor is an earlier spell's latch kept for a later spell of the same
    // channel and date to pick up.
    if (latch && latch.key !== latchKey) setLatch(null);
    if (!live || targetSeq === 0) return;
    if (loadedSeq === targetSeq) return;
    if (loadedSeq === null || isVideoFor(targetSeq)) {
      // Nothing on screen to hold in the meantime, or nothing to decode.
      loading.current?.abandon();
      setLatch({ key: latchKey, seq: targetSeq });
      return;
    }
    if (loading.current) return;
    const img = new Image();
    const mine = {
      key: latchKey,
      seq: targetSeq,
      reconnects,
      abandon: () => {
        loading.current = null;
        setLoadingSeq(null);
        clearTimeout(limit);
        img.onload = img.onerror = null;
        // Stops the download too.
        img.src = "";
      },
    };
    const promote = () => {
      if (loading.current !== mine) return;
      loading.current = null;
      setLoadingSeq(null);
      clearTimeout(limit);
      setLatch({ key: latchKey, seq: targetSeq });
    };
    // Out of time: start over on whichever seq is the newest by now, which
    // is this one again if nothing has landed since.
    const limit = setTimeout(() => {
      debugLog("channel.load.overdue", "seq", targetSeq);
      mine.abandon();
      setOverdue((n) => n + 1);
    }, LIVE_LOAD_LIMIT_MS);
    loading.current = mine;
    setLoadingSeq(targetSeq);
    img.src = mediaFor(targetSeq);
    if (typeof img.decode === "function") {
      // decode() resolves when the bitmap is paint-ready; rejects on a
      // stale/aborted src — either way we then promote (the load may simply
      // have raced ahead). Preferred path: no flash between link and image.
      img.decode().then(promote, promote);
    } else {
      // Environments without decode() (e.g. jsdom): fall back to load/error.
      img.onload = promote;
      img.onerror = promote;
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [latchKey, targetSeq, latch, reconnects, overdue]);
  useEffect(() => () => loading.current?.abandon(), []);

  // The displayed seq: in live mode the latched (loaded) one until the next
  // decodes; before the first decode there's nothing to hold back, so show the
  // target. Fixed mode shows the URL seq directly.
  const seq = live
    ? (loadedSeq ?? targetSeq)
    : targetSeq;

  const idx = seqs.indexOf(seq);
  // When the displayed seq isn't in the payload (a stale bookmark, or an
  // exposure that vanished on a rescan — historical payloads are mutable),
  // idx === -1 would leave prev AND next null, dead-ending the viewer with no
  // way to step off the missing frame. Fall back to the sorted insertion point
  // so the neighbouring real exposures are still reachable.
  const insertAt =
    idx >= 0 ? idx : seqs.findIndex((s) => s > seq); // -1 if seq is past the end
  const prevIdx = idx >= 0 ? idx - 1 : insertAt === -1 ? seqs.length - 1 : insertAt - 1;
  const nextIdx = idx >= 0 ? idx + 1 : insertAt; // insertAt already points past seq
  const prev = prevIdx >= 0 && prevIdx < seqs.length ? seqs[prevIdx] : null;
  // The payload (and so seqs) grows the instant a new exposure lands, but in
  // live mode the displayed seq is held back until its image decodes. Navigate
  // against the *displayed* frontier, not the raw payload, so a "next" link
  // doesn't appear before the image it points at is on screen. seqs is
  // ascending, so anything after idx is newer than what's shown; suppress it
  // while we're following live (the latch will advance seq, then next reveals).
  // While live and still catching up to the newest target (its image is
  // decoding), suppress "next" so it can't reveal the not-yet-shown frame.
  // Once the latch promotes seq to targetSeq, this is the newest seq and there
  // is no next anyway — so the link only ever appears after a manual step back.
  const hasNewer = nextIdx >= 0 && nextIdx < seqs.length;
  const catchingUp = live && seq !== targetSeq;

  // A frame normally takes the place of the one in view within a moment of
  // landing. Once the view has been behind for LIVE_LAG_CUE_MS (a slow link,
  // or a load that is stuck) the seq nav says which frame it is waiting on,
  // in the slot its Next link would take; the badge still reads LIVE, since
  // the view is following, only late.
  const [lagging, setLagging] = useState(false);
  useEffect(() => {
    if (!catchingUp) {
      setLagging(false);
      return;
    }
    const due = setTimeout(() => setLagging(true), LIVE_LAG_CUE_MS);
    return () => clearTimeout(due);
  }, [catchingUp]);
  const awaitedSeq = lagging && catchingUp ? (loadingSeq ?? targetSeq) : null;

  // A live view's frame isn't always from the day in progress. It is from an
  // earlier day than the camera's newest while this channel has nothing on
  // that one (see liveDate), and the shell's date chip, which shows the
  // newest, would misdescribe it. And in an embed, which has no date chip,
  // the newest date itself may be days old after an idle spell. In both
  // cases the view names the frame's date where it would say LIVE.
  const liveDay = useLiveDay();
  const headerless = params.get("headerless") === "true";
  const earlierDay =
    live &&
    date !== "" &&
    (date !== newestDate || (headerless && date !== liveDay));

  const liveWord = useLiveWord();
  usePageTitle(
    `${cameraInfo?.title ?? camera} / ${channel}`,
    live ? (earlierDay ? date : liveWord) : seq ? `#${seq}` : undefined,
  );
  const next = hasNewer && !catchingUp ? seqs[nextIdx] : null;

  const isVideo = isVideoFor(seq);
  const src = date && seq ? mediaFor(seq) : "";

  // In fixed mode a prev/next/sibling link changes the seq (and so src) at once,
  // but the <img> keeps painting the previously decoded frame until the new one
  // loads — so the header/seq label can describe an image that isn't on screen
  // yet. Track whether the current src has finished loading and overlay a
  // spinner while it hasn't, so the swap is unmistakable. The spinner applies
  // in live mode too, but there later frames are decoded before they are shown,
  // so it is seen only on the first frame (or for an instant on a swap).
  const [imgLoaded, setImgLoaded] = useState(false);
  // Reset to "loading" whenever the source changes; an already-cached image
  // will complete near-instantly (handled below) so the spinner won't flash.
  useEffect(() => {
    setImgLoaded(false);
  }, [src]);
  // Cached images can already be complete before React attaches onLoad, which
  // would then never fire — mark loaded immediately in that case. Also stash
  // the element so the zoom-overflow measurement can read its natural size.
  const imgElRef = useRef<HTMLImageElement | null>(null);
  const imgRef = (el: HTMLImageElement | null) => {
    imgElRef.current = el;
    if (el?.complete) setImgLoaded(true);
  };
  const showSpinner = !isVideo && src !== "" && !imgLoaded;

  // Click-to-zoom for the still image. Two states:
  //   * "fill" (default, enlarged): the image is width:100% of the media column
  //     and, aspect preserved, usually taller than the frame — so it scrolls
  //     up/down inside its own box (chvScrollRef).
  //   * "fit" (shrunk): the whole image is scaled down to fit the frame height,
  //     so the entire frame is visible with no scrolling.
  // Clicking toggles between them; on the way back to "fill" we restore the
  // scroll so the point the user clicked stays under the cursor (see below).
  // The choice persists across src changes (prev/next nav and live advances):
  // once you've zoomed out to take in the whole frame, a new exposure landing
  // shouldn't yank you back to fill.
  const [zoom, setZoom] = useState<"fill" | "fit">("fill");
  const chvScrollRef = useRef<HTMLDivElement | null>(null);

  // Zoom is only meaningful when the image, at full column width (the "fill"
  // state), is taller than its frame — i.e. it actually overflows and could be
  // shrunk to fit. A frame-width plot that already fits vertically has nothing
  // to zoom, so we disable the click and the zoom cursor for it. We compute the
  // fill height from the natural aspect (naturalHeight/naturalWidth × frame
  // width) rather than reading the current rendered height, so the answer is
  // the same whether we're currently in fill or fit.
  const [canZoom, setCanZoom] = useState(false);
  useEffect(() => {
    const box = chvScrollRef.current;
    const img = imgElRef.current;
    if (!box || !img) return;
    const measure = () => {
      const nW = img.naturalWidth;
      const nH = img.naturalHeight;
      if (!nW || !nH) return;
      const fillHeight = (nH / nW) * box.clientWidth;
      // 1px slack so a frame that lands a hair over doesn't flicker zoomable.
      const overflows = fillHeight > box.clientHeight + 1;
      setCanZoom(overflows);
      // If it no longer overflows (e.g. the sidebar collapsed and widened the
      // frame past the point of overflow), a lingering "fit" has nothing to fit
      // — return to the plain fill view.
      if (!overflows) setZoom("fill");
    };
    measure();
    // Re-measure as the frame resizes (window resize, sidebar collapse) and
    // once the image's natural size is known (load fires after a src swap).
    const ro = new ResizeObserver(measure);
    ro.observe(box);
    img.addEventListener("load", measure);
    return () => {
      ro.disconnect();
      img.removeEventListener("load", measure);
    };
    // Re-run when the source changes (a differently-shaped image may now
    // over/underflow) and when imgLoaded flips (natural size becomes known).
  }, [src, imgLoaded]);

  const onImageClick = (e: React.MouseEvent<HTMLImageElement>) => {
    const box = chvScrollRef.current;
    if (!box || !canZoom) return;
    if (zoom === "fill") {
      // Enlarged → shrink to fit. Nothing to restore; the fit image has no
      // scroll. (We remember nothing here; the enlarge step recomputes.)
      setZoom("fit");
      return;
    }
    // Shrunk → enlarge. Map the clicked point (its fraction down the currently
    // rendered image) onto the taller "fill" image, then scroll so that same
    // point sits back under the cursor's position within the box.
    const imgRect = e.currentTarget.getBoundingClientRect();
    const clickedFrac =
      imgRect.height > 0 ? (e.clientY - imgRect.top) / imgRect.height : 0;
    const cursorInBox = e.clientY - box.getBoundingClientRect().top;
    setZoom("fill");
    // After the layout flips to the taller image, place the clicked fraction of
    // its new height back under the cursor. Done post-paint so scrollHeight is
    // the enlarged image's.
    requestAnimationFrame(() => {
      const b = chvScrollRef.current;
      if (!b) return;
      b.scrollTop = clickedFrac * b.scrollHeight - cursorInBox;
    });
  };

  const navTo = (s: number) =>
    keepHeaderless(
      `/${location}/${camera}/${channel}?seq=${s}&date=${date}`,
      params,
    );

  const navigate = useNavigate();

  // Preload neighbouring images for instant prev/next (skip videos). Not
  // while a live view is still loading a newer frame: the one before the
  // frame in view may be one it skipped, and fetching that alongside would
  // slow the frame being waited for.
  //
  // A preload is stopped once its frame is no longer a neighbour, so stepping
  // quickly through a night leaves no trail of full-size downloads running
  // behind it. The exception is the frame just stepped to: the <img> on the
  // page is sharing that download.
  const neighbours = useRef(new Map<string, HTMLImageElement>());
  const prevSrc = prev !== null ? mediaFor(prev) : null;
  const nextSrc = next !== null ? mediaFor(next) : null;
  useEffect(() => {
    const wanted =
      isVideo || catchingUp
        ? []
        : [prevSrc, nextSrc].filter((url) => url !== null);
    for (const [url, img] of neighbours.current) {
      if (url === src || wanted.includes(url)) continue;
      img.src = "";
      neighbours.current.delete(url);
    }
    for (const url of wanted) {
      if (neighbours.current.has(url)) continue;
      const img = new Image();
      img.src = url;
      neighbours.current.set(url, img);
    }
  }, [prevSrc, nextSrc, isVideo, catchingUp, src]);
  useEffect(() => {
    const held = neighbours.current;
    return () => {
      for (const img of held.values()) img.src = "";
      held.clear();
    };
  }, []);

  const channelInfo = cameraInfo?.channels?.find((c) => c.name === channel);

  // Sibling channels offering the same exposure: every configured channel whose
  // payload lists this seq on this date (the current channel included, shown as
  // the active item). Ordered by the camera's channel config so the strip reads
  // the same as the table's channel columns. Each links to the same seq+date in
  // that channel, dropping out of live mode like every other nav here.
  const siblingChannels = useMemo(
    () =>
      (cameraInfo?.channels ?? []).filter((c) =>
        (payload?.channels[c.name] ?? []).includes(seq),
      ),
    [cameraInfo, payload, seq],
  );

  // The sibling channels either side of the current one, for shift-arrow
  // stepping through the channels that share this exposure. Null at the ends
  // (no wraparound), mirroring the seq nav's boundary behaviour.
  const chanNavTo = (name: string) =>
    keepHeaderless(
      `/${location}/${camera}/${name}?seq=${seq}&date=${date}`,
      params,
    );
  const chanIdx = siblingChannels.findIndex((c) => c.name === channel);
  const prevChan =
    chanIdx > 0 ? siblingChannels[chanIdx - 1].name : null;
  const nextChan =
    chanIdx >= 0 && chanIdx < siblingChannels.length - 1
      ? siblingChannels[chanIdx + 1].name
      : null;

  // Arrow-key navigation. Plain arrows step the seq back/forward; shift-arrows
  // step through the other channels available for this seq. We preventDefault
  // on any arrow we actually act on — Shift+Arrow is the browser's
  // extend-selection shortcut, so without this stepping channels would drag a
  // text selection across the page. The keys stand down while a field has
  // focus, or a modal (the shortcuts panel) or the date picker is up, and
  // the plain arrows while a movie has focus: there they are the player's
  // own keys, to seek with.
  //
  // A held key repeats some thirty times a second. Each repeat steps on only
  // once the frame it has reached is drawn, so holding an arrow runs through
  // the night as fast as its frames arrive and no faster, rather than start
  // a download for every frame passed. Separate presses each step at once.
  //
  // An effect event, so the one listener reads where the arrows lead as of
  // the latest render.
  const onKey = useEffectEvent((e: KeyboardEvent) => {
    if (pageKeysPaused() || dialogOpen()) return;
    const inMovie = document.activeElement instanceof HTMLVideoElement;
    const to =
      pressed(e, "prevChannel") && prevChan !== null
        ? chanNavTo(prevChan)
        : pressed(e, "nextChannel") && nextChan !== null
          ? chanNavTo(nextChan)
          : pressed(e, "prevExposure") && prev !== null && !inMovie
            ? navTo(prev)
            : pressed(e, "nextExposure") && next !== null && !inMovie
              ? navTo(next)
              : null;
    if (to === null) return;
    e.preventDefault();
    if (e.repeat && !imgElRef.current?.complete) return;
    navigate(to);
  });
  useEffect(() => {
    const listener = (e: KeyboardEvent) => onKey(e);
    window.addEventListener("keydown", listener);
    return () => window.removeEventListener("keydown", listener);
  }, []);

  // Sidebar rows for the displayed exposure. Mirror the table's conventions:
  //   * Drop object/array values — they're foldout-only in the table and have
  //     no inline form here, so showing "[object Object]" is noise.
  //   * Drop "_"/"@"-prefixed keys as their own rows; the "_<col>" entries are
  //     per-cell colour indicators (consumed below), "@<col>" are empty-channel
  //     replacements that aren't real metadata.
  //   * Each remaining value carries the cell-colour class named by its
  //     matching "_<col>" indicator, so the value text gets the same band/flag
  //     background the table cell would.
  const row = (metadata?.[String(seq)] ?? {}) as Record<string, unknown>;
  const metaEntries = Object.entries(row)
    .filter(
      ([k, v]) =>
        k[0] !== "_" &&
        k[0] !== "@" &&
        !(v !== null && typeof v === "object"),
    )
    .map(([k, v]) => ({ k, v, flag: cellFlagClass(row[`_${k}`]) }));

  return (
    <section
      className={`channel-view${metaCollapsed ? " meta-collapsed" : ""}`}
    >
      {/* Head: channel swatch + title, live/seq status, prev/next nav. */}
      <header className="chv-vhead channel-head">
        <span
          className="sw"
          style={{ background: channelInfo?.colour ?? "var(--line-mid)" }}
        />
        <h3>
          {cameraInfo?.title ?? camera} / {channel}
        </h3>
        {live &&
          (earlierDay ? (
            <span
              className="tag live-badge"
              role="status"
              title={
                date !== newestDate
                  ? `No ${channel} frame yet on ${newestDate}. This is the channel's latest, from ${date}.`
                  : "The newest night with data. Nothing has arrived yet for the current observing night."
              }
            >
              latest · {date}
            </span>
          ) : (
            <LiveBadge />
          ))}
        {src && !isVideo && (
          <a
            className="chv-iconlink"
            href={src}
            target="_blank"
            rel="noopener noreferrer"
            title="Open image in new tab"
            aria-label="Open image in new tab"
          >
            <ViewerIcon />
          </a>
        )}
        <span style={{ flex: 1 }} />
        <nav className="seq-nav">
          {prev !== null ? (
            <Link
              className="seq-arrow"
              to={navTo(prev)}
              aria-label={`Previous (${prev})`}
              title={`Previous exposure (${keyHint("prevExposure")})`}
              aria-keyshortcuts={ariaKeys("prevExposure")}
            >
              <ArrowLeftIcon />
              {prev}
            </Link>
          ) : (
            <span className="seq-arrow seq-arrow-off" aria-hidden="true">
              <ArrowLeftIcon />
            </span>
          )}
          <span className="seq-current">{seq}</span>
          {next !== null ? (
            <Link
              className="seq-arrow"
              to={navTo(next)}
              aria-label={`Next (${next})`}
              title={`Next exposure (${keyHint("nextExposure")})`}
              aria-keyshortcuts={ariaKeys("nextExposure")}
            >
              {next}
              <ArrowRightIcon />
            </Link>
          ) : awaitedSeq !== null ? (
            <span
              className="seq-arrow seq-awaited"
              role="status"
              aria-label={`Loading exposure ${awaitedSeq}`}
              title={`Exposure ${awaitedSeq} has landed and is loading`}
            >
              {awaitedSeq}
              <span className="chv-spinner" />
            </span>
          ) : (
            <span className="seq-arrow seq-arrow-off" aria-hidden="true">
              <ArrowRightIcon />
            </span>
          )}
          {!live && (
            <Link
              className="seq-arrow seq-jump"
              to={keepHeaderless(
                `/${location}/${camera}/${channel}/current`,
                params,
              )}
              title="Jump to current"
              aria-label="Jump to current"
            >
              <JumpToCurrentIcon />
            </Link>
          )}
        </nav>
      </header>

      <div className="media">
        {siblingChannels.length > 1 && (
          <nav
            className="chv-chan-strip"
            aria-label="Channels for this exposure"
            title={`${keyHint("prevChannel")} / ${keyHint("nextChannel")} to switch channel`}
          >
            {siblingChannels.map((c) => {
              const active = c.name === channel;
              const style = {
                background: c.colour ?? "var(--line-mid)",
                color: c.text_colour ?? undefined,
              };
              return active ? (
                <span
                  key={c.name}
                  className="chv-chan active"
                  style={style}
                  aria-current="page"
                >
                  {c.title}
                </span>
              ) : (
                <Link
                  key={c.name}
                  className="chv-chan"
                  style={style}
                  to={chanNavTo(c.name)}
                >
                  {c.title}
                </Link>
              );
            })}
          </nav>
        )}
        {src &&
          (isVideo ? (
            <ProxiedVideo src={src} controls />
          ) : (
            // Wrap so the loading spinner can centre over the image itself, not
            // the whole media column (which also holds the channel strip above).
            // The wrapper is also the vertical scroll box for the enlarged image.
            <div
              ref={chvScrollRef}
              className={
                `chv-frame chv-zoom-${zoom}` + (canZoom ? " chv-zoomable" : "")
              }
            >
              {/* src is the latched seq, decoded before promotion (see
                  loadedSeq), so the image, seq label, and prev/next links all
                  change together. Click toggles fill/fit zoom. */}
              <ProxiedImg
                ref={imgRef}
                src={src}
                alt={`${channel} ${seq}`}
                onLoad={() => setImgLoaded(true)}
                onError={() => setImgLoaded(true)}
                onClick={onImageClick}
                className={imgLoaded ? undefined : "chv-img-loading"}
              />
              {showSpinner && (
                <div
                  className="chv-img-spinner"
                  role="status"
                  aria-label="Loading image"
                >
                  <span className="chv-spinner" />
                </div>
              )}
            </div>
          ))}
      </div>

      <aside className="metadata-sidebar">
        {metaCollapsed ? (
          // Collapsed: a thin rail whose button reopens the panel. Reusing the
          // chevron (rotated to point left) keeps the affordance consistent.
          <button
            type="button"
            className="chv-meta-toggle collapsed"
            onClick={() => setMetaCollapsed(false)}
            aria-label="Show exposure metadata"
            aria-expanded={false}
            title="Show metadata"
          >
            <ChevronDownIcon />
          </button>
        ) : (
          <>
            <div className="chv-section-h">
              <span>Exposure metadata</span>
              <button
                type="button"
                className="chv-meta-toggle"
                onClick={() => setMetaCollapsed(true)}
                aria-label="Hide exposure metadata"
                aria-expanded={true}
                title="Hide metadata"
              >
                <ChevronDownIcon />
              </button>
            </div>
            {metaEntries.length === 0 ? (
              <p className="skeleton">No metadata for this exposure.</p>
            ) : (
              <div className="chv-meta-grid">
                {metaEntries.map(({ k, v, flag }) => {
                  // Floats truncate to 3dp like the table's cells, with the
                  // full value on hover.
                  const { display, title } = formatCell(v);
                  return (
                    <Fragment key={k}>
                      <div className="k">{k}</div>
                      <div className={flag ? `v ${flag}` : "v"} title={title}>
                        {display}
                      </div>
                    </Fragment>
                  );
                })}
              </div>
            )}
          </>
        )}
      </aside>
    </section>
  );
}
