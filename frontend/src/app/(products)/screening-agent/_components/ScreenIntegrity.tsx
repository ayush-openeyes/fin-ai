"use client";

import { useEffect, useState } from "react";
import { MonitorSmartphone } from "lucide-react";
import { getAuthHeaders } from "@/lib/auth";
import { getApiBaseUrl } from "@/lib/apiConfig";

const API_URL = getApiBaseUrl();

interface Incident {
  id: string;
  captured_at: string | null;
  turn_index: number | null;
  category: string | null;
  label: string;
  confidence: number | null;
  reason: string | null;
  analyzer: string | null;
  has_frame: boolean;
  client_signals: { events?: string[] } | null;
}

interface ScreenChecksResponse {
  status: "not_enabled" | "clear" | "flagged";
  checks: number;
  flagged: number;
  unchecked: number;
  categories: Record<string, number>;
  flagged_turns: number[];
  incidents: Incident[];
}

const fmtTime = (iso: string | null) => (iso ? new Date(iso).toLocaleTimeString() : "—");

/** The flagged frame, fetched with the HR user's token (the endpoint is
 * HR-only, so a plain <img src> without auth headers would be refused). */
function Frame({ sessionId, checkId }: { sessionId: string; checkId: string }) {
  const [url, setUrl] = useState<string | null>(null);
  useEffect(() => {
    let objectUrl: string | null = null;
    fetch(`${API_URL}/api/v1/interview/${sessionId}/screen-checks/${checkId}/frame`, { headers: { ...getAuthHeaders() } })
      .then((r) => (r.ok ? r.blob() : null))
      .then((blob) => {
        if (blob) {
          objectUrl = URL.createObjectURL(blob);
          setUrl(objectUrl);
        }
      })
      .catch(() => setUrl(null));
    return () => {
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [sessionId, checkId]);
  if (!url) return null;
  return (
    <a href={url} target="_blank" rel="noreferrer" className="mt-2 block">
      {/* eslint-disable-next-line @next/next/no-img-element -- auth-fetched blob URL */}
      <img src={url} alt="Screenshot taken when the check was flagged" className="max-h-48 rounded-lg border border-zinc-200" />
    </a>
  );
}

/** HR-only "Screen Integrity" section: what the AI screen check saw while the
 * candidate shared their screen. Possible cheating, stated as observations
 * with the screenshot as evidence — for a person to judge. Renders nothing
 * when the candidate didn't share their screen. */
export default function ScreenIntegrity({ sessionId }: { sessionId?: string }) {
  const [data, setData] = useState<ScreenChecksResponse | null>(null);

  useEffect(() => {
    if (!sessionId) return;
    fetch(`${API_URL}/api/v1/interview/${sessionId}/screen-checks`, { headers: { ...getAuthHeaders() } })
      .then((r) => (r.ok ? r.json() : null))
      .then(setData)
      .catch(() => setData(null));
  }, [sessionId]);

  if (!sessionId || !data || data.status === "not_enabled") return null;
  const flagged = data.status === "flagged";

  return (
    <div
      className={`mt-5 rounded-xl border p-4 ${flagged ? "border-red-200 bg-red-50/40" : "border-zinc-200 bg-white"}`}
      data-testid="screen-integrity"
    >
      <div className="mb-2 flex items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <MonitorSmartphone className="w-4 h-4 text-zinc-500" />
          <h4 className="text-xs font-bold text-zinc-900">Screen Integrity (AI screen check)</h4>
        </div>
        <span
          className={`rounded-full px-2 py-0.5 text-[10px] font-bold ${
            flagged ? "bg-red-100 text-red-700" : "bg-emerald-100 text-emerald-700"
          }`}
        >
          {flagged ? `Possible cheating · ${data.flagged} flagged` : "No issues seen"}
        </span>
      </div>
      <p className="mb-3 text-[11px] leading-relaxed text-zinc-500">
        A snapshot of the shared screen was checked by AI every 10 seconds ({data.checks} checks
        {data.unchecked ? `, ${data.unchecked} could not be checked` : ""}). Flags are observations with the screenshot as
        evidence, not a conclusion — please review them.
      </p>

      {flagged && (
        <>
          <div className="mb-3 flex flex-wrap gap-1.5">
            {Object.entries(data.categories).map(([category, count]) => (
              <span key={category} className="rounded-md bg-white px-2 py-0.5 text-[11px] text-red-700 ring-1 ring-red-200">
                {data.incidents.find((i) => i.category === category)?.label ?? category} × {count}
              </span>
            ))}
            {data.flagged_turns.length > 0 && (
              <span className="rounded-md bg-white px-2 py-0.5 text-[11px] text-zinc-600 ring-1 ring-zinc-200">
                During answer{data.flagged_turns.length > 1 ? "s" : ""} {data.flagged_turns.map((t) => t + 1).join(", ")}
              </span>
            )}
          </div>
          <ul className="space-y-3">
            {data.incidents.map((i) => (
              <li key={i.id} className="rounded-lg border border-zinc-200 bg-white p-3 text-xs">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="font-semibold text-red-700">{i.label}</span>
                  <span className="text-zinc-500">
                    {fmtTime(i.captured_at)}
                    {i.turn_index != null ? ` · answer ${i.turn_index + 1}` : ""}
                    {i.confidence != null ? ` · ${Math.round(i.confidence * 100)}% confidence` : ""}
                  </span>
                </div>
                {i.reason && <p className="mt-1 text-zinc-700">{i.reason}</p>}
                {i.client_signals?.events?.length ? (
                  <p className="mt-1 text-[11px] text-zinc-500">Browser events at the time: {i.client_signals.events.join(", ")}</p>
                ) : null}
                {i.has_frame && <Frame sessionId={sessionId} checkId={i.id} />}
              </li>
            ))}
          </ul>
        </>
      )}
    </div>
  );
}
