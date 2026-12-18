// Fill the Python-style format templates used by per-row links in the camera
// table: image_viewer_link, quicklook_viewer_link, and copy_row_template.
//
// Templates carry placeholders the old app resolved client-side:
//   {dayObs}                  the date as an 8-digit YYYYMMDD integer
//   {seqNum:0N}               the seq, zero-padded to N digits (file names)
//   {seqNum}                  the seq as a plain integer (code: a padded
//                             000123 is a syntax error in Python 3)
//   {controller[:default=X]}  the row's "controller" metadata value, else X
//   {siteLoc}                 the deployment site's domain (summit→cp, base→ls)
//   {dev}                     "-dev" on a dev/local instance, else ""
// Per-row values (dayObs, seqNum, controller) vary by row; the site/dev ones
// are fixed for the running instance. Unknown site locations and the absent
// {dev} both resolve to "" — matching the original, which left those URLs
// best-effort rather than dropping the link.

import { DEPLOYMENT, type Deployment } from "./deployment";

export interface LinkContext {
  siteLocation?: string;
  controller?: string;
  isDevInstance?: boolean;
}

// summit/base are the only sites the original mapped to a domain; anything
// else (incl. the *-usdf and test locations) yields "".
const SITE_LOC_TO_DOMAIN: Record<string, string> = {
  summit: "cp",
  base: "ls",
};

// The image viewer (ccs.lsst.org / lsstcam-mcm.{siteLoc}.lsst.org) lives on the
// observatory's internal networks, so its links only resolve at the summit and
// the base. Elsewhere — the USDF sites, Tucson, test — the link would be dead,
// so the column is dropped rather than rendered broken. The same two sites are
// the only ones {siteLoc} maps to a domain.
export function hasImageViewer(siteLocation: string): boolean {
  return siteLocation in SITE_LOC_TO_DOMAIN;
}

export function fillTemplate(
  template: string,
  date: string,
  seqNum: number | string,
  { siteLocation = "", controller = "", isDevInstance = false }: LinkContext = {},
): string {
  const dayObs = String(date).replace(/-/g, "");
  const seq = String(seqNum);
  return template
    .replace(/\{dev\}/g, isDevInstance ? "-dev" : "")
    .replace(/\{siteLoc\}/g, SITE_LOC_TO_DOMAIN[siteLocation] ?? "")
    .replace(
      /\{controller(?::default=(\w+))?\}/g,
      (_m, def) => controller || def || "",
    )
    .replace(/\{dayObs\}/g, dayObs)
    .replace(/\{seqNum(?::0?(\d+))?\}/g, (_m, width) =>
      seq.padStart(Number(width ?? 0), "0"),
    );
}

// A dev instance is any non-production one: a deployment declared dev
// (RUBINTV_INSTANCE_ENV) or the local dev server. It picks the -dev variants
// of the {dev} link templates.
export function isDevInstance(): boolean {
  return instanceEnv() !== "prod";
}

// The environment the header's warning strip calls out. Non-prod shapes are
// distinguished so the strip can label what it is:
//   localhost — the local dev server
//   dev       — a deployment declared dev (RUBINTV_INSTANCE_ENV)
//   ci        — the GitHub-Actions site ("gha")
//   test      — the integration-test site
//   prod      — a real deployment; no strip
export type InstanceEnv = "localhost" | "dev" | "ci" | "test" | "prod";

// Backend sites (RAPID_ANALYSIS_LOCATION) that are not production. Native prod sites
// (summit, usdf-k8s, base, tucson) are absent, so they map to "prod".
const NON_PROD_SITES: Record<string, InstanceEnv> = {
  local: "localhost",
  gha: "ci",
  test: "test",
};

// Resolve the environment from the backend site, then the declared instance
// env. The site is authoritative for the non-deployment shapes (local/gha/
// test), but every real deployment's site is prod-shaped (summit dev runs
// "summit"), so dev vs prod is whatever the deployment declares — not a guess
// from the URL. The one URL check left catches the local dev server before
// /api/config resolves (`site` is undefined until then), since Vite serves
// its index.html without a deployment block.
export function instanceEnv(
  site?: string,
  deployment: Deployment = DEPLOYMENT,
): InstanceEnv {
  if (site && site in NON_PROD_SITES) return NON_PROD_SITES[site];
  if (deployment.env === "dev") return "dev";
  if (typeof window !== "undefined" && window.location.hostname === "localhost")
    return "localhost";
  return "prod";
}

// The processing-mode banner shown in the header on the LSSTCam cameras
// (lsstcam / lsstcam_aos). Text is driven by the location being viewed: `usdf`
// runs nightly validation; `summit` and `summit-usdf` run live quicklook. Any other
// location — or any other camera — gets no banner (returns null).
const PROCESSING_BANNER_CAMERAS = new Set(["lsstcam", "lsstcam_aos"]);

const SITE_TO_PROCESSING_BANNER: Record<string, string> = {
  usdf: "USDF Nightly Validation Processing",
  summit: "Summit Quicklook Processing",
  "summit-usdf": "Summit Quicklook Processing",
};

export function processingBanner(
  location: string,
  camera: string,
): string | null {
  if (!PROCESSING_BANNER_CAMERAS.has(camera)) return null;
  return SITE_TO_PROCESSING_BANNER[location] ?? null;
}

// Where a "home" link leads. A site with one location has no launcher to
// show: Home sends the visitor straight on to that location's page (see
// views/Home), so the link names that page itself rather than go by way of
// the redirect. Until the locations are known it is the launcher's path,
// which gets there in the end either way.
export function homePath(locations: readonly { name: string }[]): string {
  return locations.length === 1 ? `/${locations[0].name}` : "/";
}

// An embedded view (?headerless=true, read by Layout) is drawn bare, without
// the app shell. A link or key press inside one must keep the parameter, or
// the page it leads to brings the whole shell into the embedding frame.
// `to` is an in-app path, with or without a query string.
export function keepHeaderless(to: string, params: URLSearchParams): string {
  if (params.get("headerless") !== "true") return to;
  return `${to}${to.includes("?") ? "&" : "?"}headerless=true`;
}
