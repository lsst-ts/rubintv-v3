// Typed fetch client. All calls go to same-origin {BASE}/api (Vite proxies to
// FastAPI in dev). Types come from the OpenAPI-generated schema.

import { BASE } from "./basePath";
import type {
  AdminActionOut,
  AdminMenusOut,
  AdminStatusOut,
  CacheUsageResponse,
  CalendarOut,
  CameraOut,
  ControlsOut,
  DatePayload,
  GuideBlocksOut,
  GuideConfigOut,
  LocationOut,
  LocationSummary,
  MetadataChanges,
  NightReportOut,
  ProgramNamesOut,
  StatusResponse,
} from "./types";

export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

// `signal` is the query's own (TanStack Query hands one to each query
// function): given it, a request whose page has gone, or which a newer one
// has replaced, stops downloading instead of running to its end unread.
async function getJson<T>(path: string, signal?: AbortSignal): Promise<T> {
  const resp = await fetch(`${BASE}/api${path}`, {
    headers: { Accept: "application/json" },
    signal,
  });
  if (!resp.ok) {
    throw new ApiError(resp.status, `GET ${path} -> ${resp.status}`);
  }
  return (await resp.json()) as T;
}

async function postJson<T>(path: string, body?: unknown): Promise<T> {
  const resp = await fetch(`${BASE}/api${path}`, {
    method: "POST",
    headers: { Accept: "application/json", "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!resp.ok) {
    // Surface the server detail so admin actions can show why they failed
    // (e.g. 503 "redis is not configured", 403 admin gate).
    let detail = `${resp.status}`;
    try {
      const data = (await resp.json()) as { detail?: string };
      if (data.detail) detail = data.detail;
    } catch {
      // non-JSON body; keep the status code
    }
    throw new ApiError(resp.status, `POST ${path} -> ${detail}`);
  }
  return (await resp.json()) as T;
}

const enc = encodeURIComponent;

export const api = {
  locations: () => getJson<LocationSummary[]>("/locations"),

  // Deployment bootstrap: the site the backend pod runs under
  // (RAPID_ANALYSIS_LOCATION — "summit", "usdf-k8s", "local"…). Distinct from
  // the viewed location; drives the header's non-prod notice (the processing
  // banner goes by the viewed location, see lib/links).
  config: () => getJson<{ site: string }>("/config"),

  // Mounted sub-app paths (e.g. "/rubintv/ddv"), reported by the backend so the
  // nav/Home can link whatever is actually available on this deployment.
  subapps: () => getJson<{ mounted: string[] }>("/subapps"),

  status: () => getJson<StatusResponse>("/health/status"),
  // Disk cache locations, sizes and troubles. It asks the cache volume (the
  // sizes are re-measured every few minutes), so the Status page alone
  // fetches it.
  cacheUsage: () => getJson<CacheUsageResponse>("/health/cache"),

  // Observing-block guide (ConsDB-backed).
  guideConfig: () => getJson<GuideConfigOut>("/guide"),
  guideBlocks: (instrument: string) =>
    getJson<GuideBlocksOut>(`/guide/${enc(instrument)}/blocks`),
  guidePrograms: () => getJson<ProgramNamesOut>("/guide/programs"),

  // Each reader that takes arguments also takes the query's abort signal, as
  // an optional last one (see getJson). Those that take none don't: several
  // are handed to useQuery as they are (`queryFn: api.locations`), which
  // calls them with its context object.
  location: (loc: string, signal?: AbortSignal) =>
    getJson<LocationOut>(`/locations/${enc(loc)}`, signal),

  camera: (loc: string, cam: string, signal?: AbortSignal) =>
    getJson<CameraOut>(`/locations/${enc(loc)}/cameras/${enc(cam)}`, signal),

  calendar: (loc: string, cam: string, signal?: AbortSignal) =>
    getJson<CalendarOut>(
      `/locations/${enc(loc)}/cameras/${enc(cam)}/calendar`,
      signal,
    ),

  datePayload: (
    loc: string,
    cam: string,
    date: string,
    signal?: AbortSignal,
  ) =>
    getJson<DatePayload>(
      `/locations/${enc(loc)}/cameras/${enc(cam)}/dates/${enc(date)}`,
      signal,
    ),

  // A date's metadata, as what changed since the version (`since`, an ETag)
  // the page holds; the whole document when it holds none. The grid renders
  // without this (from datePayload) and its cells fill when it lands.
  metadataChanges: (
    loc: string,
    cam: string,
    date: string,
    since: string | null,
    signal?: AbortSignal,
  ) =>
    getJson<MetadataChanges>(
      `/locations/${enc(loc)}/cameras/${enc(cam)}/metadata/${enc(date)}/changes` +
        (since === null ? "" : `?since=${enc(since)}`),
      signal,
    ),

  nightReport: (
    loc: string,
    cam: string,
    date: string,
    signal?: AbortSignal,
  ) =>
    getJson<NightReportOut>(
      `/locations/${enc(loc)}/cameras/${enc(cam)}/nightly-summary/${enc(date)}`,
      signal,
    ),

  // Site-wide control readback and admin menus. These are deployment-wide
  // (their config is not nested under a location).
  siteControls: () => getJson<ControlsOut>("/admin/controls"),

  adminMenus: () => getJson<AdminMenusOut>("/admin/menus"),

  // Admin panel: header info + write actions. The control writes go to Redis
  // (plain SET); the readback returns asynchronously over the admin WS topic.
  adminStatus: () => getJson<AdminStatusOut>("/admin/status"),

  setControl: (key: string, value: string) =>
    postJson<AdminActionOut>("/admin/controls/set", { key, value }),

  setWitnessDetector: (value: string) =>
    postJson<AdminActionOut>("/admin/witness-detector", { key: "", value }),

  resetHeadNode: () => postJson<AdminActionOut>("/admin/reset-head-node"),

  flushHistorical: () => postJson<AdminActionOut>("/admin/flush-historical"),

  flushRedis: () => postJson<AdminActionOut>("/admin/flush-redis"),

  restartWorkers: (setName: string) =>
    postJson<AdminActionOut>(`/detectors/${enc(setName)}/restart`),

  // Build a proxied media URL for a channel artifact.
  mediaUrl: (
    loc: string,
    cam: string,
    channel: string,
    date: string,
    seq: string,
    filename: string,
  ) =>
    `${BASE}/api/locations/${enc(loc)}/cameras/${enc(cam)}/channels/${enc(channel)}/` +
    `${enc(date)}/${enc(seq)}/${enc(filename)}`,

  // Turn a server-supplied primary-image path (CameraSummary.primary_image,
  // already `/locations/.../image.ext` relative to the API root) into a
  // fetchable URL by prefixing the app base + `/api`. Null passes through so a
  // camera with no indexed frame keeps its placeholder thumbnail.
  primaryImageUrl: (path: string | null | undefined): string | null =>
    path ? `${BASE}/api${path}` : null,

  // The preview-sized JPEG of the frame at `src` (a mediaUrl or a
  // primaryImageUrl): the same URL with `thumb/` before the filename. The
  // server shrinks a frame on request and keeps each channel's newest in
  // memory; one it can't
  // shrink redirects to the full frame, and a movie has no thumbnail (404).
  thumbUrl: (src: string): string => src.replace(/\/([^/]*)$/, "/thumb/$1"),

  // Build a proxied URL for a Nightly Summary plot. The plot key is fully known
  // ({camera}/{date}/night_report/{group}/{filename}), so the dedicated route
  // GETs it directly rather than resolving by prefix listing. `version` is
  // the plot's from the report: the producer redraws tonight's plots under
  // the same keys after every exposure, and the browser keeps a URL for an
  // hour, so the version goes in the URL (the server ignores it) to make a
  // redrawn plot a new one.
  nightReportPlotUrl: (
    loc: string,
    cam: string,
    date: string,
    group: string,
    filename: string,
    version?: string | null,
  ) =>
    `${BASE}/api/locations/${enc(loc)}/cameras/${enc(cam)}/nightly-summary/` +
    `${enc(date)}/plot/${enc(group)}/${enc(filename)}` +
    (version ? `?v=${enc(version)}` : ""),

  // Build a proxied media URL for a per-day artifact. Per-day objects live at
  // `{camera}/{date}/{channel}/{seq}/{filename}.{ext}`, where seq is a word
  // sentinel like "final". The proxy tries the conventional key for this
  // extension and lists the prefix if that misses, so only the extension here
  // matters: the server names the download itself, from camera, channel, date
  // and seq.
  perDayMediaUrl: (
    loc: string,
    cam: string,
    channel: string,
    date: string,
    seq: string,
    ext: string,
  ): string => api.mediaUrl(loc, cam, channel, date, seq, `${channel}.${ext}`),
};
