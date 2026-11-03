/**
 * Save an interview or call transcript as a plain-text file. Built in the
 * browser from the transcript already on screen, so it works for anyone who
 * can see it and needs no extra request.
 */
export type TranscriptLine = { speaker: string; text: string };

export function transcriptText(header: [string, string | null | undefined][], lines: TranscriptLine[]): string {
  const head = header.filter(([, v]) => v).map(([k, v]) => `${k}: ${v}`);
  const body = lines.map((l) => `${l.speaker}:\n${(l.text || "").trim()}\n`);
  return [...head, head.length ? "" : null, "Transcript", "----------", "", ...body]
    .filter((x) => x !== null)
    .join("\n");
}

/** "transcript-dana-lee-2026-11-03.txt" */
export function transcriptFilename(who: string | null | undefined, when?: string | null): string {
  const slug = (who || "candidate").toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "") || "candidate";
  const day = (when ? new Date(when) : new Date()).toISOString().slice(0, 10);
  return `transcript-${slug}-${day}.txt`;
}

export function downloadTranscript(filename: string, text: string): void {
  const url = URL.createObjectURL(new Blob([text], { type: "text/plain;charset=utf-8" }));
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
