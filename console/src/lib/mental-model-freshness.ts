/** What the API says about a mental model under the `on_demand` refresh policy; absent under `always`. */
export type MentalModelFreshness = {
  state: "current" | "new_evidence" | "source_changed";
  notice: string | null;
  new_evidence: number;
  evidence_needed: number;
  refresh_due: boolean;
};

type Judged = { is_stale?: boolean | null; freshness?: MentalModelFreshness | null };

/**
 * One short remark for a list row, "" when there is nothing to say. New memories alone do not make a
 * page wrong, so only a changed source is called out of date.
 */
export function freshnessRemark({ is_stale, freshness }: Judged): string {
  if (!freshness) return is_stale ? "有新记忆未纳入" : "";
  if (freshness.state === "source_changed") return "来源已变，可能过时";
  return freshness.state === "new_evidence" ? `有 ${freshness.new_evidence} 条相关新记忆` : "";
}
