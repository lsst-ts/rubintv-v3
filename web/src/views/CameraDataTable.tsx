import {
  memo,
  useCallback,
  useEffect,
  useImperativeHandle,
  useMemo,
  useRef,
  useState,
  type Ref,
} from "react";
import { useVirtualizer } from "@tanstack/react-virtual";
import { Link } from "react-router-dom";
import type { DatePayload, Metadata } from "../lib/types";
import {
  isSortableKey,
  sortColForKey,
  type SortState,
} from "../lib/sort";
import { useAngledHeaders } from "../lib/useAngledHeaders";
import { cellFlagClass, formatCell } from "../lib/metaCells";
import { fillTemplate } from "../lib/links";
import { useAutoHideTopbar, type Density } from "../lib/prefs";
import { pageKeysPaused, pressed } from "../lib/shortcuts";
import { CopyButton } from "../components/CopyButton";
import { CellModal } from "../components/CellModal";
import { ViewerIcon, QuicklookIcon, DetailsIcon } from "../components/Icons";

const ROW_PAD: Record<Density, string> = {
  // Compact trims the horizontal cell padding too (5px vs the regular 8px), so
  // values sit closer to their column edges — the vertical 3px already sets the
  // row height.
  compact: "3px 5px",
  regular: "6px 8px",
};
// A row's height before it's measured. Also the arrow keys' step (see
// scrollKeyTarget).
const ROW_EST: Record<Density, number> = { compact: 33, regular: 39 };

export interface Column {
  key: string;
  label: string;
}

// The active sort direction for a column model key, or null when it isn't the
// sorted column. Used to render the ▲/▼ indicator and aria-sort on the header.
function sortDirFor(key: string, sort: SortState | null): "asc" | "desc" | null {
  if (!sort) return null;
  return sortColForKey(key) === sort.col ? sort.dir : null;
}

// Widest a metadata column grows to fit its values, in characters. Longer
// values truncate with an ellipsis (and a full-value tooltip) so one outlier
// string can't blow a column out.
export const MAX_META_CH = 40;

// Fixed per-column width (the table is table-layout:fixed). Channel columns are
// just one image chip + padding; without an explicit width they stretch to
// absorb leftover space. Action columns are a fixed 34px, enough for their
// icon; metadata
// columns get a compact default (angled labels float above in an overlay, so
// the column needn't fit the label), widened to `chars` — the column's widest
// value, from metaColumnChars — when that needs more room.
function widthFor(key: string, density: Density, chars = 0): string {
  if (key === "seq") return "64px";
  if (key.startsWith("ch:")) return "44px"; // one chip + padding
  if (key === "viewer" || key === "quicklook" || key === "copy") return "34px";
  // Metadata columns: values are short, so compact trims the padded default
  // width that regular keeps for breathing room. The column is table-layout:
  // fixed, so any surplus over the value pools as empty space on the right of
  // the left-aligned text — compact's 52px floor (against regular's 92px) is
  // what removes the "gap to the right of the value", which isn't padding but
  // unused column.
  const floor = density === "compact" ? "52px" : "92px";
  if (!chars) return floor;
  // The table font is monospace, so `ch` sizes the column to its text; the px
  // term is the cell's horizontal padding (ROW_PAD) + border, plus 1px slack
  // against sub-pixel rounding tripping the ellipsis.
  const chrome = density === "compact" ? 12 : 18;
  return `max(${floor}, calc(${chars}ch + ${chrome}px))`;
}

// The length in characters of each metadata column's widest displayed value,
// scanned across every row for the date (not just the rows in view), capped at
// MAX_META_CH. Rows are virtualized, so sizing columns from the mounted rows
// would make widths jump as differently-sized values scroll in and out; sizing
// from the whole date keeps them put. Keyed by column model key ("meta:<col>").
export function metaColumnChars(
  columns: Column[],
  metadata: Metadata,
): Record<string, number> {
  const cols = columns
    .filter((c) => c.key.startsWith("meta:"))
    .map((c) => ({ key: c.key, col: c.key.slice(5) }));
  const chars: Record<string, number> = {};
  for (const row of Object.values(metadata)) {
    for (const { key, col } of cols) {
      const value = row[col];
      let n: number;
      if (value !== null && typeof value === "object") {
        // Foldout cell: a labelled button (its padding + border is ~2ch), or a
        // bare icon that fits the default width.
        const label = foldoutLabel(value as Record<string, unknown> | unknown[]);
        n = label ? label.length + 2 : 0;
      } else {
        n = formatCell(value).display.length;
      }
      if (n > (chars[key] ?? 0)) chars[key] = Math.min(n, MAX_META_CH);
    }
  }
  return chars;
}

// Some metadata values are JSON objects/arrays rather than scalars (e.g. a
// {DISPLAY_VALUE, ...details} record). These can't be shown inline; the cell
// renders a foldout button that opens a modal of the full key/value set. The
// button label is the object's DISPLAY_VALUE when present (returned as a
// string), else null — the caller renders a neutral details icon.
function foldoutLabel(data: Record<string, unknown> | unknown[]): string | null {
  if (!Array.isArray(data) && typeof data.DISPLAY_VALUE === "string") {
    return data.DISPLAY_VALUE;
  }
  return null;
}

// Scrolled down, the table hides the shell's topbar so it can fill the window:
// it flags its scroll box data-hide-topbar and the CSS (see .topbar) slides the
// topbar away. The flag is set straight on the DOM — it's styling only, and a
// React state would re-render the whole table each time it flips. It sets once
// the table is scrolled past HIDE_TOPBAR_AFTER px and clears only back at the
// very top, so easing up a few rows doesn't bounce the topbar in and out. With
// the NavMenu's auto-hide preference off (`enabled`), it never sets.
const HIDE_TOPBAR_AFTER = 24;

function syncTopbar(wrap: HTMLElement, enabled: boolean) {
  const top = wrap.scrollTop;
  const hidden = wrap.hasAttribute("data-hide-topbar");
  let hide: boolean;
  if (!enabled) {
    hide = false;
  } else if (hidden) {
    hide = top >= 1;
  } else if (top <= HIDE_TOPBAR_AFTER) {
    hide = false;
  } else {
    // Hiding grows this box by the topbar's height (--topbar-h, measured by
    // Layout), cutting the scroll range by as much. A table without that much
    // range to spare would be clamped back to the top, bringing the topbar
    // straight back on the next scroll event — so it stays. Unmeasured (0)
    // stays too: the CSS would have nothing to slide it by.
    const topbarH =
      parseFloat(getComputedStyle(wrap).getPropertyValue("--topbar-h")) || 0;
    const range = wrap.scrollHeight - wrap.clientHeight;
    hide = topbarH > 0 && range - topbarH > HIDE_TOPBAR_AFTER;
  }
  if (hide !== hidden) wrap.toggleAttribute("data-hide-topbar", hide);
}

// Where a scroll key takes the table's scroll box, or null for a key it
// doesn't answer. `rowAt` finds the row at an offset in the body's own
// coordinates, in which the rows clear of the sticky header run from scrollTop
// for `view` px. Paging moves the row at the view's bottom edge (often cut off
// by it) to the top, or the one at its top edge to the bottom, so a page never
// skips a row. An arrow steps a row; ⌘↑ / ⌘↓ (macOS) go to the ends, like
// Home / End. The keys are SHORTCUTS' (lib/shortcuts), which the help panel
// lists.
function scrollKeyTarget(
  e: KeyboardEvent,
  wrap: HTMLElement,
  headH: number,
  rowH: number,
  rowAt: (offset: number) => { start: number; end: number } | undefined,
): number | null {
  const top = wrap.scrollTop;
  const view = Math.max(wrap.clientHeight - headH, rowH);
  const end = wrap.scrollHeight - wrap.clientHeight;
  const pageDown = () => {
    const row = rowAt(top + view - 1);
    return row && row.start > top ? row.start : top + view;
  };
  const pageUp = () => {
    const row = rowAt(top);
    return row && row.end - view < top ? row.end - view : top - view;
  };
  let to: number;
  if (pressed(e, "top")) to = 0;
  else if (pressed(e, "bottom")) to = end;
  else if (pressed(e, "pageDown")) to = pageDown();
  else if (pressed(e, "pageUp")) to = pageUp();
  else if (pressed(e, "rowDown")) to = top + rowH;
  else if (pressed(e, "rowUp")) to = top - rowH;
  else return null;
  return Math.min(Math.max(to, 0), end);
}

// Whether a scroll key belongs to what has focus rather than to the table:
// typing in a field, working a popup (the date picker, filter, menus, a cell's
// details, the column picker's tabs), or a focus inside another box with room
// to scroll (the column picker's list), which the browser scrolls itself.
// Space presses a focused control, so it's the table's only when nothing has
// focus.
const OWNS_KEYS =
  'input, textarea, select, [role="dialog"], [role="menu"], [role="tablist"]';

function focusOwnsKey(e: KeyboardEvent, wrap: HTMLElement): boolean {
  const el = document.activeElement;
  if (!el || el === document.body) return false;
  if (e.key === " " || el.closest(OWNS_KEYS)) return true;
  for (let n = el.parentElement; n && n !== wrap; n = n.parentElement) {
    const { overflowY } = getComputedStyle(n);
    if (
      (overflowY === "auto" || overflowY === "scroll") &&
      n.scrollHeight > n.clientHeight
    ) {
      return true;
    }
  }
  return false;
}

// One table row. Extracted and memoized so that, with virtualization, only the
// ~30 on-screen rows exist in the DOM and a column change re-renders just those
// (not all 1000+). The cell logic is unchanged from the inline version.
interface RowProps {
  seq: number;
  isNewest: boolean;
  columns: Column[];
  meta: Record<string, unknown>;
  payload: DatePayload | undefined;
  channelColour: Record<string, string>;
  location: string;
  camera: string;
  date: string;
  viewerTmpl: string | null;
  quicklookTmpl: string | null;
  copyRowTmpl: string | null;
  linkCtx: Props["linkCtx"];
  onFoldout: (modal: {
    header: string;
    data: Record<string, unknown> | unknown[];
  }) => void;
  // react-virtual measurement: ref + data-index let the virtualizer read each
  // row's true height (the chip cell makes a static estimate unreliable).
  measureRef: (el: HTMLTableRowElement | null) => void;
  dataIndex: number;
}

const Row = memo(function Row({
  seq,
  isNewest,
  columns,
  meta,
  payload,
  channelColour,
  location,
  camera,
  date,
  viewerTmpl,
  quicklookTmpl,
  copyRowTmpl,
  linkCtx,
  onFoldout,
  measureRef,
  dataIndex,
}: RowProps) {
  return (
    <tr
      ref={measureRef}
      data-index={dataIndex}
      className={isNewest ? "newest" : undefined}
    >
      {columns.map((c) => {
        if (c.key === "seq") {
          return (
            <td key="seq" className="seq">
              {seq}
            </td>
          );
        }
        if (c.key.startsWith("ch:")) {
          const chan = c.key.slice(3);
          const present = (payload?.channels[chan] ?? []).includes(seq);
          return (
            <td key={c.key}>
              {present ? (
                <Link
                  className="cell-chip"
                  style={{ background: channelColour[chan] }}
                  to={`/${location}/${camera}/${chan}?seq=${seq}&date=${date}`}
                  aria-label={`${chan} ${seq}`}
                />
              ) : (
                <span className="cell-chip empty" />
              )}
            </td>
          );
        }
        if (c.key === "viewer") {
          return (
            <td key="viewer" className="action-cell">
              <a
                className="action-link"
                href={fillTemplate(
                  viewerTmpl!,
                  date,
                  seq,
                  linkCtx(meta.controller),
                )}
                target="_blank"
                rel="noreferrer"
                aria-label="Viewer"
                title="Open in image viewer"
              >
                <ViewerIcon />
              </a>
            </td>
          );
        }
        if (c.key === "quicklook") {
          return (
            <td key="quicklook" className="action-cell">
              <a
                className="action-link"
                href={fillTemplate(
                  quicklookTmpl!,
                  date,
                  seq,
                  linkCtx(meta.controller),
                )}
                target="_blank"
                rel="noreferrer"
                aria-label="Quicklook"
                title="Open in Quicklook"
              >
                <QuicklookIcon />
              </a>
            </td>
          );
        }
        if (c.key === "copy") {
          return (
            <td key="copy" className="action-cell">
              <CopyButton
                icon
                text={fillTemplate(
                  copyRowTmpl!,
                  date,
                  seq,
                  linkCtx(meta.controller),
                )}
              />
            </td>
          );
        }
        // Metadata cell. A sibling "_<col>" key, when present, names a colour
        // class for this cell (the old app's per-cell indicator convention);
        // namespaced under cell- to isolate it.
        const col = c.key.slice(5);
        const value = meta[col];
        const flag = cellFlagClass(meta[`_${col}`]);
        // Object/array values can't render inline: show a foldout button that
        // opens the full key/value set in a modal.
        if (value !== null && typeof value === "object") {
          const data = value as Record<string, unknown> | unknown[];
          const label = foldoutLabel(data);
          return (
            <td key={c.key} className={flag}>
              <button
                type="button"
                className={label ? "button-table" : "action-link"}
                onClick={() =>
                  onFoldout({
                    header: `Seq Num: ${seq} - ${col}`,
                    data,
                  })
                }
                aria-label={label ?? `${col} details`}
                title={label ? undefined : "View details"}
              >
                {label ?? <DetailsIcon />}
              </button>
            </td>
          );
        }
        const { display, title } = formatCell(value);
        return (
          <td
            key={c.key}
            className={flag}
            title={
              title ?? (display.length > MAX_META_CH ? display : undefined)
            }
            style={{
              color: flag
                ? undefined
                : display === "—"
                  ? "var(--ink-soft)"
                  : "var(--ink)",
              cursor: title ? "help" : undefined,
            }}
          >
            {display}
          </td>
        );
      })}
    </tr>
  );
});

interface Props {
  columns: Column[];
  seqNums: number[];
  // The date's newest exposure, which gets the highlight when its row is
  // among seqNums. A filter can leave it out, and then no row is marked.
  newestSeq: number;
  metadata: Metadata;
  payload: DatePayload | undefined;
  channelColour: Record<string, string>;
  sort: SortState | null;
  onSort: (key: string) => void;
  density: Density;
  location: string;
  camera: string;
  date: string;
  viewerTmpl: string | null;
  quicklookTmpl: string | null;
  copyRowTmpl: string | null;
  linkCtx: (controller?: unknown) => {
    siteLocation: string;
    controller: string | undefined;
    isDevInstance: boolean;
  };
  // The table's scroll controls, for the toolbar's jump buttons.
  ref?: Ref<TableScroll>;
  // Told when the table reaches or leaves its top / bottom, so each jump
  // button can be disabled at its own end.
  onEdgesChange?: (edges: ScrollEdges) => void;
}

export interface TableScroll {
  jumpTo: (edge: "top" | "bottom") => void;
}

export interface ScrollEdges {
  atTop: boolean;
  atBottom: boolean;
}

// The camera data table: sticky Seq.No column, channel chips, per-row action
// columns, metadata cells, angled headers (measured overlay), newest-row
// highlight, density. Memoized so toolbar-only state on the parent (e.g.
// opening the column picker) doesn't re-render this large body — only changes
// to the table's own props do.
function CameraDataTableInner({
  columns,
  seqNums,
  newestSeq,
  metadata,
  payload,
  channelColour,
  sort,
  onSort,
  density,
  location,
  camera,
  date,
  viewerTmpl,
  quicklookTmpl,
  copyRowTmpl,
  linkCtx,
  ref,
  onEdgesChange,
}: Props) {
  // Column widths, fixed for the whole date: metadata columns are sized to
  // their widest value across all rows (see metaColumnChars). The table's own
  // width is their explicit sum — table-layout:fixed only applies to a table
  // with a definite width; under `auto`/`max-content` browsers fall back to
  // content-sized columns, which resize as virtualized rows mount and unmount.
  const colChars = useMemo(
    () => metaColumnChars(columns, metadata),
    [columns, metadata],
  );
  const colWidths = useMemo(
    () => columns.map((c) => widthFor(c.key, density, colChars[c.key])),
    [columns, density, colChars],
  );
  const widthsKey = colWidths.join(" + ");

  // Angled header labels are drawn in a measured overlay layer. Owning the hook
  // here keeps the reflow scoped to this component's own re-renders.
  // Measured again when the columns, their order or their widths change (the
  // widths follow the density).
  const { wrapRef, headRef, positions, tableWidth } = useAngledHeaders(
    true,
    `${columns.map((c) => c.key).join("\0")}\0${widthsKey}`,
  );

  // Vertical-stripe parity by metadata-column order: every other metadata
  // column (the 2nd, 4th, …) is tinted via a striped <col> in the colgroup.
  // Parity is counted among metadata columns only — NOT with CSS :nth-child,
  // which would count from the variable-count structural columns (seq + channel
  // chips + action links) ahead of the metadata block and misalign per camera.
  const metaAltKeys = useMemo(() => {
    const alt = new Set<string>();
    let i = 0;
    for (const c of columns) {
      if (!c.key.startsWith("meta:")) continue;
      if (i % 2 === 1) alt.add(c.key);
      i++;
    }
    return alt;
  }, [columns]);

  // The currently open object-cell modal (foldout), or null when none. Holds
  // the dialog header and the object/array to display.
  const [modal, setModal] = useState<{
    header: string;
    data: Record<string, unknown> | unknown[];
  } | null>(null);

  // Row virtualization: with 1000+ rows, materializing every <tr> makes layout
  // (and any column change) costly. We render only the rows in view plus an
  // overscan margin, and pad the body with two spacer rows so the scrollbar and
  // sticky header still behave as if the full table were present. The scroll
  // element is the same `.table-wrap` the angled-header overlay measures; the
  // header isn't virtualized, so that overlay is unaffected. Rows are measured
  // dynamically (the fixed-height chip cell makes a static estimate unreliable).
  const bodyRef = useRef<HTMLTableSectionElement | null>(null);

  // Whether the table is scrolled to (or near) the very top. Drives anchorTo:
  // at the top we want new exposures to scroll into view like a live feed; once
  // the user has scrolled down to read older rows we pin the view instead so
  // prepended rows don't displace it. A few px of slack absorbs sub-pixel
  // scroll positions and momentum settling.
  const [atTop, setAtTop] = useState(true);
  // Likewise at the very bottom. Both edges go to the parent (onEdgesChange)
  // for the toolbar's jump buttons, each disabled at its own end.
  const [atBottom, setAtBottom] = useState(true);
  useEffect(
    () => onEdgesChange?.({ atTop, atBottom }),
    [atTop, atBottom, onEdgesChange],
  );
  // The NavMenu's topbar auto-hide preference, which the scroll sync reads
  // through a ref: turning it on then waits for the next scroll, rather than
  // whisking the topbar (and the menu open in it) away under the pointer.
  // Turning it off brings the topbar straight back.
  const [autoHide] = useAutoHideTopbar();
  const autoHideRef = useRef(autoHide);
  useEffect(() => {
    autoHideRef.current = autoHide;
    if (!autoHide) wrapRef.current?.removeAttribute("data-hide-topbar");
  }, [autoHide, wrapRef]);
  const syncScroll = useCallback(() => {
    const wrap = wrapRef.current;
    if (!wrap) return;
    setAtTop(wrap.scrollTop <= 4);
    setAtBottom(
      wrap.scrollTop + wrap.clientHeight >= wrap.scrollHeight - 4,
    );
    syncTopbar(wrap, autoHideRef.current);
  }, [wrapRef]);
  useEffect(() => {
    const wrap = wrapRef.current;
    if (!wrap) return;
    syncScroll(); // sync initial state (e.g. after a remount with a saved scroll)
    wrap.addEventListener("scroll", syncScroll, { passive: true });
    // Resizing the box (the window, or the topbar sliding away) moves its
    // bottom edge without a scroll.
    const ro = new ResizeObserver(syncScroll);
    ro.observe(wrap);
    return () => {
      wrap.removeEventListener("scroll", syncScroll);
      ro.disconnect();
    };
  }, [wrapRef, syncScroll]);

  // The toolbar's jump buttons. Instant rather than smooth: they're jumps, and
  // a smooth scroll down a long night would render rows the whole way.
  useImperativeHandle(
    ref,
    () => ({
      jumpTo: (edge) => {
        const wrap = wrapRef.current;
        if (wrap) wrap.scrollTop = edge === "top" ? 0 : wrap.scrollHeight;
      },
    }),
    [wrapRef],
  );

  const rowVirtualizer = useVirtualizer({
    count: seqNums.length,
    getScrollElement: () => wrapRef.current,
    estimateSize: () => ROW_EST[density],
    overscan: 12,
    // Key rows by their seq number, not the default list index. The table is
    // newest-first, so a live exposure prepends a row and shifts every index
    // down by one; a stable per-exposure key lets the virtualizer (and React)
    // track each row across that shift.
    getItemKey: (i) => seqNums[i],
    // Scroll anchoring for live updates. With newest-first ordering, new
    // exposures prepend and push every row down — a user scrolled into older
    // rows would otherwise have their view bumped on each update. anchorTo
    // "end" makes the virtualizer pin the scroll position to the row under the
    // viewport (keyed via getItemKey), correcting scrollTop before paint so the
    // inserted rows extend off-screen above instead of displacing the view.
    // At the very top we use "start" instead, letting new exposures scroll in
    // like a live feed (anchorTo "end" would otherwise hold the old top row and
    // park new rows just above the fold).
    anchorTo: atTop ? "start" : "end",
    // Spacer rows live inside the same <tbody> after the (separate, sticky)
    // <thead>, so row start offsets are measured from the tbody's own origin —
    // no scrollMargin adjustment needed (the top spacer absorbs the offset).
  });
  const virtualRows = rowVirtualizer.getVirtualItems();
  const totalSize = rowVirtualizer.getTotalSize();
  // A table that changes height (a filter, a new date, live rows) moves its
  // bottom edge, and one that shrinks can be clamped back to the top without a
  // scroll event — while one too short to scroll has no way to raise one — so
  // re-check the edges and the topbar when the height changes.
  useEffect(() => syncScroll(), [totalSize, syncScroll]);

  // Scroll keys from anywhere on the page. A browser sends PageUp/PageDown and
  // the like to the table's scroll box only once something in it has been
  // clicked; until then they go to the page, which doesn't scroll. So the table
  // answers them itself, without taking focus: that would move where Tab goes
  // next, and the tab order rightly starts at the topbar.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const wrap = wrapRef.current;
      if (!wrap || e.defaultPrevented) return;
      const to = scrollKeyTarget(
        e,
        wrap,
        headRef.current?.offsetHeight ?? 0,
        ROW_EST[density],
        (offset) => rowVirtualizer.getVirtualItemForOffset(offset),
      );
      // A modal over the page takes the keys whether or not focus is still
      // inside it: Tab can leave one that doesn't hold it.
      if (to === null || pageKeysPaused() || focusOwnsKey(e, wrap)) return;
      e.preventDefault();
      wrap.scrollTop = to;
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [wrapRef, headRef, density, rowVirtualizer]);
  const padTop = virtualRows.length > 0 ? virtualRows[0].start : 0;
  const padBottom =
    virtualRows.length > 0
      ? totalSize - virtualRows[virtualRows.length - 1].end
      : 0;
  const colSpan = columns.length;

  return (
    <div className="table-wrap" ref={wrapRef}>
      {/* Angled header labels, positioned over each measured column. */}
      <div className="header-overlay" style={{ width: tableWidth || undefined }}>
        <div className="header-overlay-bg" />
        {columns.map((c, i) => {
          const pos = positions[i];
          // seq label lives in its <th>; columns with no label (action columns)
          // draw nothing.
          if (!pos || c.key === "seq" || !c.label) return null;
          const left = pos.left + 4;
          // A label rotated -45° from its left-bottom anchor reaches rightward
          // by (length / √2). For the last column(s) that overflows past the
          // table's right edge into empty space. Cap each label's length to the
          // horizontal room remaining (× √2) so the diagonal's right tip stays
          // inside the table and the text truncates with an ellipsis instead.
          // The CSS max-width already caps the *vertical* rise; we take the
          // smaller of the two, leaving 6px slack so the tip clears the border.
          const room = tableWidth ? (tableWidth - left - 6) * Math.SQRT2 : 0;
          const dir = sortDirFor(c.key, sort);
          const sortable = isSortableKey(c.key);
          // Metadata labels are orderable: clicking cycles desc → asc → off.
          // The arrow shows the active direction; the diagonal label stays an
          // overlay <div> (a real button can't sit at -45° cleanly), so it
          // carries the button role/handlers itself.
          return (
            <div
              key={c.key}
              className={
                "hdr-label" +
                (sortable ? " sortable" : "") +
                (dir ? " sorted" : "")
              }
              title={
                sortable
                  ? `${c.label} — click to sort`
                  : c.label
              }
              role={sortable ? "button" : undefined}
              tabIndex={sortable ? 0 : undefined}
              aria-sort={
                dir ? (dir === "asc" ? "ascending" : "descending") : undefined
              }
              onClick={sortable ? () => onSort(c.key) : undefined}
              onKeyDown={
                sortable
                  ? (e) => {
                      if (e.key === "Enter" || e.key === " ") {
                        e.preventDefault();
                        onSort(c.key);
                      }
                    }
                  : undefined
              }
              style={{
                left,
                maxWidth: room > 0 ? `min(var(--hdr-rise), ${room}px)` : undefined,
              }}
            >
              <span className="label-text">{c.label}</span>
              {dir && <span className="sort-arrow">{dir === "asc" ? "▲" : "▼"}</span>}
            </div>
          );
        })}
      </div>

      <table
        className={`data-table hs-angled dens-${density}`}
        style={{
          ["--row-pad" as string]: ROW_PAD[density],
          width: `calc(${widthsKey})`,
        }}
      >
        <colgroup>
          {columns.map((c, i) => (
            <col
              key={c.key}
              className={metaAltKeys.has(c.key) ? "col-stripe" : undefined}
              style={{ width: colWidths[i] }}
            />
          ))}
        </colgroup>
        <thead ref={headRef}>
          <tr>
            {columns.map((c) => {
              // The seq header's label lives in its <th> (the overlay skips it),
              // so its sort affordance is wired here rather than in the overlay.
              // Other columns render their label/sort UI in the overlay above; a
              // plain <th> backs them for layout.
              const dir = c.key === "seq" ? sortDirFor(c.key, sort) : null;
              return (
                <th
                  key={c.key}
                  className={
                    c.key === "seq"
                      ? "seq sortable" + (dir ? " sorted" : "")
                      : undefined
                  }
                  title={c.key !== "seq" && c.label ? c.label : undefined}
                  aria-sort={
                    c.key === "seq" && dir
                      ? dir === "asc"
                        ? "ascending"
                        : "descending"
                      : undefined
                  }
                >
                  {c.key === "seq" ? (
                    <button
                      type="button"
                      className="th-sort"
                      onClick={() => onSort("seq")}
                      title="Sort by sequence number"
                    >
                      <span className="label">{c.label}</span>
                      {dir && (
                        <span className="sort-arrow">
                          {dir === "asc" ? "▲" : "▼"}
                        </span>
                      )}
                    </button>
                  ) : (
                    <span className="label">{c.label}</span>
                  )}
                </th>
              );
            })}
          </tr>
        </thead>
        <tbody ref={bodyRef}>
          {padTop > 0 && (
            <tr aria-hidden="true">
              <td colSpan={colSpan} style={{ height: padTop, padding: 0 }} />
            </tr>
          )}
          {virtualRows.map((vr) => {
            const seq = seqNums[vr.index];
            return (
              <Row
                key={seq}
                seq={seq}
                // The date's newest exposure, wherever a sort has put it:
                // not the first row drawn, nor the newest a filter let by.
                isNewest={seq === newestSeq}
                dataIndex={vr.index}
                measureRef={rowVirtualizer.measureElement}
                columns={columns}
                meta={metadata[String(seq)] ?? {}}
                payload={payload}
                channelColour={channelColour}
                location={location}
                camera={camera}
                date={date}
                viewerTmpl={viewerTmpl}
                quicklookTmpl={quicklookTmpl}
                copyRowTmpl={copyRowTmpl}
                linkCtx={linkCtx}
                onFoldout={setModal}
              />
            );
          })}
          {padBottom > 0 && (
            <tr aria-hidden="true">
              <td colSpan={colSpan} style={{ height: padBottom, padding: 0 }} />
            </tr>
          )}
        </tbody>
      </table>
      {modal && (
        <CellModal
          header={modal.header}
          data={modal.data}
          onClose={() => setModal(null)}
        />
      )}
    </div>
  );
}

export const CameraDataTable = memo(CameraDataTableInner);
