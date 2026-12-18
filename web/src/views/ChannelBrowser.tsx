import { useEffect, useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link, useNavigationType, useParams } from "react-router-dom";
import { api } from "../lib/api";
import { queryKeys } from "../lib/liveQuery";
import { STALE, staleTimeForDate } from "../lib/queryClient";
import { useLiveDay } from "../lib/liveDay";
import { useLive, useLiveTopic } from "../lib/LiveContext";
import { usePageTitle } from "../lib/usePageTitle";
import { noteCameraTabShown } from "../lib/cameraTabPref";
import type { ChannelOut, DatePayload } from "../lib/types";
import { ProxiedImg, ProxiedVideo } from "../components/ProxiedMedia";
import { VIDEO_EXTS } from "./PerDayChannel";

// The Channels tab: a responsive grid of latest-frame cards, one per channel,
// each showing that channel's most recent image (as the server's shrunk copy,
// api.thumbUrl) or movie (for per-day channels) with its title, live/day tag,
// and a seq line (plus an "N behind" cue when it lags). A card opens the
// channel's live viewer or, when it has no frame on the grid's day, the
// channel's last date with data; a per-day card opens its own viewer. Ported from the design's
// "Layout A" (design/from-claude/channels-layouts.jsx) into the current v2
// light design language, driven by the real camera config + date payload.

interface LatestMedia {
  src: string | null;
  isVideo: boolean;
  // Label for the latest exposure ("Seq num 786" for a seq, "movie"/"stills"
  // for per-day artifacts).
  seqLabel: string | null;
  // Numeric latest seq for live channels (null for per-day artifacts, which
  // have no comparable sequence). Drives the cross-card staleness cue.
  seq: number | null;
}

// A live card is flagged stale once its latest seq trails the night's frontier
// (the highest seq any live card has reached) by more than this many frames.
// Seqs aren't perfectly comparable across channels with different cadences, so
// the threshold is deliberately loose — the cue should catch a card that has
// clearly fallen behind, not flicker on normal frame-to-frame jitter.
const STALE_SEQ_LAG = 5;

// Resolve a channel's latest media URL from the date payload. Live channels
// take the highest seq present; per-day channels build a proxy URL from the
// entry's seq segment and extension.
function latestFor(
  ch: ChannelOut,
  payload: DatePayload | undefined,
  location: string,
  camera: string,
): LatestMedia {
  if (!payload) return { src: null, isVideo: false, seqLabel: null, seq: null };

  if (ch.per_day) {
    const ref = payload.per_day?.[ch.name];
    if (!ref) return { src: null, isVideo: false, seqLabel: null, seq: null };
    const seqSeg = ref.seq;
    // The per-day entry carries its own extension; the channel default is
    // only a fallback for an index written before that was recorded.
    const fileExt = ref.ext || payload.extensions?.[ch.name]?.default || "mp4";
    const src = api.perDayMediaUrl(
      location,
      camera,
      ch.name,
      payload.date,
      seqSeg,
      fileExt,
    );
    const isVideo = VIDEO_EXTS.includes(fileExt);
    return { src, isVideo, seqLabel: isVideo ? "movie" : "stills", seq: null };
  }

  const seqs = (payload.channels?.[ch.name] ?? []).filter(
    (n): n is number => typeof n === "number",
  );
  if (seqs.length === 0)
    return { src: null, isVideo: false, seqLabel: null, seq: null };
  const seq = Math.max(...seqs);

  const ext = payload.extensions?.[ch.name];
  const fileExt = ext?.exceptions?.[String(seq)] ?? ext?.default ?? "png";
  const isVideo = VIDEO_EXTS.includes(fileExt);
  const src = api.mediaUrl(
    location,
    camera,
    ch.name,
    payload.date,
    String(seq).padStart(6, "0"),
    `image.${fileExt}`,
  );
  return { src, isVideo, seqLabel: `Seq num ${seq}`, seq };
}

function ChannelCard({
  ch,
  media,
  href,
  lag,
  lastDate,
}: {
  ch: ChannelOut;
  media: LatestMedia;
  href: string;
  // How many frames this live card trails the night's frontier by, or null
  // when staleness doesn't apply (per-day card, no frame yet, or no frontier).
  lag: number | null;
  // The channel's most recent date with data when it has no frame on the
  // grid's day, so the empty placeholder names where its last plot is (the
  // card links there). Null when the channel has never had data.
  lastDate: string | null;
}) {
  const stale = lag !== null && lag > STALE_SEQ_LAG;
  // While the card's image is still loading the browser paints it top-down; dim
  // it and show a spinner until it's done so the card reads as "loading" rather
  // than half-drawn. The card is keyed by channel name (not src), so it does
  // NOT remount on a live frame swap. What is kept is therefore which src
  // has loaded, not a flag: a new frame is loading simply by not being that
  // one, and an image the browser already holds (img.complete in the ref)
  // is loaded from the first draw, with no spinner in between. A flag set
  // by the ref and cleared by an effect on each src lost that: the two
  // cancelled on mount, and a cached image showed as loading until its
  // load event.
  const [loadedSrc, setLoadedSrc] = useState<string | null>(null);
  const imgLoaded = loadedSrc === media.src;
  const loaded = () => setLoadedSrc(media.src);
  const imgRef = (el: HTMLImageElement | null) => {
    if (el?.complete) loaded();
  };
  // A live channel's tag pulses to say its card follows the newest frame,
  // which it can't while the tab's connection is down.
  const { disconnected } = useLive();
  return (
    <Link className={`chc-card${stale ? " chc-card--stale" : ""}`} to={href}>
      <div className="chc-frame">
        {media.src ? (
          media.isVideo ? (
            <ProxiedVideo src={media.src} muted playsInline preload="metadata" />
          ) : (
            <>
              <ProxiedImg
                ref={imgRef}
                src={api.thumbUrl(media.src)}
                alt={`${ch.title} latest`}
                loading="lazy"
                // A preview, not the content: let the channel page's requests
                // go first if the user clicks through mid-load.
                fetchPriority="low"
                onLoad={loaded}
                onError={loaded}
                className={imgLoaded ? undefined : "chc-img-loading"}
              />
              {!imgLoaded && (
                <div
                  className="chc-img-spinner"
                  role="status"
                  aria-label="Loading image"
                >
                  <span className="chv-spinner" />
                </div>
              )}
            </>
          )
        ) : lastDate ? (
          <div className="chc-empty">
            <span className="chc-empty-label">last frame</span>
            <span className="chc-empty-date">{lastDate}</span>
          </div>
        ) : (
          <div className="chc-empty">no recent frame</div>
        )}
      </div>
      <div className="chc-body">
        <span className="sw" style={{ background: ch.colour ?? "var(--line-mid)" }} />
        <div className="chc-title">{ch.title}</div>
        {ch.per_day ? (
          <span className="tag chv-tag">day</span>
        ) : disconnected ? (
          <span
            className="tag chv-tag stalled"
            title="This tab has lost its live connection to the server, so this card is not following new frames."
          >
            disconnected
          </span>
        ) : (
          <span className="tag chv-tag live">live</span>
        )}
      </div>
      <div className="chc-foot">
        {media.seqLabel && <span className="chc-seq">{media.seqLabel}</span>}
        {stale && (
          <span className="chc-lag" title={`${lag} frames behind the latest channel`}>
            {lag} behind
          </span>
        )}
      </div>
    </Link>
  );
}

export function ChannelBrowser() {
  const { location = "", camera = "" } = useParams();

  const { data: cameraInfo, isPending, isError } = useQuery({
    queryKey: queryKeys.camera(location, camera),
    queryFn: () => api.camera(location, camera),
    staleTime: STALE.config,
  });

  usePageTitle(cameraInfo?.title ?? camera, "Channels");

  // Back, Forward or a page load brought this tab to Channels, so Channels is
  // its choice now, as a click on the tab would have made it (see
  // lib/cameraTabPref).
  const arrivedBy = useNavigationType();
  useEffect(() => {
    if (arrivedBy === "POP") noteCameraTabShown("channels");
  }, [arrivedBy, location, camera]);

  // The latest day with data drives "latest frame" for every channel.
  const { data: calendar } = useQuery({
    queryKey: queryKeys.calendar(location, camera),
    queryFn: () => api.calendar(location, camera),
    staleTime: STALE.calendar,
  });
  const date = calendar?.dates?.[0] ?? "";

  // Subscribe to this camera's live topic so new exposures advance the cards
  // without a reload — the same subscription the table and single-channel
  // views use. A channelData message invalidates the date payload below, which
  // re-resolves each card's latest frame. Without this the grid froze on its
  // first fetch while the table (which does subscribe) kept updating.
  useLiveTopic({ topic: "camera", location, camera });
  const { disconnected } = useLive();
  // Whether the day these cards are drawn from is the live day. The cards
  // always show the newest day with data (calendar.dates[0]); if that isn't
  // the live day, the grid is an older night, not "now".
  const liveDay = useLiveDay();
  const isLiveDay = date === liveDay;

  const { data: payload } = useQuery({
    queryKey: queryKeys.datePayload(location, camera, date),
    queryFn: () => api.datePayload(location, camera, date),
    enabled: date !== "",
    staleTime: date ? staleTimeForDate(new Date(date)) : 0,
  });

  const channels = useMemo(
    () => (Array.isArray(cameraInfo?.channels) ? cameraInfo.channels : []),
    [cameraInfo],
  );
  const live = channels.filter((c) => !c.per_day);
  const perDay = channels.filter((c) => c.per_day);

  if (isPending) return <p className="skeleton">Loading channels…</p>;
  if (isError) return <p role="alert">Could not load channels.</p>;
  if (channels.length === 0)
    return <p className="skeleton">This camera has no channels.</p>;

  // The night's frontier: the highest latest-seq any live card has reached.
  // Per-day cards carry no comparable seq, so they're excluded from both the
  // frontier and the staleness cue.
  const frontier = Math.max(
    0,
    ...live.map((ch) => latestFor(ch, payload, location, camera).seq ?? 0),
  );

  // Per-channel last-known date, supplied by the calendar so an empty card
  // can deep-link without scanning older payloads client-side.
  const channelLatest = calendar?.channel_latest ?? {};

  // An empty card's last-known date: the channel's most recent date with data
  // when it has none on the grid's day. Null when it has a frame today or has
  // never had data (so the card reads "no recent frame", not a stale date).
  const lastDateFor = (ch: ChannelOut, media: LatestMedia) => {
    if (media.src) return null;
    const last = channelLatest[ch.name];
    return last && last !== date ? last : null;
  };

  // Where a card links. A card with a frame on the grid's day opens the live
  // view (follows the newest exposure). A live card with *no* frame today but
  // data on an earlier day links straight to that day's last plot — a bare
  // ?date= (no seq) which the viewer resolves to the newest seq there. Per-day
  // channels stay on /current: for them the live viewer follows the channel's
  // own newest date, so it already opens on that last artifact and moves on
  // when the next night's lands.
  const hrefFor = (ch: ChannelOut, media: LatestMedia) => {
    const current = `/${location}/${camera}/${ch.name}/current`;
    const last = lastDateFor(ch, media);
    if (!last || ch.per_day) return current;
    return `/${location}/${camera}/${ch.name}?date=${last}`;
  };

  const renderGroup = (title: string, list: ChannelOut[]) =>
    list.length > 0 && (
      <section className="chc-group">
        <div className="chc-group-head">
          <h2>{title}</h2>
          <span className="chc-count">{list.length}</span>
        </div>
        <div className="chc-grid">
          {list.map((ch) => {
            const media = latestFor(ch, payload, location, camera);
            // Lag only applies once we have a frontier and this card has a seq.
            const lag =
              media.seq !== null && frontier > 0 ? frontier - media.seq : null;
            return (
              <ChannelCard
                key={ch.name}
                ch={ch}
                media={media}
                href={hrefFor(ch, media)}
                lastDate={lastDateFor(ch, media)}
                lag={lag}
              />
            );
          })}
        </div>
      </section>
    );

  return (
    <div className="chc-root">
      {date !== "" && (
        <div
          className={`chc-dayobs${
            !isLiveDay
              ? " chc-dayobs--past"
              : disconnected
                ? " chc-dayobs--stalled"
                : " chc-dayobs--live"
          }`}
        >
          <span className="chc-dayobs-dot" aria-hidden="true" />
          {isLiveDay ? (
            <span>
              Showing <strong>tonight</strong> · {date}
              {disconnected && " — disconnected, not updating"}
            </span>
          ) : (
            <span>
              Latest data is from <strong>{date}</strong> — not the current
              observing day
            </span>
          )}
        </div>
      )}
      {renderGroup("Image channels", live)}
      {renderGroup("Per night", perDay)}
    </div>
  );
}
