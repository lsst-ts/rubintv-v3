import { useEffect, useRef } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link, useParams } from "react-router-dom";
import { api } from "../lib/api";
import { BASE } from "../lib/basePath";
import { STALE } from "../lib/queryClient";
import { fillTemplate, hasImageViewer, isDevInstance } from "../lib/links";
import { SEQ_COL, filtersToSeqFilter } from "../lib/filters";
import { usePageTitle } from "../lib/usePageTitle";
import { fmtGuideTime, guideIsBehind, useGuideConfig, useNow } from "../lib/useGuide";
import { renderGuide } from "../guide/timeline";
import type { GuideBlockDatum, GuideLink, GuideNight } from "../guide/timeline";
import type { GuideInstrumentOut } from "../lib/types";
import "../guide/guide.css";

// The observing-block guide: one row per observing day, every science
// program's run of exposures drawn as a block over twilight and moon
// overlays. The chart is the vendored RubinTV Guide timeline (guide/
// timeline.ts); this view fetches the blocks the backend groups from ConsDB
// and the program descriptions, and tells the timeline where a block's links
// should go: the observing day and seq range open this deployment's camera
// table, the external links are the camera's configured viewers. Every link
// opens in a new tab, outside the router, so the in-app ones carry the app's
// path prefix themselves.

const BLOCK_REFRESH_MS = 60_000;
const SWEEP_REFRESH_MS = 5_000;

// The viewers open a block's first exposure, on the block's first night,
// whichever night's part was clicked: seq numbers restart at each day_obs, so
// a later night's date with seq_num_0 would be some other exposure.
function linksFor(inst: GuideInstrumentOut, d: GuideBlockDatum): GuideLink[] {
  const ctx = { siteLocation: inst.location ?? "", isDevInstance: isDevInstance() };
  const day = d.day_obs != null ? String(d.day_obs) : (d.originalBlock ?? d).day;
  const out: GuideLink[] = [];
  if (inst.quicklook_viewer_link) {
    out.push({
      label: "Quick Look viewer",
      href: fillTemplate(inst.quicklook_viewer_link, day, d.seq_num_0, ctx),
    });
  }
  // The image viewer only resolves on the summit and base (BTS) internal
  // networks, so elsewhere the link is left out, as the camera table drops
  // its viewer column (see hasImageViewer).
  if (inst.image_viewer_link && hasImageViewer(inst.location ?? "")) {
    out.push({
      label: "FITS image viewer",
      href: fillTemplate(inst.image_viewer_link, day, d.seq_num_0, ctx),
    });
  }
  return out;
}

// The camera table for an observing day, as a full URL path.
function cameraDayHref(inst: GuideInstrumentOut, day: string): string | null {
  if (!inst.location || !inst.camera) return null;
  return `${BASE}/${inst.location}/${inst.camera}?date=${day}`;
}

// The camera table for one of the block's nights, filtered to its exposures
// on that night via the table's own ?seq_filter syntax. A block that
// straddles the day_obs rollover (seq numbers restart at 1) has a range, and
// so a link, for each of its nights.
function rangeHrefFor(inst: GuideInstrumentOut, night: GuideNight): string | null {
  const page = cameraDayHref(inst, night.day);
  if (!page) return null;
  const seqFilter = filtersToSeqFilter([
    { col: SEQ_COL, op: "between", value: `${night.seq_num_0},${night.seq_num_1}` },
  ]);
  return `${page}&seq_filter=${seqFilter}`;
}

export function Guide() {
  const { instrument: param } = useParams();
  const config = useGuideConfig();
  const instruments = config?.instruments ?? [];
  // No instrument in the URL means the first configured one.
  const inst = param
    ? instruments.find((i) => i.name === param)
    : instruments[0];
  const name = inst?.name;
  usePageTitle("Guide", inst && inst.name.toUpperCase());

  const blocks = useQuery({
    queryKey: ["guide", "blocks", name],
    queryFn: () => api.guideBlocks(name!),
    enabled: name !== undefined,
    // Poll briskly while the backend's first sweep is filling in, then at
    // the backend's own cadence once it is only tailing new exposures. A
    // sweep stopped by an error is not filling in: the backend tries again
    // at that same cadence, so asking sooner only repeats the answer.
    refetchInterval: (q) =>
      q.state.data?.loading && !q.state.data.error ? SWEEP_REFRESH_MS : BLOCK_REFRESH_MS,
  });
  const programs = useQuery({
    queryKey: ["guide", "programs"],
    queryFn: api.guidePrograms,
    staleTime: STALE.calendar,
  });

  const now = useNow(30_000);
  const rootRef = useRef<HTMLDivElement>(null);
  // react-query shares unchanged sub-objects between refetches, so `blockList`
  // keeps its identity while the blocks are the same and the chart (with its
  // selection and scroll position) is only rebuilt when a block changes.
  const blockList = blocks.data?.blocks;
  const names = programs.data?.names;
  const aliases = programs.data?.aliases;
  const dayStart = config?.day_start_utc_hour ?? 12;

  useEffect(() => {
    const root = rootRef.current;
    if (!root || !blockList || !inst) return;
    const handle = renderGuide(root, {
      blocks: blockList,
      names: names ?? {},
      aliases: aliases ?? {},
      dayStartUtcHour: dayStart,
      links: (d) => linksFor(inst, d),
      dayHref: (day) => cameraDayHref(inst, day),
      rangeHref: (_d, night) => rangeHrefFor(inst, night),
    });
    return () => handle.dispose();
  }, [blockList, names, aliases, inst, dayStart]);

  // Off because a setting can't be used: asked for, and not working, which
  // someone can put right. Not the same as never configured, below.
  if (config && !config.enabled && config.error) {
    return (
      <section className="guide-page">
        <h1>Observing guide</h1>
        <p className="guide-notice">
          The observing guide is switched off on this deployment, because one
          of its settings cannot be used:
        </p>
        <p className="guide-notice">
          <code>{config.error}</code>
        </p>
        <p className="guide-notice">
          It comes back once the setting is corrected and RubinTV is restarted.
        </p>
      </section>
    );
  }
  if (config && !config.enabled) {
    return (
      <section className="guide-page">
        <h1>Observing guide</h1>
        <p className="guide-notice">
          The observing guide is not configured on this deployment (no ConsDB
          endpoint).
        </p>
      </section>
    );
  }
  if (config && param && !inst) {
    return (
      <section className="guide-page">
        <h1>Observing guide</h1>
        <p className="guide-notice">
          No guide for instrument <code>{param}</code>.{" "}
          <Link to="/guide">Back to the guide</Link>.
        </p>
      </section>
    );
  }

  const status = blocks.data;
  // No error, yet ConsDB has not been read for some minutes: the backend has
  // gone quiet. Without this the page would go on saying "updated <the last
  // time anything changed>", as it does through a quiet afternoon.
  const behind =
    !!status && !status.loading && !status.error && guideIsBehind(status.checked_at, now);
  return (
    <section className="guide-page" ref={rootRef}>
      <header className="guide-header">
        <h1>Observing guide</h1>
        {instruments.length > 1 && (
          <nav className="guide-instruments" aria-label="Instrument">
            {instruments.map((i) => (
              <Link
                key={i.name}
                to={`/guide/${i.name}`}
                className={
                  "guide-instrument" + (i.name === name ? " guide-instrument--active" : "")
                }
                aria-current={i.name === name ? "page" : undefined}
              >
                {i.name.toUpperCase()}
              </Link>
            ))}
          </nav>
        )}
        <div className="guide-status" role="status">
          {blocks.isError && <span className="guide-pill guide-pill--bad">Guide unavailable</span>}
          {status?.loading && !status.error && (
            <span className="guide-pill guide-pill--busy">
              Sweeping ConsDB… {status.exposures.toLocaleString()} exposures so far
            </span>
          )}
          {/* An error during the first sweep is shown too, and in words: a
              wrong token or URL would otherwise read as a sweep that is
              only slow, at "0 exposures so far", for as long as it lasted. */}
          {status?.loading && status.error && (
            <span className="guide-pill guide-pill--warn" title={status.error}>
              Sweep stalled at {status.exposures.toLocaleString()} exposures, retrying —{" "}
              <span className="guide-pill-detail">{status.error}</span>
            </span>
          )}
          {/* Any failed read, not only an unreachable ConsDB, so the reason
              is given in the backend's words. */}
          {status && !status.loading && status.error && (
            <span className="guide-pill guide-pill--warn" title={status.error}>
              Showing last known blocks —{" "}
              <span className="guide-pill-detail">{status.error}</span>
            </span>
          )}
          {behind && (
            <span className="guide-pill guide-pill--warn">
              Showing last known blocks — ConsDB not read since{" "}
              {fmtGuideTime(status.checked_at)}
            </span>
          )}
          {status && !status.loading && !status.error && !behind && (
            <span className="guide-pill">
              {status.blocks.length.toLocaleString()} blocks · updated{" "}
              {fmtGuideTime(status.updated_at) || "never"}
            </span>
          )}
        </div>
      </header>
      <div className="guide-main">
        <div className="guide-chart-container">
          <div className="guide-chart" />
        </div>
        <aside className="guide-info-container">
          <div className="guide-search-container">
            <input
              type="text"
              className="guide-search-input"
              placeholder="Search programs… (press / or Ctrl+F)"
              autoComplete="off"
              aria-label="Search programs"
            />
            <div className="guide-search-results" style={{ display: "none" }} />
          </div>
          <div className="guide-info-panel empty">
            <h3 className="guide-panel-title">Selection Info</h3>
            <div className="guide-panel-content" />
          </div>
        </aside>
      </div>
      <div className="guide-floating-axis">
        <svg className="guide-floating-axis-svg" />
      </div>
    </section>
  );
}
