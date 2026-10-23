import { useCallback, useEffect, useRef, useState } from "react";
import { getApiBaseUrl } from "@/lib/apiConfig";

/**
 * AI screen check: while the candidate shares their screen, one frame every
 * 10 seconds goes to POST /screening/screen-check, where a vision model looks
 * for signs of cheating (an AI assistant, a search for the answer, pasted
 * answers, outside help). Results are stored server-side for HR; the room
 * only learns whether a frame was flagged.
 *
 * Follows useProctoring's rules: needs a real invite session (sessionId),
 * never blocks or breaks the interview, and stops on its own when the
 * candidate stops sharing or the interview ends.
 */

const INTERVAL_MS = 10_000;
const FIRST_FRAME_DELAY_MS = 2_000;
const MAX_EDGE = 1280;
const JPEG_QUALITY = 0.7;

export type ScreenCheckStatus = "off" | "active" | "stopped" | "error";

export interface ScreenCheckState {
  status: ScreenCheckStatus;
  checks: number;
  flagged: number;
  /** Label of the most recent flag, e.g. "AI assistant on screen". */
  lastFlagLabel: string | null;
  lastFlagAt: number | null;
  /** True for a few seconds after a flag, for an in-room notice. */
  alertActive: boolean;
}

const ALERT_MS = 6_000;
const INITIAL: ScreenCheckState = {
  status: "off",
  checks: 0,
  flagged: 0,
  lastFlagLabel: null,
  lastFlagAt: null,
  alertActive: false,
};

interface Options {
  sessionId?: string;
  /** The live getDisplayMedia() stream, if the candidate is sharing. */
  getStream: () => MediaStream | null;
  /** The answer (0-based) in progress right now. */
  getTurnIndex: () => number;
  /** Browser events (e.g. "paste_attempt") since the previous frame. */
  takeRecentEvents: () => string[];
}

export function useScreenCheck({ sessionId, getStream, getTurnIndex, takeRecentEvents }: Options) {
  const [state, setState] = useState<ScreenCheckState>(INITIAL);
  const timerRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const firstRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const videoRef = useRef<HTMLVideoElement | null>(null);
  const inFlightRef = useRef(false);
  const alertTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const stop = useCallback((status: ScreenCheckStatus = "stopped") => {
    if (timerRef.current) clearInterval(timerRef.current);
    if (firstRef.current) clearTimeout(firstRef.current);
    if (alertTimerRef.current) clearTimeout(alertTimerRef.current);
    timerRef.current = null;
    firstRef.current = null;
    if (videoRef.current) {
      videoRef.current.srcObject = null;
      videoRef.current = null;
    }
    setState((s) => (s.status === "active" ? { ...s, status } : s));
  }, []);

  const capture = useCallback(async () => {
    const stream = getStream();
    const track = stream?.getVideoTracks()[0];
    const video = videoRef.current;
    if (!sessionId || !track || track.readyState === "ended" || !video) {
      stop();
      return;
    }
    if (inFlightRef.current || video.videoWidth === 0) return; // previous frame still being checked
    inFlightRef.current = true;
    try {
      const scale = Math.min(1, MAX_EDGE / Math.max(video.videoWidth, video.videoHeight));
      const canvas = document.createElement("canvas");
      canvas.width = Math.round(video.videoWidth * scale);
      canvas.height = Math.round(video.videoHeight * scale);
      canvas.getContext("2d")?.drawImage(video, 0, 0, canvas.width, canvas.height);
      const blob = await new Promise<Blob | null>((resolve) => canvas.toBlob(resolve, "image/jpeg", JPEG_QUALITY));
      if (!blob) return;
      const form = new FormData();
      form.append("session_id", sessionId);
      form.append("frame", blob, "frame.jpg");
      form.append("turn_index", String(getTurnIndex()));
      form.append("signals", JSON.stringify({ events: takeRecentEvents() }));
      const res = await fetch(`${getApiBaseUrl()}/api/v1/screening/screen-check`, { method: "POST", body: form });
      if (res.status === 409 || res.status === 404) {
        stop(); // interview over / no such session
        return;
      }
      if (!res.ok) return; // 429 (too soon) or a transient failure: try the next frame
      const body = (await res.json()) as { flagged?: boolean; label?: string | null };
      setState((s) => ({
        ...s,
        checks: s.checks + 1,
        flagged: s.flagged + (body.flagged ? 1 : 0),
        lastFlagLabel: body.flagged ? body.label ?? "Possible integrity issue" : s.lastFlagLabel,
        lastFlagAt: body.flagged ? Date.now() : s.lastFlagAt,
        alertActive: body.flagged ? true : s.alertActive,
      }));
      if (body.flagged) {
        if (alertTimerRef.current) clearTimeout(alertTimerRef.current);
        alertTimerRef.current = setTimeout(() => setState((s) => ({ ...s, alertActive: false })), ALERT_MS);
      }
    } catch (err) {
      console.warn("Screen check frame failed", err);
    } finally {
      inFlightRef.current = false;
    }
  }, [sessionId, getStream, getTurnIndex, takeRecentEvents, stop]);

  const start = useCallback(async () => {
    const stream = getStream();
    if (!sessionId || !stream || timerRef.current) return;
    try {
      const video = document.createElement("video");
      video.muted = true;
      video.playsInline = true;
      video.srcObject = stream;
      await video.play();
      videoRef.current = video;
      setState({ ...INITIAL, status: "active" });
      stream.getVideoTracks()[0]?.addEventListener("ended", () => stop());
      firstRef.current = setTimeout(() => void capture(), FIRST_FRAME_DELAY_MS);
      timerRef.current = setInterval(() => void capture(), INTERVAL_MS);
    } catch (err) {
      console.warn("Screen check could not start", err);
      setState({ ...INITIAL, status: "error" });
    }
  }, [sessionId, getStream, capture, stop]);

  useEffect(() => () => stop(), [stop]);

  return { state, start, stop };
}
