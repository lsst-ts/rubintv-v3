import { useState } from "react";
import { CopyIcon, CheckIcon } from "./Icons";

// A small button that copies a given string to the clipboard and briefly
// confirms. Used for per-row "copy row" (a filled copy_row_template, e.g. a
// dataId string). Clipboard access can be blocked (insecure context /
// permissions), so we swallow the error rather than throwing.
//
// `icon` renders just the copy glyph ("Copy row" kept as the accessible
// name), as the dense camera table does; nothing uses the default text mode
// at present.
export function CopyButton({ text, icon = false }: { text: string; icon?: boolean }) {
  const [copied, setCopied] = useState(false);

  const onClick = async () => {
    try {
      await navigator.clipboard.writeText(text);
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    } catch {
      // Clipboard blocked; leave the button quiet.
    }
  };

  if (icon) {
    // The name stays "Copy row"; the tooltip shows what will be copied
    // (the filled template) so a hover still reveals it, as in text mode.
    return (
      <button
        type="button"
        className={"copy-row action-link" + (copied ? " copied" : "")}
        onClick={onClick}
        aria-label="Copy row"
        title={copied ? "Copied!" : text}
      >
        {copied ? <CheckIcon /> : <CopyIcon />}
      </button>
    );
  }

  return (
    <button type="button" className="copy-row" onClick={onClick} title={text}>
      {copied ? "Copied!" : "Copy row"}
    </button>
  );
}
