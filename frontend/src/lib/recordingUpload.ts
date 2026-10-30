import { getApiBaseUrl } from "@/lib/apiConfig";

/**
 * Uploads one interview recording to this server while it is being made:
 * each MediaRecorder chunk (every 10 s) is POSTed in order to
 * /interview/{session}/recordings/{kind}/chunk?seq=N, so a closed tab or a
 * dropped connection loses seconds, not the interview. Sequential, with
 * retries; it never throws into the interview — a failed upload is logged.
 */
export type RecordingKind = "camera" | "screen";

const RETRIES = 3;

export class RecordingUploader {
  private seq = 0;
  private queue: Promise<void> = Promise.resolve();
  private failed = false;

  constructor(
    private readonly sessionId: string,
    private readonly kind: RecordingKind,
    private readonly mimeType: string,
  ) {}

  private url(path: string) {
    return `${getApiBaseUrl()}/api/v1/interview/${this.sessionId}/recordings/${this.kind}/${path}`;
  }

  /** Queue one chunk; chunks are sent strictly in the order pushed. */
  push(chunk: Blob) {
    if (chunk.size === 0) return;
    const seq = this.seq++;
    this.queue = this.queue.then(() => this.send(seq, chunk));
  }

  private async send(seq: number, chunk: Blob) {
    if (this.failed) return; // a chunk is missing: later ones would be refused
    for (let attempt = 0; attempt < RETRIES; attempt++) {
      try {
        const res = await fetch(this.url(`chunk?seq=${seq}`), {
          method: "POST",
          headers: { "Content-Type": this.mimeType },
          body: chunk,
        });
        if (res.ok) return;
        if (res.status < 500 && res.status !== 429) break; // refused; retrying won't help
      } catch {
        // network blip: retry below
      }
      await new Promise((r) => setTimeout(r, 1000 * (attempt + 1)));
    }
    this.failed = true;
    console.error(`[Recording] ${this.kind} chunk ${seq} could not be uploaded; recording stopped here.`);
  }

  /** After the last chunk: mark the recording complete or (left early) incomplete. */
  finish(complete: boolean): Promise<void> {
    this.queue = this.queue.then(async () => {
      if (this.seq === 0) return;
      try {
        await fetch(this.url(`finish?complete=${complete}`), { method: "POST", keepalive: true });
      } catch (err) {
        console.error(`[Recording] could not finish the ${this.kind} recording`, err);
      }
    });
    return this.queue;
  }
}
