import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import {
  Link,
  Navigate,
  useNavigationType,
  useParams,
  useSearchParams,
} from "react-router-dom";
import { api, ApiError } from "../lib/api";
import { queryKeys } from "../lib/liveQuery";
import { STALE, staleTimeForDate } from "../lib/queryClient";
import { useLive, useLiveTopic } from "../lib/LiveContext";
import { useMetadata } from "../lib/useMetadata";
import { useColumnPrefs } from "../lib/columns";
import { useDensity } from "../lib/prefs";
import { useDismiss } from "../lib/useDismiss";
import { useColumnPickerWidth } from "../lib/useColumnPickerWidth";
import { hasImageViewer, isDevInstance } from "../lib/links";
import { usePageTitle } from "../lib/usePageTitle";
import { tabsForCamera } from "../lib/useShellNav";
import { getCameraTabPref, noteCameraTabShown } from "../lib/cameraTabPref";
import { DownloadMetadata } from "../components/DownloadMetadata";
import {
  ColumnsIcon,
  ChevronDownIcon,
  ResizeGripIcon,
  JumpToTopIcon,
  JumpToBottomIcon,
} from "../components/Icons";
import { FilterControl, FilterBar } from "../components/FilterControl";
import { ColumnOrderList } from "../components/ColumnOrderList";
import { ScrollingTitle } from "../components/ScrollingTitle";
import { LiveClocks } from "../components/LiveClocks";
import { DisconnectedMark } from "../components/ConnectionStatus";
import {
  matchRow,
  SEQ_COL,
  seqFilterToFilters,
  filtersToSeqFilter,
  isFilterable,
  type Filter,
} from "../lib/filters";
import {
  sortSeqNums,
  nextSort,
  sortColForKey,
  type SortState,
} from "../lib/sort";
import { AllSky } from "./AllSky";
import {
  CameraDataTable,
  type ScrollEdges,
  type TableScroll,
} from "./CameraDataTable";

// Why a date's rows (or, with no date in the URL, the camera's list of dates)
// couldn't be fetched, for the notice that stands where
// the table would. With the tab's live connection down the reason is the
// server, and the fetch is made again when the connection returns (the
// provider refetches everything then). This goes by the socket itself, not
// the header's `disconnected`, which waits out a grace: the request has
// already failed, and for those seconds the advice below would be wrong.
// Otherwise the request failed with the tab still in touch, and nothing
// will retry it.
function loadFailure(what: string, error: Error, connectionDown: boolean): string {
  if (connectionDown) {
    return `Can't load ${what}: the server is unreachable. It will load when the connection is back.`;
  }
  const why =
    error instanceof ApiError
      ? `the server answered with an error (HTTP ${error.status})`
      : "the server didn't answer";
  return `Can't load ${what}: ${why}. Reload the page to try again.`;
}

// The main camera view: toolbar, per-seq-num table with channel columns
// and metadata columns, per-day artifacts (the date is picked in the shell's
// topbar, see Layout). Subscribes to the camera topic so
// new rows appear live (today) without a reload. The Nightly Summary is
// reached from the shell's tab, shown on the nights that have one.
export function CameraTable() {
  const { location = "", camera = "" } = useParams();
  const [params, setParams] = useSearchParams();

  // Whether to hand this visit to the Channels tab (see the redirect below),
  // settled once on arriving at a camera and kept for the visit. Asked again
  // on each render it would follow whatever came later: the table's own URL
  // rewrites (the seq filter's, on mount) count as navigations too.
  const arrivedBy = useNavigationType();
  const arrival = useRef({ at: "", byHistory: false, wantsChannels: false });
  if (arrival.current.at !== `${location}/${camera}`) {
    const byHistory = arrivedBy === "POP";
    arrival.current = {
      at: `${location}/${camera}`,
      byHistory,
      wantsChannels:
        !byHistory && getCameraTabPref() === "channels" && !params.toString(),
    };
  }

  const { data: cameraInfo, isPending: cameraPending } = useQuery({
    queryKey: queryKeys.camera(location, camera),
    queryFn: ({ signal }) => api.camera(location, camera, signal),
    staleTime: STALE.config,
  });

  const {
    data: calendar,
    isPending: calendarPending,
    error: calendarError,
  } = useQuery({
    queryKey: queryKeys.calendar(location, camera),
    queryFn: ({ signal }) => api.calendar(location, camera, signal),
    staleTime: STALE.calendar,
  });

  // Default to the most recent date with data.
  const date = params.get("date") ?? calendar?.dates[0] ?? "";

  // Live-view cameras delegate to <AllSky> below, which sets its own title;
  // skip ours so we don't briefly flash a table title before that mounts.
  usePageTitle(
    !cameraInfo?.live_view && (cameraInfo?.title ?? camera),
    !cameraInfo?.live_view && date,
  );

  // Back, Forward or a page load brought this tab to the Table, so the Table
  // is its choice now: the next camera opened from here lands on its Table
  // too. A live-view camera's page is not a Table (see the hand-off to
  // <AllSky> below).
  const isTable = cameraInfo !== undefined && !cameraInfo.live_view;
  useEffect(() => {
    if (arrival.current.byHistory && isTable) noteCameraTabShown("table");
  }, [location, camera, isTable]);

  // Live updates for this camera (drives table, metadata and calendar
  // refetches).
  useLiveTopic({ topic: "camera", location, camera });

  // Loaded apart from the date payload, so the grid never waits on it; see
  // useMetadata.
  const {
    metadata,
    loaded: metaLoaded,
    loading: metaLoading,
    failed: metaFailed,
  } = useMetadata(location, camera, date);

  const {
    data: payload,
    isPending,
    error: payloadError,
  } = useQuery({
    queryKey: queryKeys.datePayload(location, camera, date),
    queryFn: ({ signal }) => api.datePayload(location, camera, date, signal),
    enabled: date !== "",
    staleTime: date ? staleTimeForDate(new Date(date)) : 0,
  });
  const { status: liveStatus } = useLive();


  // Guard `channels` like the rest of the shell (useShellNav, columns): the
  // OpenAPI type says it's always an array, but a fetch stub or a backend
  // mid-deploy can return a camera object without it, and a bare `.filter`
  // would crash the whole view rather than degrade to "no channels".
  const liveChannels = useMemo(
    () =>
      (Array.isArray(cameraInfo?.channels) ? cameraInfo.channels : []).filter(
        (c) => !c.per_day,
      ),
    [cameraInfo],
  );
  const channelColour = useMemo(() => {
    const m: Record<string, string> = {};
    for (const c of liveChannels) m[c.name] = c.colour ?? "var(--accent)";
    return m;
  }, [liveChannels]);

  // Row density (compact / regular): a per-browser preference, picked in the
  // NavMenu.
  const [density] = useDensity();

  const [colsOpen, setColsOpen] = useState(false);
  const [colsQuery, setColsQuery] = useState("");
  // Which picker view is showing: "select" (show/hide catalogue) or "reorder"
  // (drag list). Split so a camera with many chosen columns isn't a wall of
  // both at once. Persisted per browser so the picker reopens where you left
  // it.
  const [colsMode, setColsMode] = useState<"select" | "reorder">(() => {
    try {
      const m = localStorage.getItem("rubintv.colsMode");
      if (m === "select" || m === "reorder") return m;
    } catch {
      // ignore
    }
    return "select";
  });
  const pickColsMode = (m: "select" | "reorder") => {
    try {
      localStorage.setItem("rubintv.colsMode", m);
    } catch {
      // ignore
    }
    setColsMode(m);
  };
  // Dismiss the column picker on an outside click or Escape.
  const colsRef = useRef<HTMLDivElement | null>(null);
  useDismiss(colsOpen, colsRef, () => setColsOpen(false));

  // The jump-to-top/bottom buttons: they drive the table through its handle,
  // and each is disabled at the end the table reports it's at.
  const tableRef = useRef<TableScroll>(null);
  const [edges, setEdges] = useState<ScrollEdges>({
    atTop: true,
    atBottom: true,
  });

  // Per-row action links/buttons, driven by per-camera config. Each is shown
  // only when its template is configured. {dev} and {siteLoc} are fixed for the
  // running instance; {dayObs}/{seqNum}/{controller} vary per row and are
  // filled per row in CameraDataTable (see Row).
  // The image viewer only resolves on the summit/base internal networks, so the
  // column is dropped at every other location even when the camera config
  // carries a template (see hasImageViewer).
  const viewerTmpl = hasImageViewer(location)
    ? (cameraInfo?.image_viewer_link ?? null)
    : null;
  const quicklookTmpl = cameraInfo?.quicklook_viewer_link ?? null;
  const copyRowTmpl = cameraInfo?.copy_row_template ?? null;
  const dev = isDevInstance();
  // siteLocation keys the {siteLoc}→domain map; only summit/base resolve to a
  // domain. The URL's location segment is that key. Stable identity so it
  // doesn't defeat the memoized data table.
  const linkCtx = useCallback(
    (controller?: unknown) => ({
      siteLocation: location,
      controller: typeof controller === "string" ? controller : undefined,
      isDevInstance: dev,
    }),
    [location, dev],
  );
  // Columns are the union of the configured columns (which give the order;
  // the config's descriptions aren't shown) and every key actually present in the metadata —
  // metadata.json routinely carries far more fields than the config names,
  // and the old app surfaced all of them. Configured columns come first (in
  // config order); data-only keys follow, sorted case-insensitively. Keys
  // beginning with "_" (per-cell indicators) or "@" (empty-channel
  // replacement strings) are not columns — they decorate other cells.
  // The configured columns (metadata_columns) are the default-visible set.
  const defaultColumns = useMemo(
    () =>
      Object.keys(cameraInfo?.metadata_columns ?? {}).filter(
        (name) => name[0] !== "_" && name[0] !== "@",
      ),
    [cameraInfo],
  );
  const metaColumns = useMemo(() => {
    const configured = Object.keys(cameraInfo?.metadata_columns ?? {});
    const seen = new Set(configured);
    const extra: string[] = [];
    for (const row of Object.values(metadata)) {
      for (const key of Object.keys(row)) {
        if (!seen.has(key)) {
          seen.add(key);
          extra.push(key);
        }
      }
    }
    extra.sort((a, b) => a.toLowerCase().localeCompare(b.toLowerCase()));
    return [...configured, ...extra].filter(
      (name) => name[0] !== "_" && name[0] !== "@",
    );
  }, [cameraInfo, metadata]);
  const { visible, hidden, locked, toggle, reorder, showAll, hideAll, reset } =
    useColumnPrefs(
      location,
      camera,
      metaColumns,
      defaultColumns,
      cameraInfo?.locked_columns,
    );

  // All active filters live here, including any on the synthetic Seq.No column.
  // A Seq.No filter is shareable via a single catch-all ?seq_filter param that
  // carries every operator (range, =, >, <, between, in, …) — scoped to Seq.No
  // so it doesn't imply arbitrary columns are URL-passable. It *seeds* the
  // filters on load and is *mirrored* from them on change. Metadata-column
  // filters stay local + ephemeral (reset on date/camera change).
  const [filters, setFilters] = useState<Filter[]>(() =>
    seqFilterToFilters(params.get("seq_filter")),
  );
  // Active column sort, or null for the default order (Seq.No descending). Like
  // metadata filters this is local + ephemeral — reset on date/camera change,
  // since a column sorted on one day may not even exist on another.
  const [sort, setSort] = useState<SortState | null>(null);
  // Toggle the sort for a column-model key (cycles desc → asc → default).
  const onSort = useCallback((key: string) => {
    const col = sortColForKey(key);
    if (col) setSort((s) => nextSort(s, col));
  }, []);
  // Reset to the URL-seeded Seq.No filter whenever the view (camera/date) changes.
  useEffect(() => {
    setFilters(seqFilterToFilters(params.get("seq_filter")));
    setSort(null);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [location, camera, date]);

  // Columns offered in the filter popover: the metadata columns plus the
  // synthetic Seq.No. Seq.No goes last so the popover defaults to a metadata
  // column (the common case) while a seq-range filter is still selectable.
  // Columns holding structured (object) values can't be filtered, so they're
  // left out.
  const filterColumns = useMemo(
    () => [...metaColumns.filter((c) => isFilterable(metadata, c)), SEQ_COL],
    [metaColumns, metadata],
  );

  // Keep ?seq_filter in sync with the current Seq.No clauses so the filter stays
  // shareable.
  const seqFilter = useMemo(() => filtersToSeqFilter(filters), [filters]);
  useEffect(() => {
    setParams(
      (prev) => {
        const p = new URLSearchParams(prev);
        if (seqFilter) p.set("seq_filter", seqFilter);
        else p.delete("seq_filter");
        return p;
      },
      { replace: true },
    );
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [seqFilter]);

  // Picker rows filtered by the search box (substring, case-insensitive).
  const colsMatches = useMemo(() => {
    const q = colsQuery.trim().toLowerCase();
    return q
      ? metaColumns.filter((c) => c.toLowerCase().includes(q))
      : metaColumns;
  }, [colsQuery, metaColumns]);
  // The picker's corner resize grips, and how wide they may drag it.
  const colsPopRef = useRef<HTMLDivElement | null>(null);
  const startColsResize = useColumnPickerWidth(
    colsPopRef,
    colsOpen,
    metaColumns,
    colsMode === "select" && colsMatches.length > 0,
  );

  // The visible columns the user can reorder (drag list): the shown metadata
  // columns minus locked ones, which are fixed and never move. This mirrors the
  // table's metadata-column order; dragging within it re-sequences the table.
  const reorderable = useMemo(
    () => visible.filter((c) => !locked.has(c)),
    [visible, locked],
  );

  // Union of seq_nums across channels and metadata, descending (newest
  // first). Including metadata keys means a row appears with whichever of
  // its metadata and its channel payload lands first.
  const allSeqNums = useMemo(() => {
    const s = new Set<number>();
    for (const seqs of Object.values(payload?.channels ?? {})) {
      for (const n of seqs) if (typeof n === "number") s.add(n);
    }
    for (const key of Object.keys(metadata)) {
      const n = Number(key);
      if (Number.isInteger(n)) s.add(n);
    }
    return [...s].sort((a, b) => b - a);
  }, [payload, metadata]);

  // Rows surviving the active filters, then ordered by the active column sort
  // (default: the newest-first order allSeqNums already carries).
  const seqNums = useMemo(() => {
    const filtered =
      filters.length === 0
        ? allSeqNums
        : allSeqNums.filter((n) => matchRow(n, metadata[String(n)], filters));
    return sortSeqNums(filtered, metadata, sort);
  }, [allSeqNums, filters, metadata, sort]);

  // Header clocks: the time-since clock shows only on the newest date with
  // data, for cameras that have one configured, computed from the newest
  // exposure's "Date begin" timestamp. Newest, not live (see lib/liveDay): the
  // time since the last image is as true, and as wanted, in the hours after
  // noon UTC when the newest date is still the night before.
  const isNewestDate = date !== "" && date === calendar?.dates[0];
  const sinceLabel =
    isNewestDate && cameraInfo?.time_since_clock
      ? cameraInfo.time_since_clock.label
      : null;
  // The newest exposure that has a "Date begin": an image often lands before
  // its metadata row, and for those seconds the clock goes on counting from
  // the exposure before rather than going blank.
  const lastImageTime = useMemo(() => {
    for (const seq of allSeqNums) {
      const v = metadata[String(seq)]?.["Date begin"];
      if (v != null && v !== "") return String(v);
    }
    return null;
  }, [allSeqNums, metadata]);

  // The full ordered column model: sticky seq, channel chips, per-row action
  // columns (only those configured), then the visible metadata columns. The
  // angled-header overlay draws a label for each channel and metadata column;
  // seq keeps its label in its <th>, and the action columns have none.
  const columns = useMemo(() => {
    const cols: { key: string; label: string }[] = [
      { key: "seq", label: "Seq.No" },
      // Column key is the channel's ref name (cells index by it); the header
      // label is its human title.
      ...liveChannels.map((c) => ({ key: `ch:${c.name}`, label: c.title })),
    ];
    // Per-row action columns carry no header label.
    if (viewerTmpl) cols.push({ key: "viewer", label: "" });
    if (quicklookTmpl) cols.push({ key: "quicklook", label: "" });
    if (copyRowTmpl) cols.push({ key: "copy", label: "" });
    for (const c of visible) cols.push({ key: `meta:${c}`, label: c });
    return cols;
  }, [liveChannels, viewerTmpl, quicklookTmpl, copyRowTmpl, visible]);

  // Live-view cameras (e.g. All Sky) show a single latest-image/latest-movie
  // panel instead of a per-seq-num table. Delegate once the config has loaded.
  // Placed after all hooks above so the rules-of-hooks order is unconditional.
  if (cameraInfo?.live_view) {
    return <AllSky />;
  }

  // Honour the user's remembered tab choice: if they were last on Channels,
  // open a newly-visited camera on its Channels tab too (the tab is otherwise
  // URL-derived, so the base route always lands on Table). Only from the bare
  // base route — never a deep link that already carries a seq filter or other
  // params the redirect would drop. And only on a link followed into the
  // camera: a page load, a reload, or Back and Forward ("POP") asked for this
  // URL as it stands, and Back from Channels has to be able to reach the Table.
  if (arrival.current.wantsChannels) {
    // Hold the table render until the config resolves rather than flashing it
    // and then navigating away: only the config tells us whether this camera
    // actually offers a Channels tab to redirect to.
    if (cameraPending) return null;
    if (tabsForCamera(cameraInfo).some((t) => t.id === "channels")) {
      return <Navigate to={`/${location}/${camera}/channels`} replace />;
    }
  }

  // The empty states below draw no table (see the render's tail).
  const noTable = date === "" || seqNums.length === 0;

  return (
    <section className="cam-table">
      {/* Toolbar: columns, filter, download · clocks, jumps.
          The date picker + prev/next steppers now live in the shell topbar
          (see Layout), so the selected date persists across the Table /
          Channels / single-channel tabs rather than resetting to the newest
          day on every tab switch. Row density is set in the NavMenu. */}
      <div className="cam-toolbar">
        <div className="cols-cluster" ref={colsRef}>
          <button
            type="button"
            className="tb-btn"
            aria-expanded={colsOpen}
            onClick={() => setColsOpen((o) => !o)}
          >
            <ColumnsIcon />
            <span>Columns</span>
            <span className="frac">
              {visible.length}/{metaColumns.length}
            </span>
            <ChevronDownIcon />
          </button>
          {/* Kept mounted and toggled with `hidden` rather than conditionally
              rendered: building the ~150 column rows on click cost ~300ms of
              jank. They mount once with the table; opening only flips display. */}
          <div className="cols-pop" ref={colsPopRef} hidden={!colsOpen}>
            <div className="picker-head">
              <span className="title">Metadata columns</span>
              <span className="count" title="columns shown">
                <b>{visible.length}</b> of {metaColumns.length}
              </span>
              {/* Switch the body between the show/hide catalogue and the
                  drag-to-reorder list. */}
              <div
                className="picker-mode"
                role="tablist"
                aria-label="Column picker view"
              >
                {(["select", "reorder"] as const).map((m) => (
                  <button
                    key={m}
                    type="button"
                    role="tab"
                    aria-selected={colsMode === m}
                    className={colsMode === m ? "active" : ""}
                    onClick={() => pickColsMode(m)}
                  >
                    {m === "select" ? "Select" : "Reorder"}
                  </button>
                ))}
              </div>
              {/* Search + bulk actions only make sense for the catalogue. They
                  share one flex row (search shrinks; bulk stays fixed) so the
                  bulk buttons stay on the header line rather than wrapping. */}
              {colsMode === "select" && (
                <div className="picker-tools">
                  <input
                    className="search"
                    type="text"
                    placeholder="search columns…"
                    value={colsQuery}
                    onChange={(e) => setColsQuery(e.target.value)}
                    aria-label="Search columns"
                  />
                  <div className="bulk">
                    <button type="button" onClick={showAll} title="Show all metadata columns">
                      all
                    </button>
                    <button type="button" onClick={hideAll} title="Hide all metadata columns">
                      none
                    </button>
                    <button type="button" onClick={reset} title="Restore default columns">
                      reset
                    </button>
                  </div>
                </div>
              )}
            </div>
            <div className="picker-body">
              {colsMode === "reorder" ? (
                /* Reorder view: just the shown columns, in table order, dragged
                   to re-sequence. */
                <div className="order-section">
                  <div className="order-head">
                    <span className="sub">Drag to reorder the shown columns</span>
                  </div>
                  <ColumnOrderList columns={reorderable} onReorder={reorder} />
                </div>
              ) : colsMatches.length === 0 ? (
                <div className="picker-empty">no columns match “{colsQuery}”</div>
              ) : (
                <div className="cols-grid">
                  {colsMatches.map((col) => {
                    const isLocked = locked.has(col);
                    return (
                      <label
                        key={col}
                        className={
                          isLocked
                            ? "picker-item locked"
                            : hidden.has(col)
                              ? "picker-item dim"
                              : "picker-item"
                        }
                        title={
                          isLocked ? "Always shown when present" : undefined
                        }
                      >
                        <input
                          type="checkbox"
                          checked={isLocked || !hidden.has(col)}
                          disabled={isLocked}
                          onChange={() => toggle(col)}
                        />
                        <ScrollingTitle>{col}</ScrollingTitle>
                      </label>
                    );
                  })}
                </div>
              )}
            </div>
            {/* Last, so they paint over the body's rows. Pointer-only, like a
                native resize grip; hidden when there's no room to grow. */}
            {(["top", "bottom"] as const).map((corner) => (
              <span
                key={corner}
                className={`resize-grip ${corner}`}
                aria-hidden="true"
                onPointerDown={startColsResize}
              >
                <ResizeGripIcon />
              </span>
            ))}
          </div>
        </div>

        <FilterControl
          columns={filterColumns}
          metadata={metadata}
          filters={filters}
          setFilters={setFilters}
        />

        <DownloadMetadata
          metadata={metadata}
          filename={`${camera}_${date}_metadata.json`}
          // Enabled once the document has arrived: before that there is
          // nothing to save.
          disabled={date === "" || !metaLoaded}
        />
        {metaLoading && (
          <span className="metadata-progress" role="status">
            loading metadata…
          </span>
        )}
        {metaFailed && (
          <span className="metadata-progress" role="status">
            metadata unavailable
          </span>
        )}

        <span className="tb-grow" />

        {/* The topbar's "Disconnected" notice slides away with the topbar
            while the table is scrolled down, and a headerless embed has no
            topbar: a warning triangle beside the clock stands in for it
            (the CSS shows it only while the topbar is out of sight). */}
        <DisconnectedMark
          inline
          scrollHint={params.get("headerless") !== "true"}
        />
        <LiveClocks sinceLabel={sinceLabel} lastImage={lastImageTime} />

        {/* Jump to the table's top / bottom (also the Home / End keys). With
            no table drawn there's nowhere to go, so both disable. */}
        <div className="jump-cluster">
          <button
            type="button"
            className="tb-btn"
            aria-label="Jump to top"
            title="Jump to top (Home)"
            disabled={noTable || edges.atTop}
            onClick={() => tableRef.current?.jumpTo("top")}
          >
            <JumpToTopIcon />
          </button>
          <button
            type="button"
            className="tb-btn"
            aria-label="Jump to bottom"
            title="Jump to bottom (End)"
            disabled={noTable || edges.atBottom}
            onClick={() => tableRef.current?.jumpTo("bottom")}
          >
            <JumpToBottomIcon />
          </button>
        </div>
      </div>

      <FilterBar
        columns={filterColumns}
        metadata={metadata}
        filters={filters}
        setFilters={setFilters}
        shown={seqNums.length}
        total={allSeqNums.length}
      />

      {((isPending && date !== "") || (date === "" && calendarPending)) && (
        <p className="skeleton">Loading…</p>
      )}

      {payload && Object.keys(payload.per_day).length > 0 && (
        <div className="per-day">
          {Object.entries(payload.per_day).map(([chan, ref]) => {
            // A configured per-day channel opens this night's artifact in its
            // viewer — the way back to a past night's movie from its table.
            // Its label reads as a prefix to the date ("Movie for "), and
            // defaults to the title. Anything else has no viewer to open.
            const ch = (
              Array.isArray(cameraInfo?.channels) ? cameraInfo.channels : []
            ).find((c) => c.name === chan);
            return ch?.per_day ? (
              <Link
                key={chan}
                className="per-day-item"
                to={`/${location}/${camera}/${chan}?date=${date}`}
              >
                {(ch.label || ch.title || chan).trimEnd()} {date}
              </Link>
            ) : (
              <span key={chan} className="per-day-item">
                {chan}: {ref.seq}
              </span>
            );
          })}
        </div>
      )}

      {/* Empty states: no date available for this camera at all, or the
          resolved date finished loading with no rows. Either way, skip the
          (tall, angled-header) table and show a tidy notice instead. */}
      {date === "" ? (
        /* No resolved date: the calendar is still loading (the loader above
           covers it), it couldn't be fetched, or it loaded with no dates for
           this camera. Only the last says the camera has no data. */
        calendarPending ? null : calendarError && !calendar ? (
          <div className="table-empty" role="alert">
            {loadFailure(
              "this camera's dates",
              calendarError,
              liveStatus !== "open",
            )}
          </div>
        ) : (
          <div className="table-empty">
            No dates with data for this camera yet.
          </div>
        )
      ) : seqNums.length === 0 ? (
        /* No rows yet. While the payload (or a deep-linked date's on-demand
           backfill) is still in flight, the loader above stands in — don't
           also render an empty table or a premature "no data" notice. Nor
           call a date empty when its rows couldn't be fetched: the calendar
           may be on the page from before the server went away, and a date
           picked from it then has data, just none that can be had. */
        isPending ? null : payloadError && !payload ? (
          <div className="table-empty" role="alert">
            {loadFailure(date, payloadError, liveStatus !== "open")}
          </div>
        ) : (
          <div className="table-empty">
            {allSeqNums.length > 0 && filters.length > 0
              ? `No rows match the active filter${filters.length === 1 ? "" : "s"}.`
              : `No data for ${date}.`}
          </div>
        )
      ) : (
        <CameraDataTable
          columns={columns}
          seqNums={seqNums}
          newestSeq={allSeqNums[0]}
          metadata={metadata}
          payload={payload}
          channelColour={channelColour}
          sort={sort}
          onSort={onSort}
          density={density}
          location={location}
          camera={camera}
          date={date}
          viewerTmpl={viewerTmpl}
          quicklookTmpl={quicklookTmpl}
          copyRowTmpl={copyRowTmpl}
          linkCtx={linkCtx}
          ref={tableRef}
          onEdgesChange={setEdges}
        />
      )}
    </section>
  );
}
