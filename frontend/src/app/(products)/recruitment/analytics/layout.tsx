import { redirect } from "next/navigation";
import { HIRING_EDITS_IN_FINAI } from "../_components/ownership";

/** Hiring analytics are Ingenium's reports (see ../_components/ownership.ts).
 * Old links land on Positions instead. */
export default function AnalyticsLayout({ children }: { children: React.ReactNode }) {
  if (!HIRING_EDITS_IN_FINAI) redirect("/recruitment");
  return children;
}
