import { useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link, useParams } from "react-router-dom";
import { api } from "../lib/api";
import { queryKeys } from "../lib/liveQuery";
import { STALE } from "../lib/queryClient";
import { cameraDataState, useLiveDay } from "../lib/liveDay";
import { useReconnects } from "../lib/LiveContext";
import { usePageTitle } from "../lib/usePageTitle";
import { ProxiedImg } from "../components/ProxiedMedia";
import { BrandHero } from "../components/BrandHero";

// The camera-card thumbnail: the latest frame of the camera's primary channel
// (CameraSummary.primary_image, resolved server-side), fetched as the server's
// shrunk copy (api.thumbUrl) rather than the full frame. Reuses the Channels
// grid's image-loading logic (see ChannelBrowser's ChannelCard): the image
// fades in once loaded rather than painting top-down, with a spinner overlay
// meanwhile. It keeps which src has loaded, so a swap is loading at once and
// a cached image (img.complete in the ref) never is. Falls back to the shared
// "no recent frame" placeholder when there's no indexed frame or the image
// fails to load.
function CamThumb({ src, offline }: { src: string | null; offline: boolean }) {
  const [loadedSrc, setLoadedSrc] = useState<string | null>(null);
  const imgLoaded = loadedSrc === src;
  const [failed, setFailed] = useState(false);
  // The card doesn't remount on a live frame swap, so a prior failure is
  // cleared whenever src changes. Without this a single transient 404 pinned
  // the card to "no recent frame" permanently.
  useEffect(() => {
    setFailed(false);
  }, [src]);
  // Nor is a failure final once the tab's connection has dropped and come
  // back: the thumbnail may have been asked for while it was down.
  const reconnects = useReconnects();
  useEffect(() => setFailed(false), [reconnects]);
  const imgRef = (el: HTMLImageElement | null) => {
    if (el?.complete) setLoadedSrc(src);
  };
  if (offline || !src || failed)
    return (
      <div className="chc-empty">
        {offline ? "no recent data" : "no recent frame"}
      </div>
    );
  return (
    <>
      <ProxiedImg
        ref={imgRef}
        className={"cam-thumb-img" + (imgLoaded ? "" : " chc-img-loading")}
        src={api.thumbUrl(src)}
        alt=""
        loading="lazy"
        // A preview, not the content: let the next page's requests go first
        // if the user clicks through while thumbnails are still arriving.
        fetchPriority="low"
        onLoad={() => setLoadedSrc(src)}
        onError={() => setFailed(true)}
      />
      {!imgLoaded && (
        <div className="chc-img-spinner" role="status" aria-label="Loading image">
          <span className="chv-spinner" />
        </div>
      )}
    </>
  );
}

const DOT_TITLE: Record<string, string> = {
  offline: "Offline — this camera is disabled in the configuration.",
  fresh: "Live — this camera has data for the current observing day.",
  stale: "Stale — no data yet for the current observing day; showing an earlier night.",
  nodata: "No data — this camera has never produced any data.",
};

// Freshness → the cam-card status label + modifier class. "nodata" (a camera
// that has never produced anything) maps to an empty class so it falls through
// to the neutral grey dot, keeping it visually distinct from the amber "stale"
// (a camera with history that's merely behind).
const STATUS_LABEL: Record<string, string> = {
  fresh: "live",
  stale: "stale",
  offline: "offline",
  nodata: "no data",
};
const STATUS_CLASS: Record<string, string> = {
  fresh: "on",
  stale: "stale",
  offline: "",
  nodata: "",
};

// Location landing: camera groups as a card grid, plus an Apps group for
// Cluster status when the location advertises one. Each card carries a
// thumbnail of the camera's latest frame (a placeholder when there is none) and
// a live/stale/offline/no-data status; offline cameras aren't navigable. Ported
// from the RubinTV Design System location view (ui_kits/rubintv).
//
// On a deployment with a single location (summit, base, tucson) this page is
// where the app opens — Home redirects straight to it — so it carries the
// brand band the launcher otherwise would, above the camera groups.
//
// The cards are kept current by asking again, not over the socket: the page
// covers every camera of the location and the live topics are per camera. The
// answer is read from the server's index in memory, so a request a minute
// costs little, and a browser tab that is hidden makes none.
const REFRESH_MS = 60_000;

export function Location() {
  const { location = "" } = useParams();
  const { data, isPending } = useQuery({
    queryKey: queryKeys.location(location),
    queryFn: () => api.location(location),
    // Fetched again on coming back to the page from a camera, and while the
    // page stays open: left up as an overview it would otherwise show the
    // labels and frames of the moment it was loaded.
    staleTime: STALE.locationCards,
    refetchInterval: REFRESH_MS,
  });
  // "live" is a comparison with the live day, which moves on at noon UTC
  // whether or not the cameras' data has: the hook follows it, so the labels
  // turn at the rollover instead of at the next change in the data.
  const liveDay = useLiveDay();
  usePageTitle(data?.title ?? location);
  // Already fetched by the shell and the route guard, so this reads the cache.
  const { data: locations } = useQuery({
    queryKey: queryKeys.locations(),
    queryFn: api.locations,
    staleTime: STALE.config,
  });
  // The band is the first child of the <section> in all three states below.
  // Anywhere else in one of them and React would remount it as the cameras
  // arrive, cutting the logo's intro off part-way.
  const hero = locations?.length === 1 ? <BrandHero /> : null;

  if (isPending)
    return (
      <section>
        {hero}
        <p className="skeleton">Loading…</p>
      </section>
    );
  // Only when there is nothing to show: a refresh that fails leaves the cards
  // as they were, and the next one tries again.
  if (!data)
    return (
      <section>
        {hero}
        <p role="alert">Could not load location.</p>
      </section>
    );

  return (
    <section>
      {hero}
      {data.camera_groups.map((group) => (
        <div key={group.label} className="cam-group">
          <div className="cam-group-h">{group.label}</div>
          <div className="cam-grid">
            {group.cameras.map((cam) => {
              const state = cameraDataState(cam.online, cam.latest_date, liveDay);
              const offline = state === "offline";
              const statusLabel = STATUS_LABEL[state] ?? "—";
              const statusClass = STATUS_CLASS[state] ?? "";
              const body = (
                <>
                  <div className="cam-thumb">
                    <CamThumb
                      src={api.primaryImageUrl(cam.primary_image)}
                      offline={offline}
                    />
                  </div>
                  <div className="cam-card-body">
                    <span className="cam-card-name">{cam.title}</span>
                    <span
                      className={`cam-card-status ${statusClass}`}
                      title={DOT_TITLE[state]}
                    >
                      {statusLabel}
                    </span>
                  </div>
                </>
              );
              // Offline cameras aren't navigable (no live page yet).
              return offline ? (
                <div key={cam.name} className="cam-card off">
                  {body}
                </div>
              ) : (
                <Link
                  key={cam.name}
                  className="cam-card"
                  to={`/${location}/${cam.name}`}
                >
                  {body}
                </Link>
              );
            })}
          </div>
        </div>
      ))}

      {data.has_cluster_status && (
        <div className="cam-group">
          <div className="cam-group-h">Apps</div>
          <div className="cam-grid">
            <Link className="cam-card cam-card--plain" to="/detectors">
              {/* No status label: this page doesn't know the state of the
                  cluster's Redis, and the card is only the way to the page
                  that does. */}
              <div className="cam-card-body">
                <span className="cam-card-name">Cluster status</span>
              </div>
            </Link>
          </div>
        </div>
      )}
    </section>
  );
}
