/** Ingenium is the system of record for hiring: jobs, candidates, stages,
 * offers and panel interviews are managed there (docs/integration/ingenium.md).
 * Fin AI keeps the AI work — resume scoring, fraud checks, AI and telephonic
 * screening — and shows hiring data read-only.
 *
 * While this is false, the recruitment pages hide every control that creates,
 * edits or moves hiring data. It is one switch on purpose: setting it back to
 * true restores the previous screens unchanged. */
export const HIRING_EDITS_IN_FINAI = false;
