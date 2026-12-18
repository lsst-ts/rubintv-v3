import { useEffect, useMemo, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { hasAged, roughAge, useNow } from "../lib/lastPoll";
import { queryKeys } from "../lib/liveQuery";
import { useLive, useLiveTopic } from "../lib/LiveContext";
import {
  unansweredFor,
  unansweredSince,
  useRedisLink,
  utcWhen,
  type RedisLink,
} from "../lib/redisLink";
import { usePageTitle } from "../lib/usePageTitle";
import {
  createPlaceholders,
  getStatusClass,
  getStatusColor,
  getStatusLabel,
  type SetPayload,
  type WorkerStatus,
} from "../lib/detectorUtils";
import type { DetectorStatus } from "../lib/types";
import detectorMap from "../data/detectorMap.json";
import cwfsMap from "../data/cwfsMap.json";

// Site-wide cluster worker status ("Cluster Status"), live from Redis streams
// via the detectors topic. Layout mirrors the original app: two imaging sets +
// SFM Step 1b, four CWFS sets + AOS Step 1b, a Backlog row, and an Other Queues
// table. The geometric sets render their workers as focal-plane polygons from
// the corner maps; the step1b/backlog sets render a simple cell grid.
//
// The section structure (titles, which map, grouping) is hardcoded to match the
// original; the redis_detectors config supplies the live data per set name.

// Corners are [x, y]; the JSON imports them as number[], so keep the type loose
// to avoid tuple-vs-array friction with the imported maps.
interface DetectorCorners {
  corners: {
    upperLeft: number[];
    upperRight: number[];
    lowerLeft: number[];
    lowerRight: number[];
  };
}
type DetectorMap = Record<string, DetectorCorners>;

// When each set was last written (on the tab's clock), by set name: pushed
// into the cache with the status itself (see applyLiveMessage), and read
// from there like it.
const NONE_WRITTEN: Record<string, number> = {};
function useWritten(): Record<string, number> {
  const qc = useQueryClient();
  const key = queryKeys.detectorWritten();
  const { data } = useQuery<Record<string, number>>({
    queryKey: key,
    queryFn: () => qc.getQueryData<Record<string, number>>(key) ?? {},
    staleTime: Infinity,
  });
  return data ?? NONE_WRITTEN;
}

const SETS = {
  sfmSet0: "Imaging Worker Set 1",
  sfmSet1: "Imaging Worker Set 2",
  aosSet0: "CWFS Worker Set 1",
  aosSet1: "CWFS Worker Set 2",
  aosSet2: "CWFS Worker Set 3",
  aosSet3: "CWFS Worker Set 4",
} as const;

// Which corner map each of those sets is drawn on.
const MAPS: Record<keyof typeof SETS, DetectorMap> = {
  sfmSet0: detectorMap,
  sfmSet1: detectorMap,
  aosSet0: cwfsMap,
  aosSet1: cwfsMap,
  aosSet2: cwfsMap,
  aosSet3: cwfsMap,
};

export function Detectors() {
  usePageTitle("Cluster Status");
  const qc = useQueryClient();
  // Site-wide subscription (empty location keys the detectors|| topic).
  useLiveTopic({ topic: "detectors", location: "" });

  // Live status pushed into the cache by applyLiveMessage; inert cache-only
  // queryFn so it never clobbers a value the WS just wrote.
  const statusKey = queryKeys.detectorStatus();
  const { data } = useQuery<DetectorStatus>({
    queryKey: statusKey,
    queryFn: () => qc.getQueryData<DetectorStatus>(statusKey) ?? {},
    staleTime: Infinity,
  });
  const sets = data ?? {};
  const hasAny = Object.keys(sets).length > 0;

  // How fresh that is. The cluster writes a set only when it changes, and
  // the page keeps the last picture it was sent, so without these a picture
  // from before Redis, the server or this tab's connection went away reads
  // as the cluster now.
  const written = useWritten();
  const link = useRedisLink();
  const { disconnected } = useLive();
  const redisLost = link !== undefined && link.configured && !link.connected;
  const frozen = hasAny && (disconnected || redisLost);

  return (
    <section className={"cluster-status" + (frozen ? " is-frozen" : "")}>
      <h1>Cluster Status</h1>
      <Freshness
        link={link}
        hasAny={hasAny}
        disconnected={disconnected}
        written={written}
      />

      <Legend />
      <Unplaced sets={sets} />

      <div className="main-detectors">
        <CanvasSection
          name="sfmSet0"
          title={SETS.sfmSet0}
          map={MAPS.sfmSet0}
          payload={sets.sfmSet0}
          size="large"
        />
        <CanvasSection
          name="sfmSet1"
          title={SETS.sfmSet1}
          map={MAPS.sfmSet1}
          payload={sets.sfmSet1}
          size="large"
        />
        <CellsSection
          name="sfmStep1b"
          title="SFM Step 1b"
          payload={sets.sfmStep1b}
          fallbackCount={8}
        />
      </div>

      <div className="aos-detectors">
        <CanvasSection
          name="aosSet0"
          title={SETS.aosSet0}
          map={MAPS.aosSet0}
          payload={sets.aosSet0}
          size="small"
        />
        <CanvasSection
          name="aosSet1"
          title={SETS.aosSet1}
          map={MAPS.aosSet1}
          payload={sets.aosSet1}
          size="small"
        />
        <CanvasSection
          name="aosSet2"
          title={SETS.aosSet2}
          map={MAPS.aosSet2}
          payload={sets.aosSet2}
          size="small"
        />
        <CanvasSection
          name="aosSet3"
          title={SETS.aosSet3}
          map={MAPS.aosSet3}
          payload={sets.aosSet3}
          size="small"
        />
        <CellsSection
          name="aosStep1b"
          title="AOS Step 1b"
          payload={sets.aosStep1b}
          fallbackCount={8}
        />
      </div>

      <div className="bottom-row">
        <div className="spareworkers-section">
          <div className="detector-head">
            <h3>Backlog Workers</h3>
            <SetAge name="spareWorkers" />
          </div>
          <Cells payload={sets.spareWorkers} fallbackCount={4} prefix="spareworkers" />
        </div>
        <OtherQueues payload={sets.otherQueues} />
      </div>
    </section>
  );
}

// What the picture below is worth, in a line above it.
//
// Quiet while all is well: the newest change of any set, as a time. Amber
// when the picture is no longer being kept up: the server has lost Redis
// (with since when), or this tab has lost the server (no time is given). The
// sentence in the live region
// holds still while that lasts; the age that grows is beside it, outside.
function Freshness({
  link,
  hasAny,
  disconnected,
  written,
}: {
  link: RedisLink | undefined;
  hasAny: boolean;
  disconnected: boolean;
  written: Record<string, number>;
}) {
  const now = useNow();
  if (disconnected && hasAny) {
    return (
      <p className="cluster-freshness is-stale">
        <span role="alert">
          This tab has lost its connection to the server, so the picture below
          is not being updated.
        </span>
      </p>
    );
  }
  if (!link) {
    return hasAny ? null : <p className="skeleton">Awaiting cluster status.</p>;
  }
  if (!link.configured) {
    return (
      <p className="skeleton">
        Cluster status is read from Redis, which is not configured for this
        deployment.
      </p>
    );
  }
  if (!link.connected) {
    const age = unansweredFor(link, now);
    return (
      <p className="cluster-freshness is-stale">
        <span role="alert">
          The server has had no answer from Redis {unansweredSince(link, now)}
          {hasAny
            ? ", so the picture below is the cluster as it was then."
            : ", so there is no cluster status to show."}{" "}
          It keeps trying.
        </span>
        {age !== null && <span> ({age})</span>}
      </p>
    );
  }
  if (!hasAny) {
    return (
      <p className="skeleton">
        Awaiting cluster status: Redis is answering, but holds none yet.
      </p>
    );
  }
  const times = Object.values(written);
  if (times.length === 0) return null;
  const newest = Math.max(...times);
  return (
    <p
      className="cluster-freshness"
      title="When the cluster last wrote any set. It writes one only when it changes, so this stands still while the cluster is quiet, and also if whatever writes it has stopped."
    >
      Last change {utcWhen(newest, now)}
      {hasAged(now - newest) && ` (${roughAge(now - newest)} ago)`}
    </p>
  );
}

// How long ago a set was last written, beside its title. An old one is a
// quiet set or a writer that has stopped: nothing in the data tells them
// apart, so it is shown plainly and left to the reader. Nothing is shown for
// a set written this second.
function SetAge({ name }: { name: string }) {
  const at = useWritten()[name];
  const now = useNow();
  if (at === undefined || !hasAged(now - at)) return null;
  return (
    <span
      className="detector-age"
      title={`Last written at ${utcWhen(at, now)}. A set is written only when it changes.`}
    >
      {roughAge(now - at)} ago
    </span>
  );
}

// The mark drawn on a worker whose status the page has no colour for. It
// shares the missing grey, so the mark is what tells the two apart.
const UNKNOWN_MARK = "?";

const LEGEND: { cls: string; label: string; mark?: string }[] = [
  { cls: "status-free", label: "Free" },
  { cls: "status-busy", label: "Busy" },
  { cls: "status-queued", label: "Queued" },
  { cls: "status-restarting", label: "Restarting" },
  { cls: "status-guest", label: "Guest payload" },
  { cls: "status-missing", label: "Missing" },
  { cls: "status-unknown", label: "Unknown", mark: UNKNOWN_MARK },
];

function Legend() {
  return (
    <div className="legend">
      <div className="legend-items">
        {LEGEND.map(({ cls, label, mark }) => (
          <div key={cls} className="legend-item">
            <div className={`legend-color ${cls}`}>{mark}</div>
            <span>{label}</span>
          </div>
        ))}
      </div>
    </div>
  );
}

// Workers a set reported under ids its map has no detector for. There is
// nowhere to draw them, so they are counted here (the ids are in the
// tooltip) rather than dropped without a word.
function Unplaced({ sets }: { sets: DetectorStatus }) {
  const found = (Object.keys(SETS) as (keyof typeof SETS)[]).flatMap((name) => {
    const ids = Object.keys(sets[name]?.workers ?? {}).filter(
      (id) => !Object.hasOwn(MAPS[name], id),
    );
    return ids.length > 0 ? [{ title: SETS[name], ids }] : [];
  });
  if (found.length === 0) return null;
  const total = found.reduce((n, { ids }) => n + ids.length, 0);
  return (
    <p
      className="cluster-freshness"
      title={found.map(({ title, ids }) => `${title}: ${ids.join(", ")}`).join("\n")}
    >
      Not drawn: {total} {total === 1 ? "worker" : "workers"} reported under an
      id that is not on this page's map (
      {found.map(({ title, ids }) => `${title}: ${ids.length}`).join(", ")}).
    </p>
  );
}

// Merge a set's reported workers over numWorkers placeholders, so a set that
// advertises a count but lacks per-worker detail still shows the right cells.
function workersOf(payload: SetPayload | undefined): Record<string, WorkerStatus> {
  const workers = payload?.workers ?? {};
  if (payload?.numWorkers && payload.numWorkers > 0) {
    return { ...createPlaceholders(payload.numWorkers), ...workers };
  }
  return workers;
}

interface SectionProps {
  name: string;
  title: string;
  payload: SetPayload | undefined;
}

function CanvasSection({
  name,
  title,
  map,
  payload,
  size,
}: SectionProps & { map: DetectorMap; size: "large" | "small" }) {
  return (
    <div className={`detector-section detector-section-${size}`}>
      <div className="detector-head">
        <h2 className="detector-title">{title}</h2>
        <SetAge name={name} />
      </div>
      <DetectorCanvas map={map} workers={workersOf(payload)} />
    </div>
  );
}

function CellsSection({
  name,
  title,
  payload,
  fallbackCount,
}: SectionProps & { fallbackCount: number }) {
  return (
    <div className="step1b-section">
      <div className="detector-head">
        <h2 className="detector-title">{title}</h2>
        <SetAge name={name} />
      </div>
      <div className="step1b-canvas">
        <Cells payload={payload} fallbackCount={fallbackCount} prefix="step1b" />
      </div>
    </div>
  );
}

function Cells({
  payload,
  fallbackCount,
  prefix,
}: {
  payload: SetPayload | undefined;
  fallbackCount: number;
  prefix: string;
}) {
  const workers =
    payload && (payload.workers || payload.numWorkers)
      ? workersOf(payload)
      : createPlaceholders(fallbackCount);
  return (
    <div className={`${prefix}-cells`}>
      {Object.entries(workers).map(([i, status]) => (
        <Cell key={`${prefix}-${i}`} id={i} status={status} />
      ))}
    </div>
  );
}

// A cell says in words what its colour says, on hover and to a screen
// reader: which worker it is and its state. The colours alone are close
// enough in lightness that two states can't always be told apart by eye.
function Cell({ id, status }: { id: string; status: WorkerStatus }) {
  const cls = getStatusClass(status.status);
  const queued = status.status === "queued";
  const length =
    queued && status.queue_length !== undefined
      ? ` (queue length ${status.queue_length})`
      : "";
  const name = `Worker ${id}: ${getStatusLabel(status.status)}${length}`;
  return (
    <div className={`detector-cell ${cls}`} role="img" aria-label={name} title={name}>
      {queued && (
        <div className="detector-cell-content queue-length">{status.queue_length}</div>
      )}
      {cls === "status-unknown" && (
        <div className="detector-cell-content queue-length">{UNKNOWN_MARK}</div>
      )}
    </div>
  );
}

function OtherQueues({ payload }: { payload: SetPayload | undefined }) {
  const text = payload?.text ?? {};
  const rows = Object.entries(text)
    .filter(([, v]) => String(v) !== "")
    .sort(([a], [b]) => a.localeCompare(b));
  return (
    <div className="other-queues-section">
      <div className="other-queues">
        <div className="detector-head">
          <h3>Other Queues</h3>
          <SetAge name="otherQueues" />
        </div>
        <table className="data-table">
          <thead>
            <tr>
              <th>Queue Name</th>
              <th>Queue Length</th>
            </tr>
          </thead>
          <tbody>
            {rows.map(([key, value]) => (
              <tr key={key}>
                <td>{key}</td>
                <td>{value}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

// Draws each detector cell as a polygon from its corner map, scaled to fit the
// (square) canvas. Ported from the original DetectorCanvas; redraws on status
// change and container resize.
function DetectorCanvas({
  map,
  workers,
}: {
  map: DetectorMap;
  workers: Record<string, WorkerStatus>;
}) {
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const containerRef = useRef<HTMLDivElement | null>(null);
  const [size, setSize] = useState(0);

  useEffect(() => {
    const el = containerRef.current;
    if (!el) return;
    const observer = new ResizeObserver(() => setSize(el.getBoundingClientRect().width));
    observer.observe(el);
    return () => observer.disconnect();
  }, []);

  // Bounds of the corner map (stable for a given map).
  const bounds = useMemo(() => {
    let minX = Infinity;
    let maxX = -Infinity;
    let minY = Infinity;
    let maxY = -Infinity;
    for (const det of Object.values(map)) {
      for (const corner of Object.values(det.corners)) {
        minX = Math.min(minX, corner[0]);
        maxX = Math.max(maxX, corner[0]);
        minY = Math.min(minY, corner[1]);
        maxY = Math.max(maxY, corner[1]);
      }
    }
    return { minX, maxX, minY, maxY };
  }, [map]);

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas || !size) return;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;
    const dpr = window.devicePixelRatio || 1;
    canvas.width = size * dpr;
    canvas.height = size * dpr;
    ctx.scale(dpr, dpr);

    const padding = size * 0.1;
    const { minX, maxX, minY, maxY } = bounds;
    const scale = Math.min(
      (size - 2 * padding) / (maxX - minX),
      (size - 2 * padding) / (maxY - minY),
    );
    const toX = (x: number) => (x - minX) * scale + padding;
    const toY = (y: number) => (maxY - y) * scale + padding;

    ctx.clearRect(0, 0, canvas.width, canvas.height);
    ctx.strokeStyle = "#374151";
    ctx.lineWidth = dpr;

    for (const [id, det] of Object.entries(map)) {
      const status: WorkerStatus = workers[id] ?? { status: "missing" };
      const { upperLeft, upperRight, lowerLeft, lowerRight } = det.corners;
      ctx.globalAlpha = 0.9;
      ctx.beginPath();
      ctx.moveTo(toX(upperLeft[0]), toY(upperLeft[1]));
      ctx.lineTo(toX(upperRight[0]), toY(upperRight[1]));
      ctx.lineTo(toX(lowerRight[0]), toY(lowerRight[1]));
      ctx.lineTo(toX(lowerLeft[0]), toY(lowerLeft[1]));
      ctx.closePath();
      ctx.fillStyle = getStatusColor(status.status);
      ctx.fill();
      ctx.stroke();

      ctx.globalAlpha = 1;
      // A queue's length on its red, or the mark that tells a status the
      // page doesn't know from the missing grey it is filled with.
      const queue = status.status === "queued" && status.queue_length;
      const unknown = getStatusClass(status.status) === "status-unknown";
      if (queue || unknown) {
        const cx = toX((upperLeft[0] + lowerRight[0]) / 2);
        const cy = toY((upperLeft[1] + lowerRight[1]) / 2);
        ctx.fillStyle = queue ? "white" : "#1a1a1a";
        ctx.font = "bold 14px Arial";
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.fillText(queue ? String(queue) : UNKNOWN_MARK, cx, cy);
      }
    }
  }, [map, workers, size, bounds]);

  // A polygon can't carry a title of its own, so the canvas says in words
  // what it shows as a whole: how many of its workers are in each state.
  const counts = new Map<string, number>();
  for (const id of Object.keys(map)) {
    const label = getStatusLabel(workers[id]?.status ?? "missing");
    counts.set(label, (counts.get(label) ?? 0) + 1);
  }
  const summary =
    "Workers by state: " + [...counts].map(([label, n]) => `${n} ${label}`).join(", ");

  return (
    <div
      ref={containerRef}
      className="detector-canvas"
      role="img"
      aria-label={summary}
      title={summary}
    >
      <canvas ref={canvasRef} />
    </div>
  );
}
