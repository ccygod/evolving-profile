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

export const SOURCE_AUTHORITY_LABELS_EN: Record<string, string> = {
  user_stated: "Stated by user",
  user_confirmed: "Confirmed by user",
  unknown_legacy: "Legacy · source not marked",
  assistant_unconfirmed: "Assistant statement · unconfirmed",
  external_text: "External text paraphrase",
  system_inferred: "System inferred",
};

type Meta = Record<string, unknown>;
type Tx = (zh: string, en: string) => string;
const zhOnly: Tx = (zh) => zh;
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
export function memoryProvenanceBadges(memory: { metadata?: Meta | null; superseded_by_id?: string | null; supersession_scope?: string | null } | null | undefined, tx: Tx = zhOnly): ProvenanceBadge[] {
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
    const label = tx(SOURCE_AUTHORITY_LABELS[authority], SOURCE_AUTHORITY_LABELS_EN[authority] ?? authority);
    const basis = String(meta.ep_source_authority_basis ?? "").trim();
    badges.push({
      key: "authority", label,
      tone: authority === "assistant_unconfirmed" || authority === "external_text" || authority === "unknown_legacy" ? "warn" : "neutral",
      hint: basis ? tx(`判定依据：${basis}`, `Basis: ${basis}`) : undefined,
    });
  }

  if (truthy(meta.ep_host_generated_source)) {
    badges.push({ key: "host-generated", label: tx("来源是宿主压缩摘要", "Source is a host compaction summary"), tone: "warn", hint: tx("宿主模型写的回顾，不是用户原话；转述不升权。", "A recap written by the host model, not the user's words; paraphrase does not gain authority.") });
  }

  const newer = String(memory.superseded_by_id ?? meta.ep_superseded_by ?? "").trim();
  if (newer) {
    const when = day(meta.ep_superseded_at ?? meta.ep_valid_to);
    badges.push({ key: "superseded", label: tx("已被取代", "Superseded"), tone: "muted", hint: tx(`${when ? `${when} 起失效；` : ""}新值：${newer}${memory.supersession_scope ? `；范围：${memory.supersession_scope}` : ""}`, `${when ? `Invalid since ${when}; ` : ""}newer: ${newer}${memory.supersession_scope ? `; scope: ${memory.supersession_scope}` : ""}`) });
  }
  const replaced = ids(meta.ep_supersedes);
  if (replaced.length) {
    const when = day(meta.ep_supersedes_at);
    badges.push({ key: "supersedes", label: tx(`取代了 ${replaced.length} 条旧值`, `Supersedes ${replaced.length} older`), tone: "info", hint: `${when ? tx(`${when} 起；`, `Since ${when}; `) : ""}${replaced.slice(0, 3).join(tx("、", ", "))}` });
  }
  const conflicts = ids(meta.ep_conflict_with);
  if (conflicts.length) {
    const reason = String(meta.ep_conflict_reason ?? "").trim();
    badges.push({ key: "conflict", label: tx("冲突（两条都保留）", "Conflict (both kept)"), tone: "warn", hint: `${reason ? `${reason}${tx("；", "; ")}` : ""}${tx("与：", "with: ")}${conflicts.slice(0, 3).join(tx("、", ", "))}` });
  }
  if (String(meta.ep_needs_review ?? "").trim().toLowerCase() === "true") {
    badges.push({ key: "needs-review", label: tx("待复核", "Needs review"), tone: "warn", hint: tx("它所依据的原始记录已被取代，这条归纳待复核。", "A source record it relies on was superseded; this summary needs review.") });
  }
  return badges;
}
