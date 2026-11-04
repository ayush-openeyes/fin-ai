import { questionAnswerPairs } from "@/lib/transcript";

/** The interview as numbered questions, each with the candidate's answer
 * underneath, so a reviewer reads every answer in the context it was given. */
export function InterviewQa({ turns }: { turns: { role: string; text: string }[] }) {
  const pairs = questionAnswerPairs(turns);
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
