import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { useParams, useSearchParams } from "react-router-dom";
import { api } from "../lib/api";
import { queryKeys } from "../lib/liveQuery";
import { STALE, staleTimeForDate } from "../lib/queryClient";
import { useLiveDay } from "../lib/liveDay";
import { useLive, useLiveTopic, useReconnects } from "../lib/LiveContext";
import { usePageTitle } from "../lib/usePageTitle";
import { DatePicker } from "../components/DatePicker";
import { DownloadMovieLink } from "../components/DownloadMovieLink";
import { RangeArrowIcon, ViewerIcon } from "../components/Icons";
import { ProxiedImg, ProxiedVideo } from "../components/ProxiedMedia";

// Live view (live_view cameras, e.g. All Sky): a single panel showing the most
// recent movie and (on the current date) the latest still, rather than a
// per-seq-num table. Its channels (movies, stills) are ordinary per-seq-num
// channels in config and in the bucket (integer seqs under payload.channels).
//
// Two modes, keyed off whether the date is the newest one in the calendar:
//
//   * Current date: live. Show the latest still AND the latest movie, each at
//     its highest integer seq. A channelData live message invalidates the date
//     payload so the panel advances to a newer seq in place, no reload.
//
//   * Historical date: movie only. The last movie written for a finished day
//     carries the "final" sentinel seq (.../movies/final/...), so we request
//     that directly through the proxy — which resolves it by S3 prefix and so
//     does NOT depend on the index/cache, which may be incomplete if the
//     poller was interrupted before the final movie was recorded. Stills are
//     not shown for past days. A night whose final movie was never written
//     says so once the request for it has failed.
export function AllSky() {
  const { location = "", camera = "" } = useParams();
  const [params, setParams] = useSearchParams();

  const { data: cameraInfo } = useQuery({
    queryKey: queryKeys.camera(location, camera),
    queryFn: () => api.camera(location, camera),
    staleTime: STALE.config,
  });

  const { data: calendar } = useQuery({
    queryKey: queryKeys.calendar(location, camera),
    queryFn: () => api.calendar(location, camera),
    staleTime: STALE.calendar,
  });
  const date = params.get("date") ?? calendar?.dates[0] ?? "";
  // The newest night with data is laid out as the night in progress: its
  // latest still, and its movie so far. Every older night is historical, and
  // shows its final movie. That choice is by newest, not by the live day: the
  // final movie is only made after the noon-UTC rollover, so a view that
  // turned historical at the rollover would ask for one that isn't there yet.
  const isNewest = date !== "" && date === calendar?.dates[0];
  // Whether the view may call itself live is the live day's to say (see
  // lib/liveDay), as it is for the date chip: the newest night isn't live
  // once the observing day has moved on from it.
  const liveDay = useLiveDay();
  const isLiveDay = date === liveDay;
  usePageTitle(cameraInfo?.title ?? camera, date);

  // Live updates for this camera, so channelData for today lands live.
  useLiveTopic({ topic: "camera", location, camera });
  const { disconnected } = useLive();

  // Historical movies that failed to load. A past night's final movie is
  // asked for without knowing it exists (see `tiles`), and for a night that
  // never had one written the player would stay empty with nothing to say
  // why. Kept with the count of reconnects as it was then, so a movie lost to
  // a dropped connection is asked for again once the connection is back.
  const reconnects = useReconnects();
  const [noMovie, setNoMovie] = useState<string[]>([]);
  const movieKey = (src: string) => `${reconnects} ${src}`;
  const lacking = (t: Tile) => noMovie.includes(movieKey(t.src));

  const { data: payload } = useQuery({
    queryKey: queryKeys.datePayload(location, camera, date),
    queryFn: () => api.datePayload(location, camera, date),
    enabled: date !== "",
    staleTime: date ? staleTimeForDate(new Date(date)) : 0,
  });

  // Channels declared as video in the camera's mosaic view are "movie"
  // channels; the rest (stills) render as images.
  const videoChannels = useMemo(
    () =>
      new Set(
        // Optional-chain through mosaic_view_meta too: a camera config without
        // it (backend mid-deploy, or a fetch stub) would otherwise throw on
        // .filter and white-screen the view.
        (cameraInfo?.mosaic_view_meta ?? [])
          .filter((m) => m.media_type === "video")
          .map((m) => m.channel),
      ),
    [cameraInfo],
  );

  const tiles = useMemo<Tile[]>(() => {
    // Wait for the calendar too: until it says which date is newest,
    // isNewest reads false, so a link to today would briefly render it as
    // historical and request a "final" movie that doesn't exist yet.
    if (!cameraInfo || !calendar) return [];

    return (cameraInfo.channels ?? []).flatMap((ch): Tile[] => {
      const isVideo = videoChannels.has(ch.name);

      // Historical: movie channels resolve to the "final" sentinel directly,
      // bypassing the (possibly incomplete) index. Stills are skipped.
      if (!isNewest) {
        if (!isVideo) return [];
        return [
          {
            channel: ch.name,
            title: ch.title,
            seq: "final",
            isVideo: true,
            src: api.mediaUrl(location, camera, ch.name, date, "final", "movie.mp4"),
          },
        ];
      }

      // Current date: latest artifact at the highest integer seq.
      if (!payload) return [];
      const seqs = (payload.channels[ch.name] ?? []).filter(
        (n): n is number => typeof n === "number",
      );
      if (seqs.length === 0) return [];
      const seq = Math.max(...seqs);
      const ext =
        payload.extensions[ch.name]?.exceptions?.[String(seq)] ??
        payload.extensions[ch.name]?.default ??
        (isVideo ? "mp4" : "png");
      return [
        {
          channel: ch.name,
          title: ch.title,
          seq,
          isVideo,
          src: api.mediaUrl(
            location,
            camera,
            ch.name,
            date,
            String(seq).padStart(6, "0"),
            `image.${ext}`,
          ),
        },
      ];
    });
  }, [
    cameraInfo,
    calendar,
    payload,
    videoChannels,
    isNewest,
    location,
    camera,
    date,
  ]);

  return (
    <section className="live-view allsky-wrap">
      {/* Toolbar: historical-date picker + live/historical indicator. */}
      <div className="allsky-toolbar">
        <DatePicker
          dates={calendar?.dates ?? []}
          counts={calendar?.counts ?? {}}
          maxSeq={calendar?.max_seq ?? {}}
          movies
          title={cameraInfo?.title ?? camera}
          value={date}
          connected={!disconnected}
          // Merge with the existing params (as Layout's applyDate does):
          // replacing them wholesale would drop unrelated ones, e.g.
          // headerless=true.
          onChange={(d) =>
            setParams((prev) => {
              const p = new URLSearchParams(prev);
              p.set("date", d);
              return p;
            })
          }
        />
        <span style={{ flex: 1 }} />
        {!isNewest ? (
          <span className="tag">historical · {date}</span>
        ) : !isLiveDay ? (
          <span
            className="tag"
            title="The newest night with imagery. Nothing has arrived yet for the current observing night."
          >
            latest · {date}
          </span>
        ) : disconnected ? (
          <span
            className="tag stalled"
            title="This tab has lost its live connection to the server, so this view is not following new data."
          >
            disconnected
          </span>
        ) : (
          <span className="tag live">live</span>
        )}
      </div>

      {/* Historical: --fit sizes the lone movie to the stage's height. The
          newest night's pair fill their columns' width and may scroll. */}
      <div
        className={`media-stage live-view-media${isNewest ? "" : " media-stage--fit"}`}
      >
        {calendar && tiles.length === 0 && date !== "" && (
          <p className="skeleton">No imagery yet for {date}.</p>
        )}
        {tiles.filter(lacking).map((t) => (
          <p key={t.channel} className="skeleton">
            No movie for {date}.
          </p>
        ))}
        {tiles.filter((t) => !lacking(t)).map((t) => (
          // One cell per tile: a column of the current day's wrapping row, or
          // (historical) the size container the movie caps itself against.
          <div key={t.channel} className="media-cell">
            <figure className="media-col live-view-item">
              <figcaption className="media-head">
                {isNewest ? (
                  <>
                    <span className="amh-title">{t.title}</span>
                    <span className="amh-end">
                      <span className="amh-meta live-view-seq">
                        {t.isVideo ? (
                          // The live movie is the night so far: every frame
                          // from the first up to this seq.
                          <span
                            className="amh-range"
                            title={`Movie of frames 1 to ${t.seq}`}
                          >
                            #1
                            <RangeArrowIcon />#{t.seq}
                          </span>
                        ) : (
                          `#${t.seq}`
                        )}
                      </span>
                      {t.isVideo ? (
                        <DownloadMovieLink src={t.src} />
                      ) : (
                        // The still opens full-size in a new tab (the proxy
                        // serves it inline) rather than downloading.
                        <a
                          className="amh-action"
                          href={t.src}
                          target="_blank"
                          rel="noopener noreferrer"
                          title="Open image in new tab"
                          aria-label="Open image in new tab"
                        >
                          <ViewerIcon />
                        </a>
                      )}
                    </span>
                  </>
                ) : (
                  // Historical: the lone movie needs no title, so the caption
                  // is just its (labelled) download button.
                  <span className="amh-end">
                    <DownloadMovieLink src={t.src} showLabel />
                  </span>
                )}
              </figcaption>
              <div className="media-frame">
                {t.isVideo ? (
                  // Loop the all-sky movie continuously. autoPlay needs muted
                  // to be allowed by browser policy; playsInline keeps it from
                  // going fullscreen on mobile.
                  <ProxiedVideo
                    src={t.src}
                    controls
                    loop
                    autoPlay
                    muted
                    playsInline
                    // The night in progress has its movie in the index, so
                    // a failure there is the transfer's, and the player's
                    // to retry.
                    onError={
                      isNewest
                        ? undefined
                        : () =>
                            setNoMovie((failed) => [
                              ...failed,
                              movieKey(t.src),
                            ])
                    }
                  />
                ) : (
                  <ProxiedImg src={t.src} alt={`${t.title} ${t.seq}`} />
                )}
              </div>
            </figure>
          </div>
        ))}
      </div>
    </section>
  );
}

interface Tile {
  channel: string;
  title: string;
  seq: number | string;
  isVideo: boolean;
  src: string;
}
