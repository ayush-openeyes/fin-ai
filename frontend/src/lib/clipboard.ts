/**
 * Copy text, also on plain-HTTP pages. navigator.clipboard only exists in a
 * secure context (HTTPS or localhost), so on http:// it is undefined and a
 * bare `navigator.clipboard.writeText` throws before anything is copied.
 * Falls back to a hidden textarea + execCommand("copy"), which browsers still
 * allow inside a click. Resolves to whether the text was actually copied.
 */
export async function copyText(text: string): Promise<boolean> {
  if (typeof navigator !== "undefined" && navigator.clipboard && window.isSecureContext) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      // Permission denied or not focused: try the fallback below.
    }
  }
  if (typeof document === "undefined") return false;
  const area = document.createElement("textarea");
  area.value = text;
  area.setAttribute("readonly", "");
  area.style.position = "fixed";
  area.style.top = "-1000px";
  area.style.opacity = "0";
  document.body.appendChild(area);
  const previous = document.activeElement as HTMLElement | null;
  area.select();
  let ok = false;
  try {
    ok = document.execCommand("copy");
  } catch {
    ok = false;
  }
  document.body.removeChild(area);
  previous?.focus?.();
  return ok;
}
