/**
 * Save an interview or call transcript as a plain-text file. Built in the
 * browser from the transcript already on screen, so it works for anyone who
 * can see it and needs no extra request.
 */
export type TranscriptLine = { speaker: string; text: string };

export function transcriptText(header: [string, string | null | undefined][], lines: TranscriptLine[]): string {
  const head = header.filter(([, v]) => v).map(([k, v]) => `${k}: ${v}`);
  const body = lines.map((l) => `${l.speaker}:\n${(l.text || "").trim()}\n`);
  return [...head, head.length ? "" : null, "Transcript", "----------", "", ...body]
    .filter((x) => x !== null)
    .join("\n");
}

/** "transcript-dana-lee-2026-11-03.txt" */
export function transcriptFilename(who: string | null | undefined, when?: string | null): string {
  const slug = (who || "candidate").toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "") || "candidate";
  const day = (when ? new Date(when) : new Date()).toISOString().slice(0, 10);
  return `transcript-${slug}-${day}.txt`;
}

export function downloadTranscript(filename: string, text: string): void {
  const url = URL.createObjectURL(new Blob([text], { type: "text/plain;charset=utf-8" }));
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

/** The interview's fixed welcome (backend services/interview_opening.py). */
const OPENING_GREETING_END = "How are you doing today?";
export const OPENING_INTRO = "Great! Let's begin with a brief introduction about yourself.";

type Turn = { role: string; text: string };

const norm = (text: string) => (text || "").split(/\s+/).filter(Boolean).join(" ");

/** Candidate answers that count as interview answers: from the self-introduction
 * on when the interview used the scripted welcome, every answer otherwise. */
export function countedAnswers(turns: Turn[]): number {
  const first = turns.find((t) => t.role === "interviewer");
  const all = turns.filter((t) => t.role === "candidate").length;
  if (!first || !norm(first.text).startsWith("Hello") || !norm(first.text).endsWith(OPENING_GREETING_END)) {
    return all;
  }
  const intro = turns.findIndex((t) => t.role === "interviewer" && norm(t.text) === OPENING_INTRO);
  return intro < 0 ? 0 : turns.slice(intro).filter((t) => t.role === "candidate").length;
}

export type QaPair = { n: number; question: string; answer: string };

/** The conversation as numbered question → answer pairs. Interviewer lines in
 * a row form one question; candidate lines until the next question form its
 * answer. A last question with no reply (the closing line) has answer "". */
export function questionAnswerPairs(turns: Turn[]): QaPair[] {
  const pairs: QaPair[] = [];
  let question: string[] = [];
  let answer: string[] = [];
  const push = () => {
    if (question.length || answer.length) {
      pairs.push({ n: pairs.length + 1, question: question.join(" "), answer: answer.join(" ") });
    }
    question = [];
    answer = [];
  };
  for (const t of turns) {
    const text = (t.text || "").trim();
    if (!text) continue;
    if (t.role === "interviewer") {
      if (answer.length) push();
      question.push(text);
    } else {
      answer.push(text);
    }
  }
  push();
  return pairs;
}
