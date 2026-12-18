import { useSyncExternalStore } from "react";

// Light / dark / system theme, persisted to localStorage and applied as a
// data-theme attribute on <html> (the CSS in index.css keys both palettes off
// it). "system" follows the OS preference and tracks live changes to it. The
// no-flash boot script in index.html resolves the same stored value before
// React mounts; from then on the page is kept on it here.
//
// The choice lives in this module, not in the picker: the picker is on screen
// only while the menu is open, and the page has to go on following the OS
// (and a choice made in another tab) with the menu closed. The shell starts
// that with followTheme, once, for as long as the app is open; ThemeToggle
// only reads the choice and sets it.

export type ThemeMode = "light" | "dark" | "system";

const STORAGE_KEY = "rubintv-theme";

function readStored(): ThemeMode {
  try {
    const m = localStorage.getItem(STORAGE_KEY);
    if (m === "light" || m === "dark" || m === "system") return m;
  } catch {
    // localStorage unavailable (private mode / blocked) — fall through.
  }
  return "system";
}

// A choice that couldn't be saved (storage blocked or full), held so it still
// applies for the session. Null once a choice has been saved.
let unsaved: ThemeMode | null = null;

function currentMode(): ThemeMode {
  return unsaved ?? readStored();
}

// The OS dark-mode query, or null where matchMedia isn't available (older
// engines, jsdom). Callers treat null as "no system preference → light".
function darkQuery(): MediaQueryList | null {
  if (typeof window.matchMedia !== "function") return null;
  return window.matchMedia("(prefers-color-scheme: dark)");
}

// The concrete palette a mode resolves to right now.
function resolve(mode: ThemeMode): "light" | "dark" {
  if (mode !== "system") return mode;
  return darkQuery()?.matches ? "dark" : "light";
}

function apply(): void {
  document.documentElement.setAttribute("data-theme", resolve(currentMode()));
}

// Whoever shows the choice (the picker, while it is mounted).
const watchers = new Set<() => void>();

function watch(onChange: () => void): () => void {
  watchers.add(onChange);
  return () => {
    watchers.delete(onChange);
  };
}

// The choice has changed, here or in another tab: put the page on it and
// tell the picker.
function changed(): void {
  apply();
  for (const onChange of watchers) onChange();
}

export function setThemeMode(next: ThemeMode): void {
  try {
    localStorage.setItem(STORAGE_KEY, next);
    unsaved = null;
  } catch {
    // Persist is best-effort; the choice still applies for the session.
    unsaved = next;
  }
  changed();
}

/**
 * Keep the page on the chosen theme until the returned function is called:
 * apply it now, again when the OS setting flips (which only "system"
 * resolves differently for), and when another tab of the app changes the
 * choice, which reaches this one as a `storage` event.
 */
export function followTheme(): () => void {
  apply();
  const mq = darkQuery();
  const onStorage = (e: StorageEvent) => {
    // A null key is the whole store being cleared. The other tab's choice
    // is the later one, so it also takes the place of one held unsaved here.
    if (e.key !== null && e.key !== STORAGE_KEY) return;
    unsaved = null;
    changed();
  };
  mq?.addEventListener("change", apply);
  window.addEventListener("storage", onStorage);
  return () => {
    mq?.removeEventListener("change", apply);
    window.removeEventListener("storage", onStorage);
  };
}

/** The chosen mode and its setter, for the picker. */
export function useTheme(): [ThemeMode, (mode: ThemeMode) => void] {
  return [useSyncExternalStore(watch, currentMode), setThemeMode];
}
