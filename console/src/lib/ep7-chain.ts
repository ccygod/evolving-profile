import type { Ep7Resource } from "@/lib/ep7";

// EP 7.0 全链路节点：写入 → 取代判定 → 检索各臂 → 标注不拒绝的投递 → 回执 → 结果信号 → 评测/效用 → 规则与机制登记 → 模型分档。
// 每个节点都指向一个控制台页面（href 是 bankRoute 的后缀），overview 角标取自 /api/ep7/overview 的 nodes。
export type ChainNode = {
  id: string; step: number; title: string; detail: string; badgeKey: string; resource: Ep7Resource; href: string; page: string; kind: "main" | "support";
  /** 英文界面用的同义文案（中文为准）。 */
  en: { title: string; detail: string; page: string };
};

export const CHAIN_NODES: ChainNode[] = [
  { id: "write", step: 1, title: "写入", detail: "对话与来源入库，原始记录只追加", badgeKey: "write", resource: "supersession", href: "?view=data&subTab=lifecycle", page: "用户记忆 · 取代链与信号", kind: "main", en: { title: "Write", detail: "Chats and sources are stored; raw records are append-only", page: "User memory · Supersession & signals" } },
  { id: "supersession", step: 2, title: "取代判定", detail: "重复、数值取代、冲突、待复核；按 scope 标记不删除", badgeKey: "supersession", resource: "supersession", href: "?view=data&subTab=lifecycle#supersession", page: "用户记忆 · 取代链与信号", kind: "main", en: { title: "Supersession", detail: "Duplicates, value updates, conflicts, needs-review; marked by scope, never deleted", page: "User memory · Supersession & signals" } },
  { id: "retrieval", step: 3, title: "检索各臂", detail: "词法、向量、实体、时间线各臂并行召回", badgeKey: "retrieval", resource: "eval", href: "?view=recall", page: "Recall", kind: "main", en: { title: "Retrieval arms", detail: "Lexical, vector, entity and timeline arms recall in parallel", page: "Recall" } },
  { id: "delivery", step: 4, title: "标注不拒绝的投递", detail: "拿不准的候选照样给，带置信度、来源、时间", badgeKey: "delivery", resource: "turn-traces", href: "?view=flow", page: "链路", kind: "main", en: { title: "Annotate, don't reject", detail: "Uncertain candidates are still delivered, with confidence, source and time", page: "Flow" } },
  { id: "receipt", step: 5, title: "回执", detail: "每轮的候选集、分数、策略与代码版本", badgeKey: "receipt", resource: "turn-traces", href: "?view=eval#turn-traces", page: "评测 · 回执轨迹", kind: "main", en: { title: "Receipts", detail: "Per-turn candidates, scores, policy and code version", page: "Evaluation · Turn receipts" } },
  { id: "outcome", step: 6, title: "结果信号", detail: "纠正、重问、测试失败、回滚等事后信号", badgeKey: "outcome", resource: "outcome-signals", href: "?view=data&subTab=lifecycle#outcome", page: "用户记忆 · 取代链与信号", kind: "main", en: { title: "Outcome signals", detail: "Corrections, re-asks, test failures, rollbacks after the fact", page: "User memory · Supersession & signals" } },
  { id: "eval", step: 7, title: "评测 / 效用", detail: "分组命中率、对朴素基线净值", badgeKey: "eval", resource: "eval", href: "?view=eval", page: "评测", kind: "main", en: { title: "Eval / utility", detail: "Hit rate by group and net value over a naive baseline", page: "Evaluation" } },
  { id: "registry", step: 8, title: "规则与机制登记", detail: "补偿类与不变类机制、到期日、休眠建议", badgeKey: "registry", resource: "evolution", href: "?view=evolution", page: "进化与约束", kind: "main", en: { title: "Rules & mechanism registry", detail: "Compensating vs invariant mechanisms, expiry, sunset advice", page: "Evolution & constraints" } },
  { id: "tiers", step: 9, title: "模型分档", detail: "各模型当前能力档与依据，决定给多少原料", badgeKey: "tiers", resource: "evolution", href: "?view=evolution#tiers", page: "进化与约束", kind: "main", en: { title: "Model tiers", detail: "Current tier and basis per model; decides how much raw material to give", page: "Evolution & constraints" } },
  { id: "preference", step: 0, title: "偏好治理", detail: "层级、作用域、硬谓词、评审队列", badgeKey: "preference", resource: "preference-governance", href: "?view=data&subTab=preferences", page: "用户记忆 · 多维度偏好", kind: "support", en: { title: "Preference governance", detail: "Tiers, scopes, hard predicates, review queue", page: "User memory · Preferences" } },
  { id: "kb", step: 0, title: "知识库治理", detail: "漂移、待复核、零结果分流、合并账本", badgeKey: "rules", resource: "kb-governance", href: "?view=knowledge&kbTab=governance", page: "知识库 · 治理", kind: "support", en: { title: "Knowledge-base governance", detail: "Drift, pending review, zero-result triage, merge ledger", page: "Knowledge base · Governance" } },
  { id: "budget", step: 0, title: "预算与离账用量", detail: "各调用方 Token 用量", badgeKey: "budget", resource: "budget", href: "?view=evolution#budget", page: "进化与约束", kind: "support", en: { title: "Budget & off-ledger usage", detail: "Token usage per caller", page: "Evolution & constraints" } },
  { id: "utility", step: 0, title: "效用闭环", detail: "K9 效用看板：相对无记忆的净胜率、最有害的记忆", badgeKey: "utility", resource: "utility", href: "?view=eval#utility", page: "评测 · 效用看板", kind: "support", en: { title: "Utility loop", detail: "K9 utility board: net win versus no memory, most harmful memories", page: "Evaluation · Utility" } },
];

export const CHAIN_VIEWS = new Set(["data", "recall", "flow", "eval", "evolution", "knowledge", "profile", "documents", "agent-memory"]);

export function chainView(href: string): string | null {
  return new URLSearchParams(href.slice(href.indexOf("?") + 1).split("#")[0]).get("view");
}
