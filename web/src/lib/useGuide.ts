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
