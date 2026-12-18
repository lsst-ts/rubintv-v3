import { useEffect, useRef, useState } from "react";

// How long the confirm button takes no press after it appears. It appears
// where the button that armed it was, so without this the second click of a
// double-click, or the repeat of a held key, would land on it and confirm.
export const CONFIRM_SETTLE_MS = 500;

// How long an armed confirm waits to be pressed before it reverts by itself,
// so one armed and forgotten isn't confirmed by a stray click much later.
export const CONFIRM_REVERT_MS = 10_000;

// A button that requires a second click to confirm before firing — used for
// destructive admin actions (flush cache, flush redis, reset head node). The
// confirm step is inline (no modal) so it works in any context and is easy to
// test; the button is replaced by a confirm button and a Cancel button, and
// comes back on Cancel, on Escape, once the action has run, or after
// CONFIRM_REVERT_MS with neither pressed.
//
// The second press has to be a deliberate one. The confirm button ignores
// presses for its first CONFIRM_SETTLE_MS, and focus goes to Cancel, so a
// held Enter that armed the button cancels it again rather than confirm.
export function ConfirmButton({
  label,
  confirmLabel = "Confirm?",
  onConfirm,
  danger = false,
  disabled = false,
}: {
  label: string;
  confirmLabel?: string;
  onConfirm: () => void | Promise<void>;
  danger?: boolean;
  disabled?: boolean;
}) {
  const [armed, setArmed] = useState(false);
  const [busy, setBusy] = useState(false);
  // Whether the confirm button has been up long enough to take a press.
  const settled = useRef(false);

  // Not while the action runs: it is past confirming, and reverting then
  // would bring the arming button back with the action still under way.
  useEffect(() => {
    if (!armed || busy) return;
    const settle = setTimeout(() => {
      settled.current = true;
    }, CONFIRM_SETTLE_MS);
    const revert = setTimeout(() => setArmed(false), CONFIRM_REVERT_MS);
    return () => {
      clearTimeout(settle);
      clearTimeout(revert);
    };
  }, [armed, busy]);

  const arm = () => {
    settled.current = false;
    setArmed(true);
  };

  const fire = async () => {
    if (!settled.current) return;
    setBusy(true);
    try {
      await onConfirm();
    } finally {
      setBusy(false);
      setArmed(false);
    }
  };

  if (armed) {
    const cancel = () => setArmed(false);
    return (
      <span
        className="confirm-group"
        // Esc cancels the pending confirm (ignored while the action is firing).
        onKeyDown={(e) => {
          if (e.key === "Escape" && !busy) {
            e.stopPropagation();
            cancel();
          }
        }}
      >
        <button
          type="button"
          className={danger ? "confirm-yes danger" : "confirm-yes"}
          onClick={fire}
          // The action can become unavailable while the confirm is armed
          // (Redis going down), as it can before.
          disabled={busy || disabled}
        >
          {busy ? "Working…" : confirmLabel}
        </button>
        <button
          type="button"
          className="confirm-no"
          onClick={cancel}
          disabled={busy}
          // Focus Cancel on arm, not the confirm button: Esc then reaches
          // this group's handler, and Enter or Space cancels.
          autoFocus
        >
          Cancel
        </button>
      </span>
    );
  }

  return (
    <button
      type="button"
      className={danger ? "danger" : ""}
      onClick={arm}
      disabled={disabled}
    >
      {label}
    </button>
  );
}
