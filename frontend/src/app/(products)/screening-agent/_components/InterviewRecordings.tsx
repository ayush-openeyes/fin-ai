"use client";

import { useEffect, useState } from "react";
import { Video } from "lucide-react";

import { getAuthHeaders } from "@/lib/auth";
import { getApiBaseUrl } from "@/lib/apiConfig";

const API_URL = getApiBaseUrl();

type Recording = {
  kind: "camera" | "screen";
  status: "recording" | "complete" | "incomplete" | "expired";
  size_bytes: number;
  mime_type: string;
  file_name: string | null;
  created_at: string | null;
  completed_at: string | null;
  url: string | null;
};
type RecordingsResponse = { recordings: Recording[]; retention_days: number };

const KIND_LABEL: Record<Recording["kind"], string> = {
  camera: "Camera & microphone",
  screen: "Shared screen",
};
const STATUS_NOTE: Record<Recording["status"], string> = {
  complete: "",
  recording: "Not finished (the candidate's tab may have closed)",
  incomplete: "Interview left early — recorded up to that point",
  expired: "Deleted after the retention period",
};

function sizeLabel(bytes: number) {
  return bytes >= 1024 * 1024 ? `${(bytes / 1024 / 1024).toFixed(1)} MB` : `${Math.max(1, Math.round(bytes / 1024))} KB`;
}

/** HR-only: the interview's recordings (camera + mic, shared screen), saved
 * on our server and played from a short-lived signed link. Renders nothing
 * for an interview that was not recorded. */
export default function InterviewRecordings({ sessionId }: { sessionId?: string }) {
  const [data, setData] = useState<RecordingsResponse | null>(null);

  useEffect(() => {
    if (!sessionId) return;
    fetch(`${API_URL}/api/v1/interview/${sessionId}/recordings`, { headers: { ...getAuthHeaders() } })
      .then((r) => (r.ok ? r.json() : null))
      .then(setData)
      .catch(() => setData(null));
  }, [sessionId]);

  if (!sessionId || !data || data.recordings.length === 0) return null;

  return (
    <div className="mt-5 rounded-xl border border-zinc-200 bg-white p-4" data-testid="interview-recordings">
      <div className="mb-2 flex items-center gap-2">
        <Video className="w-4 h-4 text-zinc-500" />
        <h4 className="text-xs font-bold text-zinc-900">Interview recordings</h4>
      </div>
      <p className="mb-3 text-[11px] leading-relaxed text-zinc-500">
        Recorded with the candidate&rsquo;s consent and stored on our server for {data.retention_days} days.
      </p>
      <div className="grid gap-4 md:grid-cols-2">
        {data.recordings.map((r) => (
          <div key={r.kind} className="rounded-lg border border-zinc-200 p-3">
            <div className="mb-2 flex flex-wrap items-center justify-between gap-2 text-xs">
              <span className="font-semibold text-zinc-800">{KIND_LABEL[r.kind] ?? r.kind}</span>
              <span className="text-zinc-500">
                {sizeLabel(r.size_bytes)}
                {r.created_at ? ` · ${new Date(r.created_at).toLocaleString()}` : ""}
              </span>
            </div>
            {r.url ? (
              <video
                aria-label={`${KIND_LABEL[r.kind] ?? r.kind} recording`}
                className="w-full rounded-md bg-black"
                controls
                preload="metadata"
                src={`${API_URL}${r.url}`}
              />
            ) : null}
            {STATUS_NOTE[r.status] ? (
              <p className="mt-2 text-[11px] text-amber-700">{STATUS_NOTE[r.status]}</p>
            ) : null}
            {r.url ? (
              <a
                className="mt-2 inline-block text-[11px] font-medium text-blue-600 hover:underline"
                download={r.file_name ?? undefined}
                href={`${API_URL}${r.url}`}
              >
                Download {r.file_name}
              </a>
            ) : null}
          </div>
        ))}
      </div>
    </div>
  );
}
