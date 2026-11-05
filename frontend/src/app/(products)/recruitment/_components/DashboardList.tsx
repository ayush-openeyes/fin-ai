"use client";

import { useEffect, useState } from "react";
import Link from "next/link";
import { ChevronLeft, ChevronRight, Download, Loader2, Search, X } from "lucide-react";

import { ErrorBanner } from "@/components/ui/error-banner";
import { Skeleton } from "@/components/ui/skeleton";
import {
  errorMessage,
  listDashboardCandidates,
  type DashboardGroup,
  type DashboardPage,
  type DashboardRow,
  type DashboardSort,
  type StageDates,
} from "@/lib/recruitmentApi";
import { ScoreCell, StageBadge } from "./indicators";

const PAGE_SIZE = 50;

export const DASHBOARD_GROUP_TITLES: Record<DashboardGroup, string> = {
  all: "All candidates",
  evaluating: "In evaluation",
  outcomes: "Offers & hires",
  joined: "Joined",
};

const GROUP_HINTS: Record<DashboardGroup, string> = {
  all: "Every candidate across all positions",
  evaluating: "Screening, shortlist and interview",
  outcomes: "Offer extended or hired",
  joined: "Hired candidates",
};

const SORTS: { value: DashboardSort; label: string; order: "asc" | "desc" }[] = [
  { value: "created_at", label: "Newest first", order: "desc" },
  { value: "name", label: "Name (A–Z)", order: "asc" },
  { value: "job", label: "Position (A–Z)", order: "asc" },
  { value: "stage", label: "Stage", order: "asc" },
  { value: "match_score", label: "Best match", order: "desc" },
  { value: "opened_at", label: "Position opened (newest)", order: "desc" },
  { value: "evaluation_at", label: "Evaluation date (newest)", order: "desc" },
  { value: "offer_at", label: "Offer date (newest)", order: "desc" },
  { value: "hire_at", label: "Hire date (newest)", order: "desc" },
  { value: "joined_at", label: "Joined date (newest)", order: "desc" },
];

/** The tracked milestones, in pipeline order: column label and its date. */
const MILESTONES: { key: keyof StageDates; label: string; hint: string }[] = [
  { key: "evaluation_at", label: "Evaluation", hint: "First moved into screening / interview" },
  { key: "offer_at", label: "Offer", hint: "Offer released" },
  { key: "hire_at", label: "Hire", hint: "Offer accepted" },
  { key: "joined_at", label: "Joined", hint: "Joined the company" },
];

const fmtDate = (iso: string | null) => (iso ? new Date(iso).toLocaleDateString() : "—");
const csvDate = (iso: string | null) => (iso ? new Date(iso).toISOString().slice(0, 10) : "");
const csvCell = (v: string) => (/[",\n]/.test(v) ? `"${v.replace(/"/g, '""')}"` : v);

/** CSV of every row in the current list (all pages), one column per stage date. */
function toCsv(rows: DashboardRow[]): string {
  const header = ["Candidate", "Email", "Position", "Position opened", "Candidate added", "Stage",
    ...MILESTONES.map((m) => `${m.label} date`)];
  const lines = rows.map((r) =>
    [r.candidate.name || "", r.candidate.email || "", r.job.title, csvDate(r.job.opened_at), csvDate(r.created_at),
      r.stage_label || r.stage, ...MILESTONES.map((m) => csvDate(r.dates?.[m.key] ?? null))].map(csvCell).join(","),
  );
  return [header.join(","), ...lines].join("\n");
}

/**
 * The complete list behind a Recruitment dashboard tile: candidates across
 * all positions, searchable, sortable and paged (server-side, so a large
 * pool stays fast). Each row opens the candidate.
 */
export function DashboardList({ group, onClose }: { group: DashboardGroup; onClose: () => void }) {
  const [query, setQuery] = useState("");
  const [debounced, setDebounced] = useState("");
  const [sortIndex, setSortIndex] = useState(0);
  const [page, setPage] = useState(1);
  // The last answer and which request it was for; "loading" is derived from
  // it, so a slow answer for an old search can never overwrite a newer one.
  const [result, setResult] = useState<{ req: string; data?: DashboardPage; error?: string } | null>(null);

  useEffect(() => {
    const t = setTimeout(() => setDebounced(query.trim()), 250);
    return () => clearTimeout(t);
  }, [query]);

  // A new group, search or sort starts again from the first page.
  const key = `${group}|${debounced}|${sortIndex}`;
  const [lastKey, setLastKey] = useState(key);
  if (key !== lastKey) {
    setLastKey(key);
    setPage(1);
  }

  const [exporting, setExporting] = useState(false);
  const [exportError, setExportError] = useState<string | null>(null);
  const exportCsv = async () => {
    setExporting(true);
    setExportError(null);
    try {
      const sort = SORTS[sortIndex]!;
      const rows: DashboardRow[] = [];
      for (let p = 1; p <= 50; p++) {
        const chunk = await listDashboardCandidates({ group, q: debounced || undefined, sort: sort.value, order: sort.order, page: p, pageSize: 100 });
        rows.push(...chunk.items);
        if (rows.length >= chunk.total || chunk.items.length === 0) break;
      }
      const url = URL.createObjectURL(new Blob([toCsv(rows)], { type: "text/csv;charset=utf-8" }));
      const a = document.createElement("a");
      a.href = url;
      a.download = `fin-ai-${group}-stage-dates-${new Date().toISOString().slice(0, 10)}.csv`;
      a.click();
      URL.revokeObjectURL(url);
    } catch (err) {
      setExportError(errorMessage(err));
    } finally {
      setExporting(false);
    }
  };

  const req = `${key}|${page}`;
  useEffect(() => {
    const controller = new AbortController();
    const sort = SORTS[sortIndex]!;
    listDashboardCandidates(
      { group, q: debounced || undefined, sort: sort.value, order: sort.order, page, pageSize: PAGE_SIZE },
      controller.signal,
    )
      .then((data) => setResult({ req, data }))
      .catch((err) => {
        if (!controller.signal.aborted) setResult({ req, error: errorMessage(err) });
      });
    return () => controller.abort();
  }, [group, debounced, sortIndex, page, req]);

  const loading = result?.req !== req;
  // Keep showing the previous rows (dimmed) while the next page loads.
  const data = result?.data ?? null;
  const error = !loading ? (result?.error ?? null) : null;

  const total = data?.total ?? 0;
  const pages = Math.max(1, Math.ceil(total / PAGE_SIZE));
  const from = total ? (page - 1) * PAGE_SIZE + 1 : 0;
  const to = Math.min(page * PAGE_SIZE, total);

  return (
    <section
      aria-label={`${DASHBOARD_GROUP_TITLES[group]} list`}
      className="overflow-hidden rounded-lg border border-blue-200 bg-white"
      data-testid="dashboard-list"
    >
      <div className="flex flex-col gap-2 border-b border-zinc-200 p-3 lg:flex-row lg:items-center">
        <div className="min-w-0 flex-1">
          <h2 className="text-sm font-semibold text-zinc-900">
            {DASHBOARD_GROUP_TITLES[group]}
            <span className="ml-2 font-normal tabular-nums text-zinc-500">{loading && !data ? "" : total.toLocaleString()}</span>
          </h2>
          <p className="text-xs text-zinc-400">{GROUP_HINTS[group]}</p>
        </div>
        <div className="relative lg:w-64">
          <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-zinc-400" />
          <input
            aria-label="Search this list"
            className="h-8 w-full rounded-md border border-zinc-200 bg-white pl-8 pr-2 text-[13px] outline-none focus:border-blue-400"
            onChange={(e) => setQuery(e.target.value)}
            placeholder="Search name, email, skill, position"
            value={query}
          />
        </div>
        <select
          aria-label="Sort list"
          className="h-8 rounded-md border border-zinc-200 bg-white px-2 text-[13px] text-zinc-700 outline-none focus:border-blue-400"
          onChange={(e) => setSortIndex(Number(e.target.value))}
          value={sortIndex}
        >
          {SORTS.map((s, i) => (
            <option key={s.value} value={i}>
              {s.label}
            </option>
          ))}
        </select>
        <button
          className="inline-flex h-8 items-center gap-1.5 rounded-md border border-zinc-200 bg-white px-2.5 text-[13px] text-zinc-700 hover:bg-zinc-50 disabled:opacity-50"
          disabled={exporting || !total}
          onClick={exportCsv}
          type="button"
        >
          {exporting ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Download className="h-3.5 w-3.5" />}
          Export CSV
        </button>
        <button
          aria-label="Close list"
          className="inline-flex h-8 w-8 items-center justify-center rounded-md text-zinc-400 hover:bg-zinc-100 hover:text-zinc-700"
          onClick={onClose}
          type="button"
        >
          <X className="h-4 w-4" />
        </button>
      </div>

      {exportError ? (
        <div className="px-3 pt-3">
          <ErrorBanner message={exportError} />
        </div>
      ) : null}
      {error ? (
        <div className="p-3">
          <ErrorBanner message={error} />
        </div>
      ) : loading && !data ? (
        <div className="space-y-2 p-3">
          {Array.from({ length: 4 }).map((_, i) => (
            <Skeleton className="h-9 w-full" key={i} />
          ))}
        </div>
      ) : total === 0 ? (
        <p className="p-8 text-center text-sm text-zinc-500">
          {debounced ? `No candidates match “${debounced}”.` : "No candidates in this group yet."}
        </p>
      ) : (
        <>
          <div className="overflow-x-auto">
            <table className="w-full text-left text-[13px]">
              <thead className="border-b border-zinc-200 bg-zinc-50 text-xs font-medium text-zinc-500">
                <tr>
                  <th className="px-3 py-2 font-medium">Position</th>
                  <th className="whitespace-nowrap px-3 py-2 font-medium">Opened</th>
                  <th className="px-3 py-2 font-medium">Candidate</th>
                  <th className="whitespace-nowrap px-3 py-2 font-medium">Added</th>
                  <th className="px-3 py-2 font-medium">Stage</th>
                  {MILESTONES.map((m) => (
                    <th className="whitespace-nowrap px-3 py-2 font-medium" key={m.key} title={m.hint}>
                      {m.label} date
                    </th>
                  ))}
                  <th className="px-3 py-2 font-medium" title="How closely the resume matches the job description">Resume Match</th>
                </tr>
              </thead>
              <tbody className={loading ? "opacity-60" : undefined}>
                {data!.items.map((row) => (
                  <tr className="border-b border-zinc-100 last:border-0 hover:bg-zinc-50" key={row.id} data-testid="tracking-row">
                    <td className="px-3 py-2">
                      <Link className="text-zinc-700 hover:text-blue-700 hover:underline" href={`/recruitment/jobs/${row.job.id}`}>
                        {row.job.title}
                      </Link>
                      {row.job.department ? <div className="text-xs text-zinc-400">{row.job.department}</div> : null}
                    </td>
                    <td className="whitespace-nowrap px-3 py-2 text-zinc-500">{fmtDate(row.job.opened_at)}</td>
                    <td className="px-3 py-2">
                      <Link
                        className="font-medium text-zinc-900 hover:text-blue-700 hover:underline"
                        href={`/recruitment/jobs/${row.job_id}/candidates/${row.id}`}
                      >
                        {row.candidate.name || row.candidate.email || "Unnamed candidate"}
                      </Link>
                      {row.candidate.email ? <div className="text-xs text-zinc-400">{row.candidate.email}</div> : null}
                    </td>
                    <td className="whitespace-nowrap px-3 py-2 text-zinc-500">{fmtDate(row.created_at)}</td>
                    <td className="px-3 py-2">
                      <StageBadge stage={row.stage} label={row.stage_label} />
                    </td>
                    {MILESTONES.map((m) => {
                      const iso = row.dates?.[m.key] ?? null;
                      return (
                        <td className={`whitespace-nowrap px-3 py-2 ${iso ? "text-zinc-800" : "text-zinc-300"}`} key={m.key} data-milestone={m.key}>
                          {fmtDate(iso)}
                        </td>
                      );
                    })}
                    <td className="px-3 py-2">
                      <ScoreCell score={row.scores.match_score} />
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <div className="flex items-center justify-between border-t border-zinc-200 px-3 py-2 text-xs text-zinc-500">
            <span className="tabular-nums">
              {from.toLocaleString()}–{to.toLocaleString()} of {total.toLocaleString()}
            </span>
            {pages > 1 ? (
              <span className="flex items-center gap-1">
                <button
                  aria-label="Previous page"
                  className="inline-flex h-7 w-7 items-center justify-center rounded-md hover:bg-zinc-100 disabled:opacity-40"
                  disabled={page <= 1 || loading}
                  onClick={() => setPage((p) => p - 1)}
                  type="button"
                >
                  <ChevronLeft className="h-4 w-4" />
                </button>
                <span className="tabular-nums">
                  Page {page} of {pages}
                </span>
                <button
                  aria-label="Next page"
                  className="inline-flex h-7 w-7 items-center justify-center rounded-md hover:bg-zinc-100 disabled:opacity-40"
                  disabled={page >= pages || loading}
                  onClick={() => setPage((p) => p + 1)}
                  type="button"
                >
                  <ChevronRight className="h-4 w-4" />
                </button>
              </span>
            ) : null}
          </div>
        </>
      )}
    </section>
  );
}
