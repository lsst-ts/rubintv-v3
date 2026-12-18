import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { api } from "../lib/api";
import { STALE } from "../lib/queryClient";
import { fmtGuideTime, guideIsBehind, useNow } from "../lib/useGuide";
import { ConfirmButton } from "./ConfirmButton";
import type { GuideStatus } from "../lib/types";
import "../guide/guide.css";

// The observing guide on the Status page: for each instrument, whether its
// background task is alive, when it last read ConsDB and what stopped it if
// something did. The guide's own page shows blocks, and a guide that has
// stopped goes on showing them; this is where that is seen. Admins can also
// have the guide read everything from ConsDB again.

type Health = "stopped" | "failing" | "loading" | "behind" | "current";

function healthOf(g: GuideStatus, now: number): Health {
  if (!g.running) return "stopped";
  if (g.error) return "failing";
  if (g.loading) return "loading";
  return guideIsBehind(g.checked_at, now) ? "behind" : "current";
}

const HEALTH_LABEL: Record<Health, string> = {
  stopped: "Stopped",
  failing: "Not updating",
  loading: "Reading ConsDB…",
  behind: "Behind",
  current: "Current",
};

// How often the box asks again: the backend reads ConsDB once a minute.
const REFRESH_MS = 60_000;

export function GuideHealth() {
  const now = useNow(30_000);
  const [feedback, setFeedback] = useState<{ ok: boolean; text: string } | null>(null);
  const status = useQuery({
    queryKey: ["guide", "status"],
    queryFn: api.guideStatus,
    refetchInterval: REFRESH_MS,
  });
  const guide = Array.isArray(status.data) ? status.data : [];
  const { data: admin } = useQuery({
    queryKey: ["adminStatus"],
    queryFn: api.adminStatus,
    staleTime: STALE.config,
    enabled: guide.length > 0,
  });
  // No guide on this deployment (or no answer yet): no box.
  if (guide.length === 0) return null;

  const rebuild = async () => {
    try {
      const res = await api.guideRebuild();
      setFeedback({ ok: res.ok, text: res.detail });
      void status.refetch();
    } catch {
      setFeedback({ ok: false, text: "Could not start the read." });
    }
  };

  return (
    <section className="guide-health" aria-label="Observing guide">
      <h2>
        <Link to="/guide">Observing guide</Link>
      </h2>
      <ul className="guide-health-list">
        {guide.map((g) => {
          const health = healthOf(g, now);
          return (
            <li key={g.instrument}>
              <span className="guide-health-name">{g.instrument.toUpperCase()}</span>{" "}
              <span className={`guide-health-state guide-health-state--${health}`}>
                {HEALTH_LABEL[health]}
              </span>
              <div className="guide-health-detail">
                {health === "stopped" && (
                  <p role="alert">
                    Its background task has ended, so nothing is updating it. Restart RubinTV.
                  </p>
                )}
                {g.error && <p role="alert">{g.error}</p>}
                <p>
                  {g.blocks.toLocaleString()} blocks from {g.exposures.toLocaleString()} exposures
                </p>
                <p>ConsDB last read: {fmtGuideTime(g.checked_at) || "not yet"}</p>
                <p>Older nights last read in full: {fmtGuideTime(g.swept_at) || "not yet"}</p>
              </div>
            </li>
          );
        })}
      </ul>
      {admin?.is_admin && (
        <div className="guide-health-action">
          <ConfirmButton
            label="Read the guide from ConsDB again"
            confirmLabel="Read again — confirm?"
            onConfirm={rebuild}
          />
          <p className="guide-health-note">
            Older nights are read again once a day as it is. The blocks stay up while it reads.
          </p>
          {feedback && (
            <p role={feedback.ok ? "status" : "alert"} className="guide-health-note">
              {feedback.text}
            </p>
          )}
        </div>
      )}
    </section>
  );
}
