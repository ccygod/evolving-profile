// 人工体检待测队列（状态服务 /api/ep7/checkup）的前端类型与纯函数。页面只读：领题、提交、结项都由 Agent 经 MCP/命令行完成。
export type CheckupColor = "green" | "orange" | "red";
export type CheckupStatus = "pending" | "in_progress" | "submitted" | "done" | "expired" | "dropped";
export type CheckupCategory = "uncertain" | "user_only" | "high_impact" | "incident" | "calibration";

export type CheckupQuestion = { qid: string; type: "judge" | "pick2" | "pick3" | "spot"; text: string | null; options: Array<{ key: string; text: string | null }> };
export type CheckupAnswer = { choice: string; note?: string };
export type CheckupFollowup = { qid: string; type: string; status: string; why?: string; commit?: string };

export type CheckupItem = {
  id: string; created_at: string; rule: string; category: CheckupCategory; category_label?: string; reason: string; priority: number;
  status: CheckupStatus; calibration?: boolean; expires_at?: string; wait_days?: number; prompt?: string;
  source?: { module?: string; event?: string; at?: string | null } | null; questions: CheckupQuestion[];
  answers?: Record<string, CheckupAnswer>; comment?: string; summary?: string; system_note?: string; followups?: CheckupFollowup[];
  live?: Array<Record<string, string>>; submitted_by?: string; finished_at?: string; completed_at?: string;
};

export type CheckupRule = { id: string; category: CheckupCategory; enabled: boolean; priority: number; when: string; exit: string };

export type CheckupView = {
  available?: boolean; reason?: string; enabled?: boolean; count: number; color: CheckupColor; oldest_wait_days?: number; max_priority?: number;
  weekly_cap?: number; week_used?: number; items?: CheckupItem[]; history?: CheckupItem[]; prompt_all?: string | null; rules?: CheckupRule[];
  checked_at?: string;
};

/** 侧栏与页头的颜色：服务端已按规则算好；拿不到数据时不亮（null），关闭时也不亮。 */
export function checkupColor(view: CheckupView | null | undefined): CheckupColor | null {
  if (!view || view.available === false || view.enabled === false) return null;
  if (!view.count) return "green";
  return view.color === "red" ? "red" : "orange";
}

export const CHECKUP_DOT_CLASS: Record<CheckupColor, string> = {
  green: "bg-emerald-500",
  orange: "bg-amber-500",
  red: "bg-red-500",
};

/** 待测项排序：优先级高的在前，同优先级等得久的在前。 */
export function sortCheckupItems(items: CheckupItem[]): CheckupItem[] {
  return items.slice().sort((a, b) => (b.priority ?? 1) - (a.priority ?? 1) || String(a.created_at).localeCompare(String(b.created_at)));
}

/** 状态在 i18n 里的键：未知状态退回 pending。 */
export function statusKey(status: string | null | undefined): CheckupStatus {
  return (["pending", "in_progress", "submitted", "done", "expired", "dropped"] as const).includes(status as CheckupStatus) ? (status as CheckupStatus) : "pending";
}

/** 某题用户选了哪个选项的文字（历史详情用）。 */
export function answerText(question: CheckupQuestion, answer: CheckupAnswer | undefined): string | null {
  if (!answer) return null;
  const option = question.options.find((row) => row.key === answer.choice);
  return option?.text ? `${answer.choice}. ${option.text}` : answer.choice;
}
