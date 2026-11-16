"use client";

import { useCallback, useEffect, useMemo, useState } from "react";
import { Pencil, Plus, Trash2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { ErrorBanner } from "@/components/ui/error-banner";
import { Skeleton } from "@/components/ui/skeleton";
import { useToast } from "@/components/ui/toast";
import {
  QUESTION_TYPE_LABELS,
  createBankQuestion,
  deleteBankQuestion,
  errorMessage,
  listBankQuestions,
  listJobs,
  updateBankQuestion,
  type BankQuestion,
  type Job,
  type QuestionType,
} from "@/lib/recruitmentApi";
import { useRecruitment } from "../_components/RecruitmentShell";
import { cn } from "@/lib/utils";

const inputCls =
  "h-9 w-full rounded-md border border-zinc-200 bg-white px-2.5 text-[13px] text-zinc-900 outline-none focus:border-zinc-400";

type Draft = { id?: string; text: string; interview_type: QuestionType; role_id: string };
const EMPTY: Draft = { text: "", interview_type: "general", role_id: "" };

/** HR's interview question bank (0007447): HR admins add, edit, disable and
 * delete; recruiters and hiring managers see it read-only and pick from it
 * when scheduling an AI interview. */
export default function QuestionBankPage() {
  const { can } = useRecruitment();
  const { toast } = useToast();
  const [questions, setQuestions] = useState<BankQuestion[] | null>(null);
  const [canManage, setCanManage] = useState(false);
  const [jobs, setJobs] = useState<Job[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [typeFilter, setTypeFilter] = useState<"" | QuestionType>("");
  const [jobFilter, setJobFilter] = useState("");
  const [showDisabled, setShowDisabled] = useState(true);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [saving, setSaving] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      const res = await listBankQuestions({ include_inactive: true });
      setQuestions(res.questions);
      setCanManage(res.can_manage);
      setError(null);
    } catch (err) {
      setError(errorMessage(err));
    }
  }, []);

  useEffect(() => {
    if (!can("view_questions")) return;
    let cancelled = false;
    listBankQuestions({ include_inactive: true })
      .then((res) => {
        if (cancelled) return;
        setQuestions(res.questions);
        setCanManage(res.can_manage);
      })
      .catch((err) => !cancelled && setError(errorMessage(err)));
    listJobs()
      .then((list) => !cancelled && setJobs(list))
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, [can]);

  const shown = useMemo(
    () =>
      (questions ?? []).filter(
        (q) =>
          (!typeFilter || q.interview_type === typeFilter) &&
          (!jobFilter || (jobFilter === "all" ? q.role_id === null : q.role_id === jobFilter || q.role_id === null)) &&
          (showDisabled || q.active),
      ),
    [questions, typeFilter, jobFilter, showDisabled],
  );

  if (!can("view_questions")) {
    return (
      <div className="mx-auto max-w-3xl px-4 py-10 text-sm text-zinc-600">
        Your role doesn&rsquo;t have access to the interview question bank.
      </div>
    );
  }

  const save = async () => {
    if (!draft || draft.text.trim().length < 3) return;
    setSaving(true);
    try {
      if (draft.id) {
        await updateBankQuestion(draft.id, {
          text: draft.text.trim(),
          interview_type: draft.interview_type,
          ...(draft.role_id ? { role_id: draft.role_id } : { clear_role: true }),
        });
        toast("success", "Question updated");
      } else {
        await createBankQuestion({ text: draft.text.trim(), interview_type: draft.interview_type, role_id: draft.role_id || null });
        toast("success", "Question added");
      }
      setDraft(null);
      await load();
    } catch (err) {
      toast("error", errorMessage(err));
    } finally {
      setSaving(false);
    }
  };

  const toggle = async (q: BankQuestion) => {
    try {
      await updateBankQuestion(q.id, { active: !q.active });
      await load();
    } catch (err) {
      toast("error", errorMessage(err));
    }
  };

  const remove = async (id: string) => {
    try {
      await deleteBankQuestion(id);
      setConfirmDelete(null);
      toast("success", "Question deleted");
      await load();
    } catch (err) {
      toast("error", errorMessage(err));
    }
  };

  return (
    <div className="mx-auto max-w-5xl space-y-5 px-4 py-6 sm:px-6 lg:px-8">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h1 className="text-xl font-semibold text-zinc-900">Interview question bank</h1>
          <p className="mt-1 max-w-2xl text-[13px] text-zinc-500">
            Questions Fin AI can ask in AI interviews. When scheduling, choose Default (Fin AI&rsquo;s own questions),
            Custom (only these) or Mixed (these first, then Fin AI&rsquo;s). Disabled questions stay here but aren&rsquo;t
            offered when scheduling.
          </p>
        </div>
        {canManage ? (
          <Button size="sm" onClick={() => setDraft({ ...EMPTY, role_id: jobFilter && jobFilter !== "all" ? jobFilter : "" })}>
            <Plus className="mr-1 h-4 w-4" /> Add question
          </Button>
        ) : (
          <span className="rounded-full bg-zinc-100 px-3 py-1 text-xs font-medium text-zinc-600">
            View only — HR admins manage this list
          </span>
        )}
      </div>

      {draft && (
        <div className="space-y-3 rounded-lg border border-zinc-200 bg-white p-4">
          <label className="block">
            <span className="mb-1 block text-xs font-medium text-zinc-600">Question</span>
            <textarea
              aria-label="Question text"
              value={draft.text}
              onChange={(e) => setDraft({ ...draft, text: e.target.value })}
              maxLength={500}
              rows={2}
              placeholder="e.g. Walk me through how you would test a login page."
              className={cn(inputCls, "h-auto py-2")}
            />
          </label>
          <div className="grid gap-3 sm:grid-cols-2">
            <label className="block">
              <span className="mb-1 block text-xs font-medium text-zinc-600">Interview type</span>
              <select
                aria-label="Interview type"
                value={draft.interview_type}
                onChange={(e) => setDraft({ ...draft, interview_type: e.target.value as QuestionType })}
                className={inputCls}
              >
                {(Object.keys(QUESTION_TYPE_LABELS) as QuestionType[]).map((t) => (
                  <option key={t} value={t}>{QUESTION_TYPE_LABELS[t]}</option>
                ))}
              </select>
            </label>
            <label className="block">
              <span className="mb-1 block text-xs font-medium text-zinc-600">Job role</span>
              <select
                aria-label="Job role"
                value={draft.role_id}
                onChange={(e) => setDraft({ ...draft, role_id: e.target.value })}
                className={inputCls}
              >
                <option value="">All job roles</option>
                {jobs.map((j) => (
                  <option key={j.id} value={j.id}>{j.title}</option>
                ))}
              </select>
            </label>
          </div>
          <div className="flex justify-end gap-2">
            <Button variant="ghost" size="sm" onClick={() => setDraft(null)}>Cancel</Button>
            <Button size="sm" onClick={save} disabled={saving || draft.text.trim().length < 3}>
              {saving ? "Saving…" : draft.id ? "Save changes" : "Add question"}
            </Button>
          </div>
        </div>
      )}

      <div className="flex flex-wrap items-center gap-3">
        <select aria-label="Filter by type" value={typeFilter} onChange={(e) => setTypeFilter(e.target.value as "" | QuestionType)} className={cn(inputCls, "w-auto")}>
          <option value="">All types</option>
          {(Object.keys(QUESTION_TYPE_LABELS) as QuestionType[]).map((t) => (
            <option key={t} value={t}>{QUESTION_TYPE_LABELS[t]}</option>
          ))}
        </select>
        <select aria-label="Filter by job" value={jobFilter} onChange={(e) => setJobFilter(e.target.value)} className={cn(inputCls, "w-auto")}>
          <option value="">All jobs</option>
          <option value="all">Only &ldquo;all job roles&rdquo;</option>
          {jobs.map((j) => (
            <option key={j.id} value={j.id}>{j.title}</option>
          ))}
        </select>
        <label className="flex items-center gap-2 text-[13px] text-zinc-600">
          <input type="checkbox" checked={showDisabled} onChange={(e) => setShowDisabled(e.target.checked)} />
          Show disabled
        </label>
        {questions && <span className="text-xs text-zinc-500">{shown.length} of {questions.length} questions</span>}
      </div>

      {error && <ErrorBanner message={error} />}

      {questions === null && !error ? (
        <Skeleton className="h-40 w-full" />
      ) : shown.length === 0 ? (
        <div className="rounded-lg border border-dashed border-zinc-300 bg-white p-8 text-center text-sm text-zinc-500">
          {questions && questions.length > 0 ? "No questions match these filters." : canManage ? "No questions yet. Add the first one." : "No questions yet."}
        </div>
      ) : (
        <div className="overflow-x-auto rounded-lg border border-zinc-200 bg-white">
          <table className="w-full text-left text-[13px]">
            <thead className="border-b border-zinc-200 bg-zinc-50 text-xs font-semibold text-zinc-600">
              <tr>
                <th className="px-4 py-2.5">Question</th>
                <th className="px-4 py-2.5">Type</th>
                <th className="px-4 py-2.5">Job role</th>
                <th className="px-4 py-2.5">Status</th>
                {canManage && <th className="px-4 py-2.5 text-right">Actions</th>}
              </tr>
            </thead>
            <tbody className="divide-y divide-zinc-100">
              {shown.map((q) => (
                <tr key={q.id} className={cn(!q.active && "text-zinc-400")}>
                  <td className="max-w-md px-4 py-3">{q.text}</td>
                  <td className="whitespace-nowrap px-4 py-3">{QUESTION_TYPE_LABELS[q.interview_type] ?? q.interview_type}</td>
                  <td className="whitespace-nowrap px-4 py-3">{q.role_title ?? "All job roles"}</td>
                  <td className="whitespace-nowrap px-4 py-3">
                    <span className={cn("rounded-full px-2 py-0.5 text-xs font-medium", q.active ? "bg-emerald-50 text-emerald-700" : "bg-zinc-100 text-zinc-500")}>
                      {q.active ? "Active" : "Disabled"}
                    </span>
                  </td>
                  {canManage && (
                    <td className="whitespace-nowrap px-4 py-3 text-right">
                      {confirmDelete === q.id ? (
                        <span className="inline-flex items-center gap-2">
                          <span className="text-xs text-zinc-600">Delete for good?</span>
                          <Button size="sm" variant="ghost" onClick={() => setConfirmDelete(null)}>No</Button>
                          <Button size="sm" onClick={() => void remove(q.id)}>Delete</Button>
                        </span>
                      ) : (
                        <span className="inline-flex items-center gap-1">
                          <button
                            type="button"
                            aria-label={`Edit ${q.text}`}
                            onClick={() => setDraft({ id: q.id, text: q.text, interview_type: q.interview_type, role_id: q.role_id ?? "" })}
                            className="rounded p-1.5 text-zinc-500 hover:bg-zinc-100 hover:text-zinc-900"
                          >
                            <Pencil className="h-4 w-4" />
                          </button>
                          <button
                            type="button"
                            onClick={() => void toggle(q)}
                            className="rounded px-2 py-1 text-xs font-medium text-zinc-600 hover:bg-zinc-100 hover:text-zinc-900"
                          >
                            {q.active ? "Disable" : "Enable"}
                          </button>
                          <button
                            type="button"
                            aria-label={`Delete ${q.text}`}
                            onClick={() => setConfirmDelete(q.id)}
                            className="rounded p-1.5 text-rose-600 hover:bg-rose-50"
                          >
                            <Trash2 className="h-4 w-4" />
                          </button>
                        </span>
                      )}
                    </td>
                  )}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
