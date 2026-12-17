import type { Ep7Resource } from "@/lib/ep7";

// EP 7.0 全链路节点：写入 → 取代判定 → 检索各臂 → 标注不拒绝的投递 → 回执 → 结果信号 → 评测/效用 → 规则与机制登记 → 模型分档。
// 每个节点都指向一个控制台页面（href 是 bankRoute 的后缀），overview 角标取自 /api/ep7/overview 的 nodes。
export type ChainNode = {
  id: string; step: number; title: string; detail: string; badgeKey: string; resource: Ep7Resource; href: string; page: string; kind: "main" | "support";
};

export const CHAIN_NODES: ChainNode[] = [
  { id: "write", step: 1, title: "写入", detail: "对话与来源入库，原始记录只追加", badgeKey: "write", resource: "supersession", href: "?view=data&subTab=lifecycle", page: "记忆 · 取代链与信号", kind: "main" },
  { id: "supersession", step: 2, title: "取代判定", detail: "重复、数值取代、冲突、待复核；按 scope 标记不删除", badgeKey: "supersession", resource: "supersession", href: "?view=data&subTab=lifecycle#supersession", page: "记忆 · 取代链与信号", kind: "main" },
  { id: "retrieval", step: 3, title: "检索各臂", detail: "词法、向量、实体、时间线各臂并行召回", badgeKey: "retrieval", resource: "eval", href: "?view=recall", page: "召回分析", kind: "main" },
  { id: "delivery", step: 4, title: "标注不拒绝的投递", detail: "拿不准的候选照样给，带置信度、来源、时间", badgeKey: "delivery", resource: "turn-traces", href: "?view=flow", page: "链路", kind: "main" },
  { id: "receipt", step: 5, title: "回执", detail: "每轮的候选集、分数、策略与代码版本", badgeKey: "receipt", resource: "turn-traces", href: "?view=eval#turn-traces", page: "评测 · 回执轨迹", kind: "main" },
  { id: "outcome", step: 6, title: "结果信号", detail: "纠正、重问、测试失败、回滚等事后信号", badgeKey: "outcome", resource: "outcome-signals", href: "?view=data&subTab=lifecycle#outcome", page: "记忆 · 取代链与信号", kind: "main" },
  { id: "eval", step: 7, title: "评测 / 效用", detail: "分组命中率、对朴素基线净值；效用闭环待接入", badgeKey: "eval", resource: "eval", href: "?view=eval", page: "评测", kind: "main" },
  { id: "registry", step: 8, title: "规则与机制登记", detail: "补偿类与不变类机制、到期日、休眠建议", badgeKey: "registry", resource: "evolution", href: "?view=evolution", page: "进化与约束", kind: "main" },
  { id: "tiers", step: 9, title: "模型分档", detail: "各模型当前能力档与依据，决定给多少原料", badgeKey: "tiers", resource: "evolution", href: "?view=evolution#tiers", page: "进化与约束", kind: "main" },
  { id: "preference", step: 0, title: "偏好治理", detail: "层级、作用域、硬谓词、评审队列", badgeKey: "preference", resource: "preference-governance", href: "?view=data&subTab=preferences", page: "记忆 · 多维度偏好", kind: "support" },
  { id: "kb", step: 0, title: "知识库治理", detail: "漂移、待复核、零结果分流、合并账本", badgeKey: "rules", resource: "kb-governance", href: "?view=knowledge&kbTab=governance", page: "知识库 · 治理", kind: "support" },
  { id: "budget", step: 0, title: "预算与离账用量", detail: "各调用方 Token 用量", badgeKey: "budget", resource: "budget", href: "?view=evolution#budget", page: "进化与约束", kind: "support" },
  { id: "utility", step: 0, title: "效用闭环", detail: "K9 效用看板（接口未定，先留位）", badgeKey: "utility", resource: "utility", href: "?view=eval#utility", page: "评测 · 效用", kind: "support" },
];

export const CHAIN_VIEWS = new Set(["data", "recall", "flow", "eval", "evolution", "knowledge", "profile", "documents", "agent-memory"]);

export function chainView(href: string): string | null {
  return new URLSearchParams(href.slice(href.indexOf("?") + 1).split("#")[0]).get("view");
}
