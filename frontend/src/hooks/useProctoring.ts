import { useCallback, useEffect, useRef, useState } from "react";
import {
  FaceLandmarker,
  FilesetResolver,
  type FaceLandmarkerResult,
} from "@mediapipe/tasks-vision";
import { getApiBaseUrl } from "@/lib/apiConfig";

/**
 * Client-side interview proctoring: face presence / multi-face detection,
 * gaze (looking-away) detection, and tab-switch / focus-loss detection.
 *
 * Deliberately the "fastest POC stack": one MediaPipe FaceLandmarker model
 * (loaded once, from CDN, run fully in-browser) gives us both face count
 * and iris landmarks for gaze in a single detectForVideo() call per frame.
 * Tab-switch detection is plain DOM events, not ML — highest signal for
 * the least effort.
 */

// Self-hosted under /public — the CDN/GCS equivalents (jsdelivr, storage.googleapis.com)
// throw "Failed to fetch" in the browser whenever a firewall, ad-blocker, or corporate
// proxy blocks third-party hosts, which took proctoring down entirely. Same-origin
// static assets remove that failure mode.
// Plain asset URLs don't get Next's basePath applied, so prefix it by hand.
const BASE_PATH = (process.env.NEXT_PUBLIC_BASE_PATH || "").replace(/\/+$/, "");
const WASM_BASE = `${BASE_PATH}/mediapipe/wasm`;
const MODEL_URL = `${BASE_PATH}/mediapipe/models/face_landmarker.task`;

// Face detection also loses a real face (poor light, leaning back, looking
// down at the keyboard) and finds "faces" in posters or reflections. These
// cost 15 points every 4 s and 10 points every 1.5 s, which dragged honest
// candidates from 95 to 30 (ticket 0007436). Now a face must be gone for 8 s,
// or a second face present for 3 s, and each flags at most every 30 s.
const NO_FACE_GRACE_MS = 8000;
const MULTI_FACE_SUSTAIN_MS = 3000;
// Natural glances (at the screen below the camera, or away while thinking)
// drained the score over a long interview: each looking-away flag cost 5
// points every 4 s, and quick eye movement while reading the question on
// screen cost 10. Now looking away counts after 5 s and once per 30 s,
// reading needs a sustained scanning pattern, and both have a ceiling.
const LOOKING_AWAY_GRACE_MS = 5000;
const SOFT_RE_FLAG_INTERVAL_MS = 30000;
const RE_FLAG_INTERVAL_MS = 4000; // don't spam the same sustained flag every frame
const DETECT_FPS = 8;
// After this many detectForVideo() calls fail in a row (~1.25s at DETECT_FPS),
// stop retrying silently and surface a friendly error instead of spinning
// forever — a lost/never-created GL context (see hasWebGLSupport below) fails
// identically on every frame, not just the first.
const MAX_CONSECUTIVE_DETECT_FAILURES = 10;

// Ambient background noise: a sustained noise floor above this level (e.g. a
// TV, other conversations in the room) gets flagged after a grace period so
// a brief cough or door slam doesn't trip it.
const NOISE_RMS_THRESHOLD = 0.05;
const NOISE_SUSTAINED_MS = 4000;
// Cross-talk: while the AI interviewer is mid-question the candidate is
// expected to stay quiet — any voice-level sound during that window is a
// stronger cheating signal (someone talking over the agent / being coached)
// than generic ambient noise, so it uses a lower threshold and shorter grace.
const CROSS_TALK_RMS_THRESHOLD = 0.04;
const CROSS_TALK_SUSTAINED_MS = 1500;
const AUDIO_RE_FLAG_INTERVAL_MS = 6000;
const AUDIO_SAMPLE_INTERVAL_MS = 200;

export type FlagType =
  | "no_face"
  | "multi_face"
  | "looking_away"
  | "reading_detected"
  | "tab_switch"
  | "devtools_opened"
  | "paste_attempt"
  | "multi_screen"
  | "background_noise"
  | "cross_talk";

export interface ProctorFlag {
  id: string;
  type: FlagType;
  message: string;
  timestamp: number;
  /** 0-100: how sure the detector is, from its own measurements (see
   * each pushFlag call). Deliberate browser events are near 100; camera and
   * microphone inferences are lower and capped below 100. */
  confidence: number;
  /** What exactly was measured, in plain words, for the report. */
  reason: string;
  /** How long the condition lasted before/while it was flagged, if known. */
  durationMs: number | null;
  /** Milliseconds since proctoring started. */
  offsetMs: number;
  /** Interview question being asked (1-based) when it happened, if known. */
  question: number | null;
  /** Points this flag took off the integrity score (after caps). */
  points: number;
}

/** Everything a flag needs besides its type; measured at the detection site. */
interface FlagDetail {
  confidence: number;
  reason: string;
  durationMs?: number | null;
}

/** Whole interview, for the report. state.flags keeps only the latest 30 for
 * the live UI, which lost earlier flags (and miscounted) in long interviews. */
const MAX_FLAG_LOG = 300;

const clampConfidence = (v: number, max = 99) => Math.round(Math.max(1, Math.min(max, v)));
const secs = (ms: number) => `${(ms / 1000).toFixed(1)} s`;
const pct = (v: number) => `${Math.round(v * 100)}%`;

export type ProctoringStatus = "idle" | "starting" | "live" | "error";

export interface ProctoringState {
  status: ProctoringStatus;
  errorMessage: string | null;
  faceCount: number;
  isLookingAway: boolean;
  isReading: boolean;
  integrityScore: number;
  flags: ProctorFlag[];
  activeAlert: string | null;
  tabSwitchCount: number;
  devtoolsCount: number;
  pasteCount: number;
  isMultiScreen: boolean;
  elapsedMs: number;
}

const FLAG_PENALTY: Record<FlagType, number> = {
  no_face: 15,
  multi_face: 10,
  looking_away: 5,
  reading_detected: 10,
  tab_switch: 5,
  devtools_opened: 15,
  paste_attempt: 8,
  multi_screen: 10,
  background_noise: 5,
  cross_talk: 8,
};

/** Most a flag type can take off the score in one interview. Signals that
 * natural behaviour also produces are capped; hard evidence is not. */
const FLAG_PENALTY_CAP: Partial<Record<FlagType, number>> = {
  looking_away: 10,
  reading_detected: 10,
  background_noise: 10,
  cross_talk: 16,
  no_face: 30,
  multi_face: 30,
  // A second monitor plugged in is one setup, not a new offence every 10 s
  // (that drained a laptop-plus-monitor candidate to 0 in under 2 minutes).
  multi_screen: 10,
  // The shortcut is blocked before anything opens, so it proves nothing
  // beyond the first time (Ctrl+Shift+C / Ctrl+U are everyday shortcuts too).
  devtools_opened: 15,
  paste_attempt: 16,
};

/** Eye movement (looking away, scanning) is what every honest candidate
 * does while reading a question or thinking (ticket 0007436): together it
 * takes at most this much off. Each flag still shows in the report. */
const EYE_FLAGS: ReadonlySet<FlagType> = new Set<FlagType>(["looking_away", "reading_detected"]);
const EYE_PENALTY_CAP = 10;

/** Signals camera/microphone detection infers (and can get wrong). Together
 * they take at most this much off the score; each still shows in the report
 * with its count. Deliberate actions (tab switches, paste, developer tools,
 * a second screen) are never capped. */
const DETECTION_FLAGS: ReadonlySet<FlagType> = new Set<FlagType>([
  "no_face", "multi_face", "looking_away", "reading_detected", "background_noise", "cross_talk",
]);
const DETECTION_PENALTY_CAP = 30;

/** Losing focus counts as a tab switch only when the page is hidden, or when
 * focus stays elsewhere this long: a click on the browser's "sharing your
 * screen" bar, a system notification or a permission prompt is not one. */
const BLUR_GRACE_MS = 3000;

const FLAG_LABEL: Record<FlagType, string> = {
  no_face: "No face detected",
  multi_face: "Multiple faces detected",
  looking_away: "Candidate looking away",
  reading_detected: "Reading / script scanning detected",
  tab_switch: "Tab switched / window lost focus",
  devtools_opened: "Developer tools / shortcut attempt blocked",
  paste_attempt: "Clipboard paste attempt blocked",
  multi_screen: "Secondary display detected",
  background_noise: "Sustained background noise detected",
  cross_talk: "Talking over the interviewer detected",
};

/** "speaking" = the AI interviewer is currently talking (candidate should be
 * quiet); "answering" = the candidate is expected to talk (their own voice
 * must not count as background noise); "other" = any other phase. */
export type InterviewAudioPhase = "speaking" | "answering" | "other";

let landmarkerPromise: Promise<FaceLandmarker> | null = null;

// MediaPipe's WASM runtime routes its own informational logs (e.g. "INFO:
// Created TensorFlow Lite XNNPACK delegate for CPU.") through console.error
// instead of console.info — harmless, but Next's dev overlay treats every
// console.error as a reportable error. Drop only lines that actually start
// with "INFO:"/"WARNING:" so real errors still surface normally.
let consolePatchedForMediapipe = false;
function silenceMediapipeInfoLogs() {
  if (consolePatchedForMediapipe || typeof window === "undefined") return;
  consolePatchedForMediapipe = true;
  const originalError = console.error;
  console.error = (...args: unknown[]) => {
    if (typeof args[0] === "string" && /^(INFO|WARNING):/.test(args[0])) return;
    originalError(...args);
  };
}

// The GPU delegate needs a real WebGL context (MediaPipe calls
// emscripten_webgl_create_context() internally), which fails in plenty of
// ordinary environments — VMs, remote desktop sessions, hardware
// acceleration disabled, headless/software-rendered browsers. Worse, when
// it fails, MediaPipe logs "StartGraph failed" via console.error but still
// *resolves* createFromOptions with a landmarker whose graph never actually
// started, so the crash surfaces later and deeper — inside detectForVideo()
// — instead of a catchable rejection at setup time. CPU (XNNPACK) doesn't
// need a GPU context at all and is plenty fast at this hook's 8fps/1-model
// detection rate, so use it unconditionally rather than probing for GPU.
// The vision runtime creates a WebGL context for its internal image/texture
// handling regardless of the inference delegate (confirmed: the installed
// @mediapipe/tasks-vision bundle calls canvas.getContext("webgl"/"webgl2")
// unconditionally, not just under delegate: "GPU") — so an environment with
// no WebGL at all (hardware acceleration disabled, some VMs/headless
// browsers, browser flags) will fail the same way CPU delegate was meant to
// avoid, just deeper inside detectForVideo() instead of at setup. Checking
// this upfront lets start() fail fast with a friendly message rather than
// letting the first detection frame throw "Cannot read properties of
// undefined (reading 'activeTexture')".
function hasWebGLSupport(): boolean {
  if (typeof document === "undefined") return false;
  try {
    const canvas = document.createElement("canvas");
    return !!(canvas.getContext("webgl2") || canvas.getContext("webgl"));
  } catch {
    return false;
  }
}

function getLandmarker(): Promise<FaceLandmarker> {
  if (!landmarkerPromise) {
    silenceMediapipeInfoLogs();
    landmarkerPromise = FilesetResolver.forVisionTasks(WASM_BASE).then((fileset) =>
      FaceLandmarker.createFromOptions(fileset, {
        baseOptions: { modelAssetPath: MODEL_URL, delegate: "CPU" },
        runningMode: "VIDEO",
        numFaces: 5,
        outputFaceBlendshapes: false,
        outputFacialTransformationMatrixes: false,
      }),
    );
  }
  return landmarkerPromise;
}

/** Landmark indices for the 478-point MediaPipe face mesh (iris included). */
const NOSE_TIP = 1;
const LEFT_IRIS = 468;
const RIGHT_IRIS = 473;
const LEFT_EYE_OUTER = 33;
const LEFT_EYE_INNER = 133;
const RIGHT_EYE_INNER = 362;
const RIGHT_EYE_OUTER = 263;
const FOREHEAD = 10;
const CHIN = 152;

/**
 * Simplified gaze/head-pose heuristic (intentionally simple, per spec):
 * compares the nose tip's horizontal position against the eye-corner span,
 * and its vertical position against forehead/chin, to approximate whether
 * the candidate is looking straight at the camera. This is a head-pose
 * proxy for gaze, not true eye-tracking, but is cheap and robust for a POC.
 */
// Wide enough for a normal seat: a webcam above the screen sees the nose
// low while the candidate reads the screen, so vertical has more room.
const H_MIN = 0.28, H_MAX = 0.72, V_MIN = 0.3, V_MAX = 0.82;

interface HeadPose {
  away: boolean;
  /** How far outside the straight-ahead band, in face-width/height units (0 = inside). */
  excess: number;
  direction: "sideways" | "down" | "up" | null;
  horizontalRatio: number;
  verticalRatio: number;
}

function headPoseFromLandmarks(
  landmarks: FaceLandmarkerResult["faceLandmarks"][number],
): HeadPose | null {
  const nose = landmarks[NOSE_TIP];
  const leftOuter = landmarks[LEFT_EYE_OUTER];
  const rightOuter = landmarks[RIGHT_EYE_OUTER];
  const forehead = landmarks[FOREHEAD];
  const chin = landmarks[CHIN];
  if (!nose || !leftOuter || !rightOuter || !forehead || !chin) return null;

  const faceWidth = Math.abs(rightOuter.x - leftOuter.x);
  const faceHeight = Math.abs(chin.y - forehead.y);
  if (faceWidth < 1e-4 || faceHeight < 1e-4) return null;

  const horizontalRatio = (nose.x - leftOuter.x) / faceWidth;
  const verticalRatio = (nose.y - forehead.y) / faceHeight;
  const hExcess = horizontalRatio < H_MIN ? H_MIN - horizontalRatio : horizontalRatio > H_MAX ? horizontalRatio - H_MAX : 0;
  const vExcess = verticalRatio < V_MIN ? V_MIN - verticalRatio : verticalRatio > V_MAX ? verticalRatio - V_MAX : 0;
  const direction = hExcess >= vExcess ? (hExcess > 0 ? "sideways" : null) : verticalRatio > V_MAX ? "down" : "up";
  return {
    away: hExcess > 0 || vExcess > 0,
    excess: Math.max(hExcess, vExcess),
    direction,
    horizontalRatio,
    verticalRatio,
  };
}

function isLookingAwayFromLandmarks(
  landmarks: FaceLandmarkerResult["faceLandmarks"][number],
): boolean {
  return headPoseFromLandmarks(landmarks)?.away ?? false;
}

function faceArea(landmarks: FaceLandmarkerResult["faceLandmarks"][number]): number {
  let minX = 1, minY = 1, maxX = 0, maxY = 0;
  for (const p of landmarks) {
    if (p.x < minX) minX = p.x;
    if (p.y < minY) minY = p.y;
    if (p.x > maxX) maxX = p.x;
    if (p.y > maxY) maxY = p.y;
  }
  return Math.max(0, maxX - minX) * Math.max(0, maxY - minY);
}

/**
 * Calculates iris position ratio within the left eye horizontal span.
 * Used to detect repeated scanning saccades (reading off-screen answers/ChatGPT).
 */
function getIrisHorizontalRatio(
  landmarks: FaceLandmarkerResult["faceLandmarks"][number],
): number | null {
  const leftIris = landmarks[LEFT_IRIS];
  const leftInner = landmarks[LEFT_EYE_INNER];
  const leftOuter = landmarks[LEFT_EYE_OUTER];
  if (!leftIris || !leftInner || !leftOuter) return null;
  const eyeSpan = Math.abs(leftInner.x - leftOuter.x);
  if (eyeSpan < 1e-4) return null;
  return (leftIris.x - Math.min(leftInner.x, leftOuter.x)) / eyeSpan;
}

export interface FaceBox {
  x: number; // 0-1 normalized
  y: number;
  width: number;
  height: number;
  flagged: boolean;
}

export function useProctoring(sessionId?: string) {
  const videoRef = useRef<HTMLVideoElement | null>(null);
  const streamRef = useRef<MediaStream | null>(null);
  const rafRef = useRef<number | null>(null);
  const lastDetectAtRef = useRef(0);
  const consecutiveDetectFailuresRef = useRef(0);
  const noFaceSinceRef = useRef<number | null>(null);
  const lookingAwaySinceRef = useRef<number | null>(null);
  const lastMultiFaceFlagRef = useRef(0);
  const multiFaceSinceRef = useRef<number | null>(null);
  const lastNoFaceFlagRef = useRef(0);
  const lastLookAwayFlagRef = useRef(0);
  // Points each flag type has already taken off (see FLAG_PENALTY_CAP).
  const deductedRef = useRef<Partial<Record<FlagType, number>>>({});
  const lastReadingFlagRef = useRef(0);
  const lastTabFlagRef = useRef(0);
  const lastDevToolsFlagRef = useRef(0);
  const lastPasteFlagRef = useRef(0);
  const lastMultiScreenFlagRef = useRef(0);
  // Focus checks are held while the interview's own system dialogs are open
  // (the screen-share picker), and a little after (see holdFocusChecks).
  const focusHoldsRef = useRef(0);
  const focusHoldUntilRef = useRef(0);
  const startedAtRef = useRef<number>(0);
  const mountedRef = useRef(true);

  // Saccade tracking buffer for reading detection
  const irisRatiosRef = useRef<{ time: number; ratio: number }[]>([]);

  // Full flag log for the report (state.flags is the live UI's last 30).
  const flagLogRef = useRef<ProctorFlag[]>([]);
  const questionRef = useRef<number | null>(null);
  // Strongest head-pose deviation during the current looking-away spell.
  const lookAwayPeakRef = useRef<HeadPose | null>(null);
  // Second face's size relative to the main one, during the current multi-face spell.
  const multiFaceSizeRef = useRef(0);
  // RMS level sums during the current noise / cross-talk spell.
  const noiseLevelRef = useRef({ sum: 0, n: 0 });
  const crossTalkLevelRef = useRef({ sum: 0, n: 0 });
  // The open tab-switch flag, so its duration is filled in when the candidate returns.
  const awayFlagRef = useRef<{ id: string; since: number } | null>(null);

  // Ambient noise / cross-talk detection — a second, independent audio-only
  // stream from the video one (separate getUserMedia call), so camera and
  // mic permission/failure stay isolated from each other.
  const audioStreamRef = useRef<MediaStream | null>(null);
  const audioCtxRef = useRef<AudioContext | null>(null);
  const audioAnalyserRef = useRef<AnalyserNode | null>(null);
  const audioLoopIntervalRef = useRef<number | null>(null);
  const interviewAudioPhaseRef = useRef<InterviewAudioPhase>("other");
  const noiseSinceRef = useRef<number | null>(null);
  const crossTalkSinceRef = useRef<number | null>(null);
  const lastNoiseFlagRef = useRef(0);
  const lastCrossTalkFlagRef = useRef(0);

  const [state, setState] = useState<ProctoringState>({
    status: "idle",
    errorMessage: null,
    faceCount: 0,
    isLookingAway: false,
    isReading: false,
    integrityScore: 100,
    flags: [],
    activeAlert: null,
    tabSwitchCount: 0,
    devtoolsCount: 0,
    pasteCount: 0,
    isMultiScreen: false,
    elapsedMs: 0,
  });
  const [faceBoxes, setFaceBoxes] = useState<FaceBox[]>([]);

  const pushFlag = useCallback((type: FlagType, detail: FlagDetail): string => {
    const cap = FLAG_PENALTY_CAP[type];
    const already = deductedRef.current[type] ?? 0;
    let penalty = cap === undefined ? FLAG_PENALTY[type] : Math.max(0, Math.min(FLAG_PENALTY[type], cap - already));
    if (DETECTION_FLAGS.has(type)) {
      const detected = [...DETECTION_FLAGS].reduce((sum, t) => sum + (deductedRef.current[t] ?? 0), 0);
      penalty = Math.max(0, Math.min(penalty, DETECTION_PENALTY_CAP - detected));
    }
    if (EYE_FLAGS.has(type)) {
      const eyes = [...EYE_FLAGS].reduce((sum, t) => sum + (deductedRef.current[t] ?? 0), 0);
      penalty = Math.max(0, Math.min(penalty, EYE_PENALTY_CAP - eyes));
    }
    deductedRef.current[type] = already + penalty;
    const now = Date.now();
    const flag: ProctorFlag = {
      id: `${type}-${now}-${Math.random().toString(36).slice(2, 7)}`,
      type,
      message: FLAG_LABEL[type],
      timestamp: now,
      confidence: clampConfidence(detail.confidence),
      reason: detail.reason.slice(0, 300),
      durationMs: detail.durationMs ?? null,
      offsetMs: startedAtRef.current ? now - startedAtRef.current : 0,
      question: questionRef.current,
      points: penalty,
    };
    if (flagLogRef.current.length < MAX_FLAG_LOG) flagLogRef.current.push(flag);
    setState((prev) => {
      return {
        ...prev,
        integrityScore: Math.max(0, prev.integrityScore - penalty),
        flags: [flag, ...prev.flags].slice(0, 30),
        activeAlert: flag.message,
      };
    });
    window.setTimeout(() => {
      if (!mountedRef.current) return;
      setState((prev) =>
        prev.activeAlert === FLAG_LABEL[type]
          ? { ...prev, activeAlert: null }
          : prev,
      );
    }, 2600);
    return flag.id;
  }, []);

  /** Fill in a flag's duration once the condition ends (e.g. back on the tab). */
  const finishFlag = useCallback((id: string, durationMs: number, reason?: string) => {
    const f = flagLogRef.current.find((x) => x.id === id);
    if (!f) return;
    f.durationMs = durationMs;
    if (reason) f.reason = reason.slice(0, 300);
  }, []);

  const detectLoop = useCallback(() => {
    // Detection has already failed MAX_CONSECUTIVE_DETECT_FAILURES times in a
    // row and the error state below has been set — stop scheduling further
    // frames instead of retrying forever against a context that isn't coming
    // back (e.g. a lost/never-created GL context).
    if (consecutiveDetectFailuresRef.current >= MAX_CONSECUTIVE_DETECT_FAILURES) {
      return;
    }

    const video = videoRef.current;
    if (!video || video.readyState < 2) {
      rafRef.current = requestAnimationFrame(detectLoop);
      return;
    }

    const now = performance.now();
    if (now - lastDetectAtRef.current < 1000 / DETECT_FPS) {
      rafRef.current = requestAnimationFrame(detectLoop);
      return;
    }
    lastDetectAtRef.current = now;

    getLandmarker()
      .then((landmarker) => {
        if (!videoRef.current) return;
        const result = landmarker.detectForVideo(video, now);
        consecutiveDetectFailuresRef.current = 0;
        const faces = result.faceLandmarks ?? [];
        const wallClock = Date.now();

        setState((prev) => ({ ...prev, faceCount: faces.length }));

        // ---- multi-face ----
        if (faces.length > 1) {
          if (multiFaceSinceRef.current === null) {
            multiFaceSinceRef.current = wallClock;
            multiFaceSizeRef.current = 0;
          }
          // A real second person is usually a sizeable face; posters,
          // photos and reflections are small. Track the largest seen.
          const areas = faces.map(faceArea).sort((a, b) => b - a);
          if (areas[0] > 0) multiFaceSizeRef.current = Math.max(multiFaceSizeRef.current, areas[1] / areas[0]);
          const sustainedFor = wallClock - multiFaceSinceRef.current;
          if (
            sustainedFor > MULTI_FACE_SUSTAIN_MS &&
            wallClock - lastMultiFaceFlagRef.current > SOFT_RE_FLAG_INTERVAL_MS
          ) {
            lastMultiFaceFlagRef.current = wallClock;
            const size = multiFaceSizeRef.current;
            pushFlag("multi_face", {
              // 50 base + up to 35 for a full-size second face + up to 14 for duration.
              confidence: 50 + 35 * Math.min(1, size / 0.4) + 14 * Math.min(1, (sustainedFor - MULTI_FACE_SUSTAIN_MS) / 7000),
              reason:
                `${faces.length} faces in view for ${secs(sustainedFor)}; the second face is ${pct(size)} the size of the main one` +
                (size < 0.15 ? " (small: could be a photo, poster or reflection)" : ""),
              durationMs: sustainedFor,
            });
          }
        } else {
          multiFaceSinceRef.current = null;
        }

        // ---- no face ----
        if (faces.length === 0) {
          if (noFaceSinceRef.current === null) noFaceSinceRef.current = wallClock;
          const sustainedFor = wallClock - noFaceSinceRef.current;
          if (
            sustainedFor > NO_FACE_GRACE_MS &&
            wallClock - lastNoFaceFlagRef.current > SOFT_RE_FLAG_INTERVAL_MS
          ) {
            lastNoFaceFlagRef.current = wallClock;
            pushFlag("no_face", {
              // Already past an 8 s grace; longer absences are more certain.
              confidence: 72 + 25 * Math.min(1, (sustainedFor - NO_FACE_GRACE_MS) / 12000),
              reason: `No face in the camera view for ${secs(sustainedFor)} (left the seat, camera covered or turned, or very poor lighting)`,
              durationMs: sustainedFor,
            });
          }
        } else {
          noFaceSinceRef.current = null;
        }

        // ---- gaze / looking away (only meaningful with exactly one face) ----
        let lookingAway = false;
        const boxes: FaceBox[] = faces.map((landmarks) => {
          let minX = 1, minY = 1, maxX = 0, maxY = 0;
          for (const p of landmarks) {
            if (p.x < minX) minX = p.x;
            if (p.y < minY) minY = p.y;
            if (p.x > maxX) maxX = p.x;
            if (p.y > maxY) maxY = p.y;
          }
          const away = faces.length === 1 && isLookingAwayFromLandmarks(landmarks);
          return {
            x: minX,
            y: minY,
            width: maxX - minX,
            height: maxY - minY,
            flagged: faces.length > 1 || away,
          };
        });
        setFaceBoxes(boxes);

        if (faces.length === 1) {
          const pose = headPoseFromLandmarks(faces[0]);
          lookingAway = pose?.away ?? false;
          if (lookingAway && pose) {
            if (lookingAwaySinceRef.current === null) {
              lookingAwaySinceRef.current = wallClock;
              lookAwayPeakRef.current = null;
            }
            if (!lookAwayPeakRef.current || pose.excess > lookAwayPeakRef.current.excess) lookAwayPeakRef.current = pose;
            const sustainedFor = wallClock - lookingAwaySinceRef.current;
            if (
              sustainedFor > LOOKING_AWAY_GRACE_MS &&
              wallClock - lastLookAwayFlagRef.current > SOFT_RE_FLAG_INTERVAL_MS
            ) {
              lastLookAwayFlagRef.current = wallClock;
              const peak = lookAwayPeakRef.current ?? pose;
              const where =
                peak.direction === "sideways"
                  ? `turned sideways (head position ${pct(peak.horizontalRatio)} across the face; straight ahead is ${pct(H_MIN)}-${pct(H_MAX)})`
                  : `tilted ${peak.direction} (head position ${pct(peak.verticalRatio)} down the face; straight ahead is ${pct(V_MIN)}-${pct(V_MAX)})`;
              pushFlag("looking_away", {
                // Head pose stands in for gaze, so this is capped at 90.
                confidence: Math.min(90, 45 + 30 * Math.min(1, peak.excess / 0.15) + 15 * Math.min(1, (sustainedFor - LOOKING_AWAY_GRACE_MS) / 10000)),
                reason: `Head ${where} for ${secs(sustainedFor)}`,
                durationMs: sustainedFor,
              });
            }
          } else {
            lookingAwaySinceRef.current = null;
          }
        } else {
          lookingAwaySinceRef.current = null;
        }

        let isReading = false;
        if (faces.length === 1 && !lookingAway) {
          const irisRatio = getIrisHorizontalRatio(faces[0]);
          if (irisRatio !== null) {
            irisRatiosRef.current.push({ time: wallClock, ratio: irisRatio });
            // Reading a script is a sustained left-right sweep; a glance or
            // reading the question once is not. Look at 6 s of eye movement.
            irisRatiosRef.current = irisRatiosRef.current.filter((item) => wallClock - item.time < 6000);
            if (irisRatiosRef.current.length >= 24) {
              const ratios = irisRatiosRef.current.map((i) => i.ratio);
              const minRatio = Math.min(...ratios);
              const maxRatio = Math.max(...ratios);
              const diff = maxRatio - minRatio;
              let shifts = 0;
              for (let i = 1; i < ratios.length; i++) {
                if (Math.abs(ratios[i] - ratios[i - 1]) > 0.08) shifts++;
              }
              if (diff > 0.2 && shifts >= 6) {
                isReading = true;
                if (wallClock - lastReadingFlagRef.current > SOFT_RE_FLAG_INTERVAL_MS) {
                  lastReadingFlagRef.current = wallClock;
                  const span = irisRatiosRef.current[irisRatiosRef.current.length - 1].time - irisRatiosRef.current[0].time;
                  pushFlag("reading_detected", {
                    // More sweeps and a wider range look more like reading; capped at 90.
                    confidence: Math.min(90, 40 + 4 * (shifts - 6) + 60 * (diff - 0.2)),
                    reason: `Eyes swept side to side ${shifts} times in ${secs(span)} across ${pct(diff)} of the eye's width (a pattern typical of reading text)`,
                    durationMs: span,
                  });
                }
              }
            }
          }
        }

        setState((prev) => ({
          ...prev,
          isLookingAway: lookingAway,
          isReading,
          elapsedMs: startedAtRef.current ? wallClock - startedAtRef.current : 0,
        }));
      })
      .catch((err) => {
        console.error("Face landmark detection failed", err);
        consecutiveDetectFailuresRef.current += 1;
        if (consecutiveDetectFailuresRef.current >= MAX_CONSECUTIVE_DETECT_FAILURES && mountedRef.current) {
          setState((prev) => ({
            ...prev,
            status: "error",
            errorMessage:
              "Camera analysis temporarily unavailable. Please check that your camera is enabled and try again.",
          }));
        }
      });

    rafRef.current = requestAnimationFrame(detectLoop);
  }, [pushFlag]);

  /** RMS-sampled ambient noise / cross-talk monitor */
  const sampleAudioLevel = useCallback(() => {
    const analyser = audioAnalyserRef.current;
    if (!analyser) return;
    const data = new Uint8Array(analyser.fftSize);
    analyser.getByteTimeDomainData(data);
    let sumSquares = 0;
    for (let i = 0; i < data.length; i++) {
      const norm = (data[i] - 128) / 128;
      sumSquares += norm * norm;
    }
    const rms = Math.sqrt(sumSquares / data.length);
    const wallClock = Date.now();
    const isSpeakingPhase = interviewAudioPhaseRef.current === "speaking";

    if (isSpeakingPhase) {
      noiseSinceRef.current = null;
      if (rms > CROSS_TALK_RMS_THRESHOLD) {
        if (crossTalkSinceRef.current === null) {
          crossTalkSinceRef.current = wallClock;
          crossTalkLevelRef.current = { sum: 0, n: 0 };
        }
        crossTalkLevelRef.current.sum += rms;
        crossTalkLevelRef.current.n += 1;
        const sustainedFor = wallClock - crossTalkSinceRef.current;
        if (
          sustainedFor > CROSS_TALK_SUSTAINED_MS &&
          wallClock - lastCrossTalkFlagRef.current > AUDIO_RE_FLAG_INTERVAL_MS
        ) {
          lastCrossTalkFlagRef.current = wallClock;
          const lvl = crossTalkLevelRef.current;
          const ratio = lvl.sum / Math.max(1, lvl.n) / CROSS_TALK_RMS_THRESHOLD;
          pushFlag("cross_talk", {
            // Speaker echo can also cause this, so it is capped at 90.
            confidence: Math.min(90, 50 + 25 * Math.min(1, (ratio - 1) / 2) + 15 * Math.min(1, (sustainedFor - CROSS_TALK_SUSTAINED_MS) / 3000)),
            reason: `Sound at ${ratio.toFixed(1)}x the talk threshold for ${secs(sustainedFor)} while the interviewer was speaking (someone talking over it, or speaker echo)`,
            durationMs: sustainedFor,
          });
        }
      } else {
        crossTalkSinceRef.current = null;
      }
    } else if (interviewAudioPhaseRef.current === "answering") {
      // The candidate is meant to be talking: their own voice is not noise.
      crossTalkSinceRef.current = null;
      noiseSinceRef.current = null;
    } else {
      crossTalkSinceRef.current = null;
      if (rms > NOISE_RMS_THRESHOLD) {
        if (noiseSinceRef.current === null) {
          noiseSinceRef.current = wallClock;
          noiseLevelRef.current = { sum: 0, n: 0 };
        }
        noiseLevelRef.current.sum += rms;
        noiseLevelRef.current.n += 1;
        const sustainedFor = wallClock - noiseSinceRef.current;
        if (
          sustainedFor > NOISE_SUSTAINED_MS &&
          wallClock - lastNoiseFlagRef.current > AUDIO_RE_FLAG_INTERVAL_MS
        ) {
          lastNoiseFlagRef.current = wallClock;
          const lvl = noiseLevelRef.current;
          const ratio = lvl.sum / Math.max(1, lvl.n) / NOISE_RMS_THRESHOLD;
          pushFlag("background_noise", {
            // A microphone can't tell a TV from a fan or traffic: capped at 80.
            confidence: Math.min(80, 40 + 25 * Math.min(1, (ratio - 1) / 2) + 15 * Math.min(1, (sustainedFor - NOISE_SUSTAINED_MS) / 6000)),
            reason: `Sound at ${ratio.toFixed(1)}x the noise threshold for ${secs(sustainedFor)} while nobody was meant to be speaking`,
            durationMs: sustainedFor,
          });
        }
      } else {
        noiseSinceRef.current = null;
      }
    }
  }, [pushFlag]);

  const notifyInterviewPhase = useCallback((phase: InterviewAudioPhase) => {
    interviewAudioPhaseRef.current = phase;
  }, []);

  const stop = useCallback(() => {
    if (rafRef.current) {
      cancelAnimationFrame(rafRef.current);
      rafRef.current = null;
    }
    if (audioLoopIntervalRef.current) {
      clearInterval(audioLoopIntervalRef.current);
      audioLoopIntervalRef.current = null;
    }
    if (streamRef.current) {
      streamRef.current.getTracks().forEach((t) => t.stop());
      streamRef.current = null;
    }
    if (audioStreamRef.current) {
      audioStreamRef.current.getTracks().forEach((t) => t.stop());
      audioStreamRef.current = null;
    }
    if (audioCtxRef.current && audioCtxRef.current.state !== "closed") {
      audioCtxRef.current.close().catch(() => {});
      audioCtxRef.current = null;
    }
    if (videoRef.current) {
      videoRef.current.srcObject = null;
    }
    audioAnalyserRef.current = null;
    setFaceBoxes([]);
    setState((prev) => ({ ...prev, status: "idle", activeAlert: null }));
  }, []);

  const start = useCallback(async () => {
    deductedRef.current = {};
    flagLogRef.current = [];
    awayFlagRef.current = null;
    lastMultiScreenFlagRef.current = 0;
    focusHoldsRef.current = 0;
    focusHoldUntilRef.current = 0;
    setState((prev) => ({
      ...prev,
      status: "starting",
      errorMessage: null,
      flags: [],
      integrityScore: 100,
      tabSwitchCount: 0,
      devtoolsCount: 0,
      pasteCount: 0,
    }));
    if (!navigator.mediaDevices?.getUserMedia) {
      setState((prev) => ({
        ...prev,
        status: "error",
        errorMessage:
          "Camera access isn't available in this browser context (it requires HTTPS or localhost).",
      }));
      return;
    }

    let stream: MediaStream;
    try {
      stream = await navigator.mediaDevices.getUserMedia({
        video: { facingMode: "user", width: 640, height: 480 },
        audio: false,
      });
    } catch (err) {
      console.error("Failed to acquire camera", err);
      setState((prev) => ({
        ...prev,
        status: "error",
        errorMessage:
          err instanceof DOMException && err.name === "NotAllowedError"
            ? "Camera permission was denied. Allow camera access to run live proctoring."
            : "Could not start the camera. Make sure no other app is using it.",
      }));
      return;
    }

    if (!hasWebGLSupport()) {
      stream.getTracks().forEach((t) => t.stop());
      setState((prev) => ({
        ...prev,
        status: "error",
        errorMessage:
          "Camera analysis temporarily unavailable. Please check that your camera is enabled and try again.",
      }));
      return;
    }

    consecutiveDetectFailuresRef.current = 0;
    try {
      await getLandmarker();
    } catch (err) {
      console.error("Failed to load the face detection model", err);
      stream.getTracks().forEach((t) => t.stop());
      setState((prev) => ({
        ...prev,
        status: "error",
        errorMessage:
          "Could not load the face detection model. Check that /mediapipe assets are served and reload the page.",
      }));
      return;
    }

    streamRef.current = stream;
    if (videoRef.current) {
      videoRef.current.srcObject = stream;
      await videoRef.current.play();
    }
    startedAtRef.current = Date.now();
    noFaceSinceRef.current = null;
    lookingAwaySinceRef.current = null;
    setState((prev) => ({ ...prev, status: "live" }));
    rafRef.current = requestAnimationFrame(detectLoop);

    try {
      const audioStream = await navigator.mediaDevices.getUserMedia({ audio: true, video: false });
      audioStreamRef.current = audioStream;
      const AudioCtxCtor =
        window.AudioContext ||
        (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext;
      if (AudioCtxCtor) {
        const ctx = new AudioCtxCtor();
        audioCtxRef.current = ctx;
        const analyser = ctx.createAnalyser();
        analyser.fftSize = 512;
        ctx.createMediaStreamSource(audioStream).connect(analyser);
        audioAnalyserRef.current = analyser;
        noiseSinceRef.current = null;
        crossTalkSinceRef.current = null;
        audioLoopIntervalRef.current = window.setInterval(sampleAudioLevel, AUDIO_SAMPLE_INTERVAL_MS);
      }
    } catch (err) {
      console.error("Failed to acquire mic for noise/cross-talk detection", err);
    }
  }, [detectLoop, sampleAudioLevel]);

  // Anti-Cheat: Tab switch, DevTools, Paste, & Multi-screen detection listeners
  useEffect(() => {
    if (state.status !== "live") return;

    // 1. Tab switch / focus loss
    let blurTimer: number | null = null;
    const clearBlurTimer = () => {
      if (blurTimer !== null) window.clearTimeout(blurTimer);
      blurTimer = null;
    };
    const focusHeld = () => focusHoldsRef.current > 0 || Date.now() < focusHoldUntilRef.current;
    const flagTabSwitch = (hidden: boolean, awaySince: number) => {
      clearBlurTimer();
      if (focusHeld()) return;
      const now = Date.now();
      if (now - lastTabFlagRef.current < 800) return;
      lastTabFlagRef.current = now;
      setState((prev) => ({ ...prev, tabSwitchCount: prev.tabSwitchCount + 1 }));
      const id = pushFlag("tab_switch", hidden
        ? { confidence: 99, reason: "The interview tab was hidden (switched to another tab or minimised the window)" }
        : { confidence: 85, reason: `The interview window lost focus for over ${secs(BLUR_GRACE_MS)} (another app or window was in front)` });
      awayFlagRef.current = { id, since: awaySince };
    };
    // Back on the interview: record how long the candidate was away.
    const closeAwayFlag = () => {
      const open = awayFlagRef.current;
      if (!open) return;
      awayFlagRef.current = null;
      finishFlag(open.id, Date.now() - open.since);
    };

    const onVisibilityChange = () => {
      if (document.hidden) flagTabSwitch(true, Date.now());
      else closeAwayFlag();
    };
    const onBlur = () => {
      if (focusHeld()) return;
      clearBlurTimer();
      const since = Date.now();
      blurTimer = window.setTimeout(() => {
        blurTimer = null;
        if (!document.hasFocus()) flagTabSwitch(false, since);
      }, BLUR_GRACE_MS);
    };
    const onFocus = () => {
      clearBlurTimer();
      closeAwayFlag();
    };

    // 2. DevTools shortcut interceptor (F12, Ctrl+Shift+I, Ctrl+Shift+J, Ctrl+Shift+C, Ctrl+U)
    const onKeyDown = (e: KeyboardEvent) => {
      const isF12 = e.key === "F12" || e.keyCode === 123;
      const isInspect = (e.ctrlKey || e.metaKey) && e.shiftKey && ["I", "i", "J", "j", "C", "c"].includes(e.key);
      const isViewSource = (e.ctrlKey || e.metaKey) && ["u", "U"].includes(e.key);

      if (isF12 || isInspect || isViewSource) {
        e.preventDefault();
        e.stopPropagation();
        const now = Date.now();
        if (now - lastDevToolsFlagRef.current > 2000) {
          lastDevToolsFlagRef.current = now;
          setState((prev) => ({ ...prev, devtoolsCount: prev.devtoolsCount + 1 }));
          const combo = isF12 ? "F12" : `${e.metaKey ? "Cmd" : "Ctrl"}${e.shiftKey ? "+Shift" : ""}+${e.key.toUpperCase()}`;
          pushFlag("devtools_opened", {
            confidence: 95,
            reason: `Pressed ${combo}, a developer-tools / view-source shortcut (blocked: nothing opened)`,
          });
        }
      }
    };

    // 3. Context menu: blocked, but a right-click is not developer tools
    // and costs nothing (it used to take 15 points every time).
    const onContextMenu = (e: MouseEvent) => {
      e.preventDefault();
    };

    // 4. Paste interceptor
    const onPaste = (e: ClipboardEvent) => {
      const now = Date.now();
      if (now - lastPasteFlagRef.current > 2000) {
        lastPasteFlagRef.current = now;
        setState((prev) => ({ ...prev, pasteCount: prev.pasteCount + 1 }));
        // Only the length is kept, never the pasted text.
        const chars = e.clipboardData?.getData("text")?.length ?? 0;
        pushFlag("paste_attempt", {
          confidence: 99,
          reason: chars > 0 ? `Pasted ${chars} characters into the interview page` : "Pasted into the interview page",
        });
      }
    };

    // 5. Multi-screen / Extended Display detection
    const checkMultiScreen = () => {
      try {
        const isExtended = (window.screen as any)?.isExtended === true;
        if (isExtended) {
          const now = Date.now();
          // Flagged once: the same second monitor stays plugged in.
          if (lastMultiScreenFlagRef.current === 0) {
            lastMultiScreenFlagRef.current = now;
            setState((prev) => ({ ...prev, isMultiScreen: true }));
            pushFlag("multi_screen", {
              confidence: 95,
              reason: "The browser reports an extended desktop (a second display is connected)",
            });
          }
        }
      } catch {}
    };

    checkMultiScreen();
    const multiScreenInterval = window.setInterval(checkMultiScreen, 5000);

    document.addEventListener("visibilitychange", onVisibilityChange);
    window.addEventListener("blur", onBlur);
    window.addEventListener("focus", onFocus);
    window.addEventListener("keydown", onKeyDown, true);
    window.addEventListener("contextmenu", onContextMenu);
    window.addEventListener("paste", onPaste);

    return () => {
      document.removeEventListener("visibilitychange", onVisibilityChange);
      window.removeEventListener("blur", onBlur);
      window.removeEventListener("focus", onFocus);
      clearBlurTimer();
      window.removeEventListener("keydown", onKeyDown, true);
      window.removeEventListener("contextmenu", onContextMenu);
      window.removeEventListener("paste", onPaste);
      clearInterval(multiScreenInterval);
    };
  }, [state.status, pushFlag, finishFlag]);

  // Periodic Telemetry sync to Backend
  useEffect(() => {
    if (state.status !== "live" || !sessionId) return;
    const apiUrl = getApiBaseUrl();

    const syncTelemetry = async () => {
      try {
        await fetch(`${apiUrl}/api/v1/screening/proctor/telemetry`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            session_id: sessionId,
            timestamp: Date.now(),
            flags: state.flags.map((f) => ({
              id: f.id,
              type: f.type,
              message: f.message,
              timestamp: f.timestamp,
            })),
            face_count: state.faceCount,
            is_looking_away: state.isLookingAway,
            is_reading: state.isReading,
            tab_switch_count: state.tabSwitchCount,
            devtools_detected: state.devtoolsCount > 0,
            paste_detected: state.pasteCount > 0,
            multi_screen_detected: state.isMultiScreen,
            client_integrity_score: state.integrityScore,
          }),
        });
      } catch {}
    };

    const interval = window.setInterval(syncTelemetry, 6000);
    return () => clearInterval(interval);
  }, [state, sessionId]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      stop();
    };
  }, [stop]);

  /** Hold the focus (tab-switch) check while the interview itself opens a
   * system dialog, e.g. the screen-share picker; returns the release, after
   * which the check stays off a few seconds more (the browser's sharing bar
   * takes focus as sharing starts). */
  const holdFocusChecks = useCallback(() => {
    focusHoldsRef.current += 1;
    let released = false;
    return () => {
      if (released) return;
      released = true;
      focusHoldsRef.current = Math.max(0, focusHoldsRef.current - 1);
      focusHoldUntilRef.current = Date.now() + BLUR_GRACE_MS;
    };
  }, []);

  /** Tell proctoring which question (1-based) is being asked, for the report. */
  const setCurrentQuestion = useCallback((n: number | null) => {
    questionRef.current = n;
  }, []);

  /** Every flag of this interview, oldest first, for the final report. */
  const getFlagLog = useCallback((): ProctorFlag[] => flagLogRef.current.map((f) => ({ ...f })), []);

  return {
    videoRef, state, faceBoxes, start, stop, notifyInterviewPhase, holdFocusChecks,
    setCurrentQuestion, getFlagLog,
  };
}
