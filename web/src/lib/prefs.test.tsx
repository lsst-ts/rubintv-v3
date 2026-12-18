import { act, renderHook } from "@testing-library/react";
import { useAutoHideTopbar, useDensity } from "./prefs";

// The NavMenu's per-browser prefs: read from localStorage, shared live between
// every reader. Picking them in the menu, and blocked storage, are covered in
// NavMenu.test; the table applying them, in the table tests.

beforeEach(() => localStorage.clear());

test("an unrecognised stored value reads as the default", () => {
  localStorage.setItem("rubintv.density", "spacious");
  localStorage.setItem("rubintv.autoHideTopbar", "maybe");
  const { result } = renderHook(() => [useDensity()[0], useAutoHideTopbar()[0]]);
  expect(result.current).toEqual(["regular", true]);
});

test("a change reaches every reader", () => {
  const a = renderHook(() => useAutoHideTopbar());
  const b = renderHook(() => useAutoHideTopbar());
  act(() => a.result.current[1](false));
  expect(b.result.current[0]).toBe(false);
});

test("a change holds for the tab when storage reads but won't take the write", () => {
  // Full storage: reads work, and still give the value from before, which
  // the pref used to snap back to.
  localStorage.setItem("rubintv.density", "regular");
  const full = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
    throw new DOMException("The quota has been exceeded.", "QuotaExceededError");
  });
  const a = renderHook(() => useDensity());
  const b = renderHook(() => useDensity());
  try {
    act(() => a.result.current[1]("compact"));
    expect(full).toHaveBeenCalled();
    expect(localStorage.getItem("rubintv.density")).toBe("regular");
    expect([a.result.current[0], b.result.current[0]]).toEqual([
      "compact",
      "compact",
    ]);
    // A reader that mounts later in the tab sees it too.
    expect(renderHook(() => useDensity()).result.current[0]).toBe("compact");
  } finally {
    full.mockRestore();
  }
  // Once a write gets through, storage is what's read again.
  act(() => a.result.current[1]("compact"));
  expect(localStorage.getItem("rubintv.density")).toBe("compact");
  localStorage.setItem("rubintv.density", "regular");
  expect(renderHook(() => useDensity()).result.current[0]).toBe("regular");
});
