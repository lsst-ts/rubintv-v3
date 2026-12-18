import { act, fireEvent, render, screen } from "@testing-library/react";
import { followTheme, setThemeMode } from "../lib/useTheme";
import { ThemeToggle } from "./ThemeToggle";

// The theme picker and the store behind it (lib/useTheme): the chosen mode is
// saved, applied to <html data-theme>, and in "system" mode follows the OS
// setting live, whether or not the picker is on screen. Storage can be
// unavailable (private mode), which must never break it.

const KEY = "rubintv-theme";
const realMatchMedia = window.matchMedia;

// A controllable prefers-color-scheme query: `setDark` flips the OS setting and
// notifies whoever is listening, as a real MediaQueryList does.
function stubOsTheme(dark: boolean) {
  const listeners = new Set<() => void>();
  const mq = {
    matches: dark,
    addEventListener: (_: string, fn: () => void) => listeners.add(fn),
    removeEventListener: (_: string, fn: () => void) => listeners.delete(fn),
  };
  window.matchMedia = (() => mq) as unknown as typeof window.matchMedia;
  return {
    listeners,
    setDark(next: boolean) {
      mq.matches = next;
      listeners.forEach((fn) => fn());
    },
  };
}

const theme = () => document.documentElement.getAttribute("data-theme");
const pressed = (name: string) =>
  screen.getByRole("button", { name }).getAttribute("aria-pressed");

// The app as far as the theme goes: the shell following the choice for as
// long as the page is open, and the picker, which the menu shows and takes
// away again.
let stopFollowing: () => void = () => {};
function open() {
  stopFollowing = followTheme();
  return render(<ThemeToggle />);
}

// The browser tells every other tab of the app when one changes storage.
const storedElsewhere = (key: string | null) =>
  act(() => {
    window.dispatchEvent(new StorageEvent("storage", { key }));
  });

beforeEach(() => {
  // A choice the last test couldn't save is still held; a saved one lets go.
  setThemeMode("system");
  localStorage.clear();
  document.documentElement.removeAttribute("data-theme");
});

afterEach(() => {
  stopFollowing();
  window.matchMedia = realMatchMedia;
  vi.restoreAllMocks();
});

test("with nothing saved it follows the system, which defaults to light", () => {
  open();
  expect(pressed("System theme")).toBe("true");
  expect(pressed("Light theme")).toBe("false");
  expect(theme()).toBe("light");
});

test("picking a theme applies it and remembers it for the next visit", () => {
  const { unmount } = open();
  fireEvent.click(screen.getByRole("button", { name: "Dark theme" }));
  expect(theme()).toBe("dark");
  expect(pressed("Dark theme")).toBe("true");
  expect(localStorage.getItem(KEY)).toBe("dark");
  unmount();
  stopFollowing();

  // The next page load starts from the saved choice.
  document.documentElement.removeAttribute("data-theme");
  open();
  expect(pressed("Dark theme")).toBe("true");
  expect(theme()).toBe("dark");
});

test("an unrecognised saved value falls back to the system theme", () => {
  localStorage.setItem(KEY, "sepia");
  open();
  expect(pressed("System theme")).toBe("true");
});

test("system mode resolves the OS dark setting and tracks it live", () => {
  const os = stubOsTheme(true);
  open();
  expect(theme()).toBe("dark");

  act(() => os.setDark(false));
  expect(theme()).toBe("light");
  act(() => os.setDark(true));
  expect(theme()).toBe("dark");
});

test("the page goes on following the OS once the picker is gone", () => {
  // The picker is on screen only while the menu is open; a tab left on
  // "System" since the afternoon must still turn dark when the OS does.
  const os = stubOsTheme(false);
  const { unmount } = open();
  expect(theme()).toBe("light");
  unmount();

  act(() => os.setDark(true));
  expect(theme()).toBe("dark");

  // Until the app itself is gone.
  stopFollowing();
  expect(os.listeners.size).toBe(0);
});

test("an explicit choice stops following the OS", () => {
  const os = stubOsTheme(false);
  open();

  fireEvent.click(screen.getByRole("button", { name: "Light theme" }));
  act(() => os.setDark(true));
  expect(theme()).toBe("light");
});

test("a choice made in another tab reaches this one", () => {
  open();
  expect(theme()).toBe("light");

  localStorage.setItem(KEY, "dark");
  storedElsewhere(KEY);
  expect(theme()).toBe("dark");
  expect(pressed("Dark theme")).toBe("true");

  // Another key's change is not about the theme.
  localStorage.setItem(KEY, "light");
  storedElsewhere("rubintv.density");
  expect(theme()).toBe("dark");

  // The whole store cleared: back to the system's.
  localStorage.clear();
  storedElsewhere(null);
  expect(theme()).toBe("light");
  expect(pressed("System theme")).toBe("true");
});

test("without matchMedia the system theme is light", () => {
  // @ts-expect-error - simulating an engine without matchMedia.
  window.matchMedia = undefined;
  open();
  expect(theme()).toBe("light");
});

test("blocked storage neither breaks reading nor choosing a theme", () => {
  vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
    throw new Error("blocked");
  });
  vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
    throw new Error("blocked");
  });
  open();
  expect(pressed("System theme")).toBe("true");

  fireEvent.click(screen.getByRole("button", { name: "Dark theme" }));
  expect(theme()).toBe("dark");
  expect(pressed("Dark theme")).toBe("true");
});

test("a choice that can't be saved holds until another tab makes one", () => {
  // Storage that reads but won't write, as when it is full.
  vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
    throw new Error("full");
  });
  open();
  fireEvent.click(screen.getByRole("button", { name: "Dark theme" }));
  expect(theme()).toBe("dark");
  expect(pressed("Dark theme")).toBe("true");
  expect(localStorage.getItem(KEY)).toBeNull();

  vi.restoreAllMocks();
  localStorage.setItem(KEY, "light");
  storedElsewhere(KEY);
  expect(theme()).toBe("light");
  expect(pressed("Light theme")).toBe("true");
});
