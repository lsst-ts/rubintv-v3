import { useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { api } from "./api";
import { STALE } from "./queryClient";
import type { GuideConfigOut } from "./types";

// The observing-block guide's configuration: whether this deployment has a
// ConsDB to build it from, and which instruments it covers. Static for the
// process lifetime, like locations. Shared by the nav drawer, the Home page's
// Apps section (both show the link as useGuideLink says) and the Guide view.
export function useGuideConfig(): GuideConfigOut | undefined {
  const { data } = useQuery({
    queryKey: ["guide", "config"],
    queryFn: api.guideConfig,
    staleTime: STALE.config,
  });
  return data;
}

// Whether to offer the link to the guide. Yes when it is on; and yes when
// the deployment asked for it but a setting can't be used (`error`), so that
// the page stays where people look for it and says it is switched off. A
// link that vanished would read as a guide this deployment never had. No
// only when no ConsDB was configured, or before the answer arrives.
export function useGuideLink(): boolean {
  const config = useGuideConfig();
  return Boolean(config?.enabled || config?.error);
}

// How long after ConsDB was last read successfully the guide counts as
// behind. The backend reads once a minute and a failed read sets an error of
// its own, so this only catches a guide that has gone quiet without one: a
// read that hangs, or a task that has stopped. Shown only then; a clock on
// the page all the time reads as a refresh rate.
export const GUIDE_BEHIND_MS = 5 * 60_000;

export function guideIsBehind(checkedAt: string | null | undefined, now: number): boolean {
  if (!checkedAt) return false; // not read yet: loading, or about to be
  const at = new Date(checkedAt).getTime();
  return !isNaN(at) && now - at > GUIDE_BEHIND_MS;
}

// "2025-04-13 03:00 UTC", or "" for no time.
export function fmtGuideTime(iso: string | null | undefined): string {
  if (!iso) return "";
  const d = new Date(iso);
  return isNaN(d.getTime()) ? "" : d.toISOString().slice(0, 16).replace("T", " ") + " UTC";
}

// The time, re-read every `everyMs`, so that "behind" appears on a page
// whose data has stopped changing: nothing else would draw it again.
export function useNow(everyMs: number): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), everyMs);
    return () => clearInterval(timer);
  }, [everyMs]);
  return now;
}
