// 记忆的来源与生命周期标签（EP 7.0）：把 API 在记忆元数据里写的 ep_* 字段翻成人话，纯函数便于单测。
// 与 host-adapter 的 recall_delivery 同一套文案，保证控制台和注入给模型的说法一致。
export type ProvenanceTone = "neutral" | "warn" | "muted" | "info";
export type ProvenanceBadge = { key: string; label: string; tone: ProvenanceTone; hint?: string };

export const SOURCE_AUTHORITY_LABELS: Record<string, string> = {
  user_stated: "用户本人陈述",
  user_confirmed: "用户确认过",
  unknown_legacy: "旧数据·来源未标注",
  assistant_unconfirmed: "助手陈述·用户未确认",
  external_text: "外部文本转述",
  system_inferred: "系统归纳",
};

type Meta = Record<string, unknown>;
const truthy = (value: unknown) => ["true", "1", "yes"].includes(String(value ?? "").trim().toLowerCase());
const ids = (value: unknown) => String(value ?? "").split(",").map((part) => part.trim()).filter(Boolean);
const day = (value: unknown) => {
  const text = String(value ?? "");
  return /^\d{4}-\d{2}-\d{2}/.test(text) ? text.slice(0, 10) : null;
};

/**
 * 一条记忆要显示的标签。
 * - 来源等级：优先用 API 存的 ep_source_authority；没有时按 source_role / statement_kind 判助手陈述。
 * - “已被取代”（旧值，新值另有一条）与“冲突（两条都保留）”分开显示，别混成一个词。
 */
export function memoryProvenanceBadges(memory: { metadata?: Meta | null; superseded_by_id?: string | null; supersession_scope?: string | null } | null | undefined): ProvenanceBadge[] {
  if (!memory) return [];
  const meta: Meta = memory.metadata && typeof memory.metadata === "object" ? memory.metadata : {};
  const badges: ProvenanceBadge[] = [];

  let authority = String(meta.ep_source_authority ?? "").trim();
  if (!authority) {
    const role = String(meta.source_role ?? "").trim();
    const kind = String(meta.statement_kind ?? "").trim();
    if (role === "assistant" || kind === "assistant_statement" || kind === "assistant_proposal") authority = "assistant_unconfirmed";
  }
  if (authority && SOURCE_AUTHORITY_LABELS[authority]) {
    const basis = String(meta.ep_source_authority_basis ?? "").trim();
    badges.push({
      key: "authority", label: SOURCE_AUTHORITY_LABELS[authority],
      tone: authority === "assistant_unconfirmed" || authority === "external_text" || authority === "unknown_legacy" ? "warn" : "neutral",
      hint: basis ? `判定依据：${basis}` : undefined,
    });
  }

  if (truthy(meta.ep_host_generated_source)) {
    badges.push({ key: "host-generated", label: "来源是宿主压缩摘要", tone: "warn", hint: "宿主模型写的回顾，不是用户原话；转述不升权。" });
  }

  const newer = String(memory.superseded_by_id ?? meta.ep_superseded_by ?? "").trim();
  if (newer) {
    const when = day(meta.ep_superseded_at ?? meta.ep_valid_to);
    badges.push({ key: "superseded", label: "已被取代", tone: "muted", hint: `${when ? `${when} 起失效；` : ""}新值：${newer}${memory.supersession_scope ? `；范围：${memory.supersession_scope}` : ""}` });
  }
  const replaced = ids(meta.ep_supersedes);
  if (replaced.length) {
    const when = day(meta.ep_supersedes_at);
    badges.push({ key: "supersedes", label: `取代了 ${replaced.length} 条旧值`, tone: "info", hint: `${when ? `${when} 起；` : ""}${replaced.slice(0, 3).join("、")}` });
  }
  const conflicts = ids(meta.ep_conflict_with);
  if (conflicts.length) {
    const reason = String(meta.ep_conflict_reason ?? "").trim();
    badges.push({ key: "conflict", label: "冲突（两条都保留）", tone: "warn", hint: `${reason ? `${reason}；` : ""}与：${conflicts.slice(0, 3).join("、")}` });
  }
  if (String(meta.ep_needs_review ?? "").trim().toLowerCase() === "true") {
    badges.push({ key: "needs-review", label: "待复核", tone: "warn", hint: "它所依据的原始记录已被取代，这条归纳待复核。" });
  }
  return badges;
}
