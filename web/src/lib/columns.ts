// Per-camera metadata column visibility and order, persisted to localStorage.
// The per-camera `metadata_columns` config is the default-visible set; every
// other key seen in the metadata is a column too but hidden until added.
// Returns the ordered visible set, a toggle, and bulk actions.
//
// Ordering: columns the user turns on in the picker are appended to the table
// in the order they were checked (re-checking moves a column to the end).
// Columns the user has never touched keep their config/data order at the front.

import {
  useCallback,
  useEffect,
  useEffectEvent,
  useMemo,
  useRef,
  useState,
} from "react";

function storageKey(location: string, camera: string): string {
  return `rubintv.columns.${location}.${camera}`;
}

// Read a stored array-of-strings, tolerating corruption. A parse error OR a
// value that parsed to a non-array (schema drift, another tool writing the key)
// both return null — without the isArray guard a parsed object would later blow
// up `new Set(order)` / `.filter(...)` and crash the whole table on every
// render for that camera until localStorage is cleared by hand.
function readStringArray(storageKey: string): string[] | null {
  try {
    const raw = localStorage.getItem(storageKey);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    return Array.isArray(parsed)
      ? parsed.filter((x): x is string => typeof x === "string")
      : null;
  } catch {
    return null;
  }
}

// Sibling key holding the pick order (an array of column names in the sequence
// the user checked them). Kept separate from the hidden-set key so old prefs
// that predate ordering still load unchanged (they just have no saved order).
function orderKey(location: string, camera: string): string {
  return `rubintv.columns.${location}.${camera}.order`;
}

// Order the visible columns. Columns present in `order` (either turned on via
// the picker or placed by a drag) come in that explicit sequence; columns not
// yet in `order` — config defaults/locked columns the user hasn't touched, or a
// column that only just streamed in — keep their config/data position in `all`,
// ahead of the explicitly-ordered set. After a full drag-reorder every visible
// column but the locked ones is in `order`, so the list follows the dragged
// sequence behind the locked columns, and only a newly-appearing column would
// (briefly) sort to the front until dragged.
function orderVisible(
  all: string[],
  hidden: Set<string>,
  order: string[],
): string[] {
  const picked = new Set(order);
  const untouched = all.filter((c) => !hidden.has(c) && !picked.has(c));
  const inOrder = order.filter((c) => all.includes(c) && !hidden.has(c));
  return [...untouched, ...inOrder];
}

// The hidden set that shows only `defaults` out of `all`. Locked columns —
// configured per-camera via `locked_columns`, always shown and not hideable —
// are never placed in the hidden set.
function defaultHidden(
  all: string[],
  defaults: string[],
  locked: Set<string>,
): Set<string> {
  const shown = new Set(defaults);
  return new Set(all.filter((c) => !shown.has(c) && !locked.has(c)));
}

export function useColumnPrefs(
  location: string,
  camera: string,
  all: string[],
  defaults: string[],
  // Columns that are always shown when present and can't be hidden. The picker
  // still lists them (checked + disabled), mirroring the old app where
  // "Retrieval fails" appeared ghosted-out.
  lockedColumns: string[] = [],
) {
  const key = storageKey(location, camera);
  const okey = orderKey(location, camera);
  // Memoize the lookup set so its identity is stable across renders (the array
  // arrives fresh from the API payload each time): it is rebuilt from the
  // array's contents, written out as a string, when those change.
  const lockedKey = JSON.stringify(lockedColumns);
  const locked = useMemo(
    () => new Set(JSON.parse(lockedKey) as string[]),
    [lockedKey],
  );

  // Whether the user has an explicit saved preference. Without one, the visible
  // set tracks the configured defaults (so newly-streamed default columns show,
  // and non-default columns stay hidden) rather than a frozen snapshot.
  const hasSaved = useRef<boolean>(false);
  const [hidden, setHidden] = useState<Set<string>>(() => {
    const saved = readStringArray(key);
    if (saved !== null) {
      hasSaved.current = true;
      // Drop any locked columns a stale pref may carry — never hidden.
      return new Set(saved.filter((c) => !locked.has(c)));
    }
    return defaultHidden(all, defaults, locked);
  });

  // The pick order (columns the user has turned on, in check sequence). Loaded
  // from its sibling key; absent for prefs that predate ordering, in which case
  // it stays empty and every visible column keeps its config/data order.
  const [order, setOrder] = useState<string[]>(() => readStringArray(okey) ?? []);

  // Reload prefs from storage when the camera changes. The :location/:camera
  // route does NOT remount this component on a param-only navigation, so
  // without this the next camera would inherit the previous camera's hidden set
  // and order — and its first toggle/drag would persist THAT data under the new
  // camera's key, corrupting it. Keyed on the storage keys so it fires exactly
  // when the camera (or location) changes.
  // An effect event, so the reload reads the column lists as they are now
  // without running again each time one of them changes.
  const reload = useEffectEvent(() => {
    const savedHidden = readStringArray(key);
    hasSaved.current = savedHidden !== null;
    setHidden(
      savedHidden !== null
        ? new Set(savedHidden.filter((c) => !locked.has(c)))
        : defaultHidden(all, defaults, locked),
    );
    setOrder(readStringArray(okey) ?? []);
  });
  const firstRun = useRef(true);
  useEffect(() => {
    if (firstRun.current) {
      // The initializers already loaded the mount camera; don't redo it.
      firstRun.current = false;
      return;
    }
    reload();
  }, [key, okey]);

  // Until the user customises, keep hidden = (all − defaults) as both lists
  // settle (config + metadata arrive after mount).
  // Both lists arrive as new arrays on every render, so the effect goes by
  // their contents, written out as strings.
  const allKey = JSON.stringify(all);
  const defaultsKey = JSON.stringify(defaults);
  useEffect(() => {
    if (hasSaved.current) return;
    setHidden(
      defaultHidden(
        JSON.parse(allKey) as string[],
        JSON.parse(defaultsKey) as string[],
        locked,
      ),
    );
  }, [allKey, defaultsKey, locked]);

  // Persist only once the user has actively changed something, so we never
  // freeze the auto-default into storage and stop tracking new default columns.
  const persist = useCallback(
    (next: Set<string>) => {
      hasSaved.current = true;
      try {
        localStorage.setItem(key, JSON.stringify([...next]));
      } catch {
        // ignore quota / disabled storage
      }
    },
    [key],
  );
  const persistOrder = useCallback(
    (next: string[]) => {
      try {
        localStorage.setItem(okey, JSON.stringify(next));
      } catch {
        // ignore quota / disabled storage
      }
    },
    [okey],
  );

  const toggle = useCallback(
    (col: string) => {
      if (locked.has(col)) return; // can't hide locked columns
      // A column currently in `hidden` is being turned ON; otherwise OFF.
      // Derive this from the current set (not from inside the updater, which
      // must stay pure and can run twice in Strict Mode) so the order update
      // agrees with the visibility update.
      const turningOn = hidden.has(col);
      setHidden((prev) => {
        const next = new Set(prev);
        if (next.has(col)) next.delete(col);
        else next.add(col);
        persist(next);
        return next;
      });
      // Turning a column on appends it to the pick order (moving it to the end
      // if it was already there); turning it off drops it. This is what makes
      // the table order follow the sequence the user checked columns in.
      setOrder((prev) => {
        const rest = prev.filter((c) => c !== col);
        const next = turningOn ? [...rest, col] : rest;
        persistOrder(next);
        return next;
      });
    },
    [hidden, persist, persistOrder, locked],
  );

  // Bulk actions over the known column set. Each also resets the pick order so
  // the table falls back to config/data order — a bulk op expresses no per-
  // column sequence, so keeping a stale order would scatter the result.
  const showAll = useCallback(() => {
    setHidden((prev) => {
      const next = new Set(prev);
      for (const c of all) next.delete(c);
      persist(next);
      return next;
    });
    setOrder([]);
    persistOrder([]);
  }, [all, persist, persistOrder]);
  const hideAll = useCallback(() => {
    setHidden((prev) => {
      const next = new Set(prev);
      for (const c of all) if (!locked.has(c)) next.add(c);
      persist(next);
      return next;
    });
    setOrder([]);
    persistOrder([]);
  }, [all, persist, persistOrder, locked]);
  // Reset restores the configured defaults (show metadata_columns, hide rest)
  // in their config order.
  const reset = useCallback(() => {
    const next = defaultHidden(all, defaults, locked);
    persist(next);
    setHidden(next);
    setOrder([]);
    persistOrder([]);
  }, [all, defaults, persist, persistOrder, locked]);

  // Reorder the visible columns to `next` (a full ordered list of the currently
  // visible column names, e.g. after a drag). This pins the whole visible set
  // into an explicit order — including config-default columns that until now
  // floated at the front in config order — so a drag anywhere sticks. Only
  // names that are actually known (`all`) and visible are kept; the persisted
  // `order` becomes exactly that list. Locked columns aren't reorderable, so
  // they stay out of `order` and keep their up-front config position.
  const reorder = useCallback(
    (next: string[]) => {
      const cleaned = next.filter(
        (c) => all.includes(c) && !hidden.has(c) && !locked.has(c),
      );
      setOrder(cleaned);
      persistOrder(cleaned);
      // A drag is an explicit customisation; make sure the visibility pref is
      // persisted too so a later default-tracking effect doesn't override it.
      hasSaved.current = true;
    },
    [all, hidden, locked, persistOrder],
  );

  // Memoize so `visible`'s identity only changes when the column set, the
  // hidden set, or the pick order actually change — not on every parent
  // render. A fresh array here cascades into the camera table's `columns` memo
  // and re-runs the angled-header measurement (a full reflow over every <th>)
  // on unrelated state changes, e.g. opening the column picker.
  const visible = useMemo(
    () => orderVisible(all, hidden, order),
    [all, hidden, order],
  );
  return { visible, hidden, locked, toggle, reorder, showAll, hideAll, reset };
}
