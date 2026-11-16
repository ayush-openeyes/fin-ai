import { questionAnswerPairs } from "@/lib/transcript";

/** The interview as numbered questions, each with the candidate's answer
 * underneath, so a reviewer reads every answer in the context it was given. */
export function InterviewQa({
  turns,
  hrQuestions = [],
}: {
  turns: { role: string; text: string }[];
  /** HR's own questions for this interview, marked in the list. */
  hrQuestions?: string[];
}) {
  const pairs = questionAnswerPairs(turns);
  const fromHr = new Set(hrQuestions.map((q) => q.split(/\s+/).join(" ")));
  if (pairs.length === 0) return <p className="text-[13px] text-zinc-400">No transcript recorded.</p>;
  return (
    <ol className="space-y-3">
      {pairs.map((p) => (
        <li key={p.n} className="rounded-xl border border-zinc-200 bg-white p-3.5">
          <div className="flex gap-2.5">
            <span className="mt-0.5 inline-flex h-6 min-w-6 shrink-0 items-center justify-center rounded-md bg-blue-50 px-1 text-[11px] font-bold text-blue-700">
              Q{p.n}
            </span>
            <p className="text-[13px] font-semibold leading-relaxed text-zinc-900">
              {p.question || <span className="font-normal italic text-zinc-400">(no question recorded)</span>}
              {fromHr.has(p.question.split(/\s+/).join(" ")) && (
                <span className="ml-2 inline-flex rounded bg-violet-50 px-1.5 py-0.5 align-middle text-[10px] font-semibold text-violet-700">
                  HR question
                </span>
              )}
            </p>
          </div>
          <div className="mt-2 flex gap-2.5">
            <span className="mt-0.5 inline-flex h-6 min-w-6 shrink-0 items-center justify-center rounded-md bg-zinc-100 px-1 text-[11px] font-bold text-zinc-600">
              A
            </span>
            <p className="whitespace-pre-wrap text-[13px] leading-relaxed text-zinc-700">
              {p.answer || <span className="italic text-zinc-400">No answer recorded.</span>}
            </p>
          </div>
        </li>
      ))}
    </ol>
  );
}
