import { redirect } from "next/navigation";
import { HIRING_EDITS_IN_FINAI } from "../_components/ownership";

/** Review Inbox lists hiring decisions, which Ingenium owns (see
 * ../_components/ownership.ts). Old links land on Positions instead. */
export default function InboxLayout({ children }: { children: React.ReactNode }) {
  if (!HIRING_EDITS_IN_FINAI) redirect("/recruitment");
  return children;
}
