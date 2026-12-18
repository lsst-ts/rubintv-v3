import { useEffect, useRef } from "react";
import { createPortal } from "react-dom";
import { useDismiss } from "../lib/useDismiss";

// Modal showing a metadata cell's key/value pairs. Some metadata values are
// JSON objects (or arrays) rather than scalars; the table renders a small
// foldout button for them and opens this dialog on click. Mirrors the old
// app's cell-dict modal: a table of every entry, with the DISPLAY_VALUE key
// (used only as the button label) omitted from the body.
//
// Dismisses on outside click or Escape (shared useDismiss), and is rendered
// through a portal so the fixed overlay isn't clipped by the scrolling table.
// It takes focus when it opens, keeps Tab inside, and hands focus back.
export function CellModal({
  header,
  data,
  onClose,
}: {
  header: string;
  data: Record<string, unknown> | unknown[];
  onClose: () => void;
}) {
  const ref = useRef<HTMLDivElement | null>(null);
  useDismiss(true, ref, onClose);
  // Focus moves into the dialog while it is up, so the keys go to it and not
  // to the table behind (which scrolls on arrows and Page Up/Down unless a
  // dialog has focus), and goes back to where it was after.
  const closeRef = useRef<HTMLButtonElement | null>(null);
  useEffect(() => {
    const before = document.activeElement;
    closeRef.current?.focus();
    return () => {
      if (before instanceof HTMLElement) before.focus();
    };
  }, []);

  const entries = Array.isArray(data)
    ? data.map((v, i) => [String(i), v] as const)
    : Object.entries(data).filter(([k]) => k !== "DISPLAY_VALUE");

  return createPortal(
    <div className="cell-modal-backdrop">
      <div
        className="cell-modal"
        ref={ref}
        role="dialog"
        aria-modal="true"
        // Focusable, so a click on the dialog's text leaves focus in it.
        tabIndex={-1}
        // The close button is the one control here, so Tab has nowhere else
        // to go inside: without this it went on to the page behind.
        onKeyDown={(e) => {
          if (e.key !== "Tab") return;
          e.preventDefault();
          closeRef.current?.focus();
        }}
      >
        <div className="cell-modal-head">
          <span className="cell-modal-title">{header}</span>
          <button
            ref={closeRef}
            type="button"
            className="cell-modal-close"
            onClick={onClose}
            aria-label="Close"
          >
            ×
          </button>
        </div>
        <table className="cell-dict">
          <tbody>
            {entries.map(([key, value]) => (
              <tr key={key}>
                <th className="key">{key}</th>
                <td className="value">
                  {value === null || typeof value === "object"
                    ? JSON.stringify(value)
                    : String(value)}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>,
    document.body,
  );
}
