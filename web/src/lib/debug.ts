// Lightweight opt-in debug logging. Enable in the browser console with:
//   localStorage.setItem("rubintv:debug", "1")  (then reload)
// and disable by removing the key. Off by default so production is quiet.

// Read once, as this module loads. Where site storage is blocked (or there is
// none) just naming `localStorage` throws, and the socket imports this file,
// so unguarded the whole app failed to start for the sake of a debug flag.
function flagSet(): boolean {
  try {
    return localStorage.getItem("rubintv:debug") === "1";
  } catch {
    return false;
  }
}

const ENABLED = flagSet();

export function debugLog(scope: string, ...args: unknown[]): void {
  if (ENABLED) {
    console.debug(`[rubintv:${scope}]`, ...args);
  }
}
