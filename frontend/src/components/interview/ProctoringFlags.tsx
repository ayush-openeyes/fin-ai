/** One flag as stored with the interview report (backend api/interview.py
 * proctor_flag_report). Measured by the candidate's browser. */
export interface ProctorFlagRow {
  type: string;
  offset_sec: number;
  duration_sec: number | null;
  confidence: number;
  reason: string;
  question: number | null;
  points: number;
}

export interface ProctorSummary {
  total_flags: number;
  points_deducted: number;
  integrity_score: number;
  high_confidence_flags: number;
  by_type: { type: string; count: number; points: number; avg_confidence: number }[];
}

const LABEL: Record<string, string> = {
  no_face: "No face",
  multi_face: "Multiple faces",
  looking_away: "Looking away",
  reading_detected: "Reading pattern",
  tab_switch: "Left the interview tab",
  devtools_opened: "Developer-tools shortcut",
  paste_attempt: "Paste",
  multi_screen: "Second display",
  background_noise: "Background noise",
  cross_talk: "Talking over interviewer",
};

/** Deliberate browser events vs. camera/microphone inference. */
const KIND: Record<string, "action" | "camera" | "audio"> = {
  tab_switch: "action", devtools_opened: "action", paste_attempt: "action", multi_screen: "action",
  no_face: "camera", multi_face: "camera", looking_away: "camera", reading_detected: "camera",
  background_noise: "audio", cross_talk: "audio",
};

const label = (t: string) => LABEL[t] ?? t.replace(/_/g, " ");

function clock(sec: number): string {
  const s = Math.max(0, Math.round(sec));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

function ConfidenceBadge({ value }: { value: number }) {
  const tone =
    value >= 80 ? "bg-red-50 text-red-700 ring-red-200"
      : value >= 60 ? "bg-amber-50 text-amber-700 ring-amber-200"
        : "bg-zinc-50 text-zinc-600 ring-zinc-200";
  const word = value >= 80 ? "High" : value >= 60 ? "Medium" : "Low";
  return (
    <span className={`inline-flex items-center gap-1 whitespace-nowrap rounded-md px-1.5 py-0.5 text-[11px] font-semibold ring-1 ring-inset ${tone}`}>
      {value}% <span className="font-normal">{word}</span>
    </span>
  );
}

/** Every proctoring flag of an interview with its confidence, reason, when it
 * happened and what it cost, plus a per-type summary. Renders nothing for
 * reports made before flags were stored in detail. */
export function ProctoringFlags({
  flags,
  summary,
  clientScore,
}: {
  flags: ProctorFlagRow[] | null | undefined;
  summary: ProctorSummary | null | undefined;
  /** The score the browser showed live, for reports without a summary. */
  clientScore?: number | null;
}) {
  if (!summary && (!flags || flags.length === 0)) return null;
  const rows = flags ?? [];
  const score = summary?.integrity_score ?? clientScore ?? null;

  return (
    <section className="mt-6">
      <h4 className="mb-2 text-[11px] font-bold uppercase tracking-wide text-zinc-500">Proctoring report</h4>

      <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
        <Stat label="Integrity score" value={score === null ? "—" : `${score}/100`} />
        <Stat label="Flags" value={String(summary?.total_flags ?? rows.length)} />
        <Stat label="High-confidence flags" value={String(summary?.high_confidence_flags ?? rows.filter((r) => r.confidence >= 80).length)} />
        <Stat label="Points deducted" value={String(summary?.points_deducted ?? rows.reduce((s, r) => s + r.points, 0))} />
      </div>

      {rows.length === 0 ? (
        <p className="mt-3 text-[13px] text-emerald-700">No proctoring flags were raised during this interview.</p>
      ) : (
        <>
          {summary && summary.by_type.length > 0 && (
            <div className="mt-3 flex flex-wrap gap-1.5">
              {summary.by_type.map((t) => (
                <span key={t.type} className="inline-flex items-center gap-1.5 rounded-lg border border-zinc-200 bg-white px-2 py-1 text-[11px] text-zinc-700">
                  <span className="font-semibold">{label(t.type)}</span>
                  <span className="text-zinc-500">×{t.count}</span>
                  <span className="text-zinc-400">·</span>
                  <span className="text-zinc-500">avg {t.avg_confidence}%</span>
                  <span className="text-zinc-400">·</span>
                  <span className={t.points > 0 ? "text-red-600" : "text-zinc-500"}>−{t.points}</span>
                </span>
              ))}
            </div>
          )}

          <div className="mt-3 overflow-x-auto rounded-xl border border-zinc-200 bg-white">
            <table className="w-full min-w-[640px] text-left text-[12px]">
              <thead className="border-b border-zinc-200 bg-zinc-50 text-[10px] font-bold uppercase tracking-wide text-zinc-500">
                <tr>
                  <th className="px-3 py-2">Time</th>
                  <th className="px-3 py-2">Q</th>
                  <th className="px-3 py-2">Flag</th>
                  <th className="px-3 py-2">Confidence</th>
                  <th className="px-3 py-2">Reason</th>
                  <th className="px-3 py-2 text-right">Points</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-zinc-100">
                {rows.map((r, i) => (
                  <tr key={i} className="align-top">
                    <td className="whitespace-nowrap px-3 py-2 font-mono text-zinc-600">
                      {clock(r.offset_sec)}
                      {r.duration_sec !== null && <div className="text-[10px] text-zinc-400">{r.duration_sec.toFixed(1)} s</div>}
                    </td>
                    <td className="whitespace-nowrap px-3 py-2 text-zinc-600">{r.question !== null ? `Q${r.question}` : "—"}</td>
                    <td className="px-3 py-2">
                      <div className="font-semibold text-zinc-900">{label(r.type)}</div>
                      <div className="text-[10px] text-zinc-400">
                        {KIND[r.type] === "action" ? "Browser event" : KIND[r.type] === "audio" ? "Microphone" : "Camera"}
                      </div>
                    </td>
                    <td className="px-3 py-2"><ConfidenceBadge value={r.confidence} /></td>
                    <td className="px-3 py-2 leading-relaxed text-zinc-700">{r.reason || "—"}</td>
                    <td className={`whitespace-nowrap px-3 py-2 text-right font-semibold ${r.points > 0 ? "text-red-600" : "text-zinc-400"}`}>
                      {r.points > 0 ? `−${r.points}` : "0"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </>
      )}

      <p className="mt-2 text-[11px] leading-relaxed text-zinc-400">
        Measured in the candidate&apos;s browser. Confidence is how sure the detector was, from what it measured: browser
        events (tab, paste, shortcuts, display) are near-certain; camera and microphone signals are inferences and are capped
        below 100%. Repeated camera/microphone flags stop costing points after a limit, so honest candidates are not drained.
        Flags are for a reviewer to check, never an automatic decision.
      </p>
    </section>
  );
}

function Stat({ label, value }: { label: string; value: string }) {
  return (
    <div className="rounded-xl border border-zinc-200 bg-white px-3 py-2">
      <p className="text-[10px] font-bold uppercase tracking-wide text-zinc-500">{label}</p>
      <p className="mt-0.5 text-sm font-semibold text-zinc-900">{value}</p>
    </div>
  );
}
