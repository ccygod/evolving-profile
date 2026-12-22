// EP 7.0 只读投影的前端侧：资源白名单、类型、取数 hook 和几个纯函数（便于单测）。
export const EP7_RESOURCES = [
  "overview", "eval", "turn-traces", "outcome-signals", "supersession", "preference-governance",
  "kb-governance", "evolution", "episodes", "budget", "utility", "switches", "tool-usage", "gates", "checkup",
] as const;
export type Ep7Resource = (typeof EP7_RESOURCES)[number];

// eslint-disable-next-line @typescript-eslint/no-explicit-any
export type Json = any;

export type EvalGroup = { cases: number | null; pass: number | null; rate: number | null; ci95: [number, number] | null };
export type EvalRun = {
  file: string; at: string; label: string; commit: string | null; questions: number; conclusion: string | null; comparable: boolean;
  overall: EvalGroup | null; groups: Record<string, EvalGroup>;
  baseline: { system_rate: number | null; baseline_rate: number | null; net: number | null; paired?: number; verdict: string | null } | null;
  payload_chars: { p50: number | null; p95: number | null }; latency_ms: { p50: number | null; p95: number | null };
  payload_tokens_est: { p50: number | null; p95: number | null };
  anchors_failed: string[]; trap_alarms: number;
};

export const GROUP_LABELS: Record<string, string> = { dev: "开发集", holdout: "留出集", anchor: "历史锚点", out_of_bank: "库外题", trap: "陷阱题" };
export const GROUP_LABELS_EN: Record<string, string> = { dev: "Dev", holdout: "Holdout", anchor: "Anchors", out_of_bank: "Out of bank", trap: "Traps" };
export const GROUP_COLORS: Record<string, string> = { dev: "#2563eb", holdout: "#10b981", anchor: "#f59e0b", out_of_bank: "#8b5cf6", trap: "#ef4444" };

/** 趋势图数据：每次运行一行，每个分组一列命中率；默认只画全量（comparable）运行。 */
export function trendRows(runs: EvalRun[], includeSmall = false) {
  return runs.filter((run) => includeSmall || run.comparable).map((run, index) => ({
    index: index + 1, at: run.at, label: run.label, file: run.file, overall: run.overall?.rate ?? null,
    baseline: run.baseline?.baseline_rate ?? null,
    ...Object.fromEntries(Object.entries(run.groups).map(([group, row]) => [group, row.rate])),
  }));
}

/** 当前（最新全量）与上一次的分组对比：delta 为百分点差。 */
export function groupDeltas(latest: EvalRun | undefined, previous: EvalRun | undefined) {
  if (!latest) return [];
  return Object.entries(latest.groups).map(([group, row]) => {
    const before = previous?.groups[group]?.rate;
    return { group, rate: row.rate, cases: row.cases, pass: row.pass, ci95: row.ci95, previous: before ?? null,
      delta: row.rate != null && before != null ? Math.round((row.rate - before) * 1000) / 10 : null };
  });
}

export type Mechanism = {
  id: string; name: string; category: string; kind: string; class: "补偿类" | "不变类"; judgement: string | null; compensates: string | null;
  does: string | null; verified_basis: string | null; switch: { type: string | null; key: string | null; off: string | null }; default_on_tiers: string[];
  last_verified: string | null; expires: string | null; expired: boolean; dormant: boolean; sunset_advice: { action: string; reason: string } | null;
};

export type MechanismFilter = "all" | "补偿类" | "不变类" | "expiring" | "advice";

export function filterMechanisms(rows: Mechanism[], filter: MechanismFilter, today = new Date(), soonDays = 30): Mechanism[] {
  const horizon = today.getTime() + soonDays * 86_400_000;
  switch (filter) {
    case "补偿类": case "不变类": return rows.filter((row) => row.class === filter);
    case "expiring": return rows.filter((row) => row.expires && (row.expired || Date.parse(row.expires) <= horizon));
    case "advice": return rows.filter((row) => row.sunset_advice || row.dormant);
    default: return rows;
  }
}

export function daysUntil(date: string | null, today = new Date()): number | null {
  if (!date) return null;
  const target = Date.parse(date);
  return Number.isNaN(target) ? null : Math.round((target - today.getTime()) / 86_400_000);
}

export const pct = (value: number | null | undefined, digits = 1) => (value == null ? "—" : `${(value * 100).toFixed(digits)}%`);


// ---------------------------------------------------------------- 样本量标注（K9、I11 面板共用）

/** 样本太小就不下结论：n 缺失或小于门槛都算样本不足，页面写“样本不足（n=…）”，不画占比条。 */
export const SAMPLE_MIN_DEFAULT = 10;
export function sampleState(n: number | null | undefined, min = SAMPLE_MIN_DEFAULT, tx: (zh: string, en: string) => string = (zh) => zh): { insufficient: boolean; label: string } {
  if (n == null || Number.isNaN(n)) return { insufficient: true, label: tx("样本不足（n 未知）", "Too few samples (n unknown)") };
  if (n < min) return { insufficient: true, label: tx(`样本不足（n=${n}）`, `Too few samples (n=${n})`) };
  return { insufficient: false, label: `n=${n}` };
}

// ---------------------------------------------------------------- 7.0 开关与机制（U4，只读 + 复制命令）

export type SwitchRow = {
  mechanism: string; mechanism_name: string | null; category: string | null; class: "补偿类" | "不变类"; type: "env" | "config" | "code" | "none";
  name: string | null; file: string | null; current: string | null; default: string | null; is_set: boolean; source: string | null;
  /** 旧形状：同义名与相关参数混在一起；新形状拆成 synonyms / related_params（也接受对象形状 {synonyms, related}）。 */
  aliases?: string[] | { synonyms?: string[] | null; related?: string[] | null; related_params?: string[] | null } | null;
  synonyms?: string[] | null; related_params?: string[] | null; related?: string[] | null;
  how_off: string | null; note: string | null; does: string | null; compensates: string | null; restart: string | null;
  enable_value: string | null; name_in_use?: string; env_override?: string[] | null;
  /** 登记表里的接线状态：wired 翻了生效；partial 只有一部分生效；unwired 没有任何读取方，翻了无效。缺省表示登记表没写。 */
  wiring?: SwitchWiring | null;
};

const nameList = (value: unknown): string[] =>
  Array.isArray(value) ? value.filter((item): item is string => typeof item === "string" && item.length > 0) : [];

/** 开关的其他名字：兼容旧的 aliases 数组和拆分后的"同义名 / 相关参数"两种形状。 */
export function switchNameGroups(row: Partial<SwitchRow>): { synonyms: string[]; related: string[] } {
  const legacy = row.aliases;
  const nested = legacy && !Array.isArray(legacy) && typeof legacy === "object" ? legacy : null;
  const synonyms = nameList(row.synonyms).length ? nameList(row.synonyms) : nested ? nameList(nested.synonyms) : nameList(legacy);
  const related = [...nameList(row.related_params), ...nameList(row.related), ...(nested ? [...nameList(nested.related_params), ...nameList(nested.related)] : [])];
  return { synonyms: [...new Set(synonyms)], related: [...new Set(related)].filter((name) => !synonyms.includes(name)) };
}

export type SwitchWiring = { status: "wired" | "partial" | "unwired"; effect_of_flipping?: string | null; note?: string | null };

export type SwitchFilter = "all" | "set" | "补偿类" | "不变类" | "env" | "config" | "code" | "none" | "ineffective";

/** 翻了没有任何效果的开关：登记表明确标 unwired。 */
export const isIneffectiveSwitch = (row: Pick<SwitchRow, "wiring">) => row.wiring?.status === "unwired";

export const WIRING_LABELS: Record<string, string> = { wired: "已接线", partial: "部分接线", unwired: "翻了无效" };
export const WIRING_LABELS_EN: Record<string, string> = { wired: "Wired", partial: "Partly wired", unwired: "No effect if flipped" };

/** 把登记表的 wiring 按机制 id 并进开关行；状态服务已经给了的不覆盖。 */
export function mergeWiring<T extends { mechanism: string; wiring?: SwitchWiring | null }>(rows: T[], registry: { mechanisms?: Array<{ id?: string; wiring?: SwitchWiring | null }> } | null | undefined): T[] {
  const byId = new Map<string, SwitchWiring>();
  for (const mechanism of registry?.mechanisms ?? []) {
    const status = mechanism.wiring?.status;
    if (mechanism.id && (status === "wired" || status === "partial" || status === "unwired")) byId.set(mechanism.id, mechanism.wiring as SwitchWiring);
  }
  return rows.map((row) => (row.wiring || !byId.has(row.mechanism) ? row : { ...row, wiring: byId.get(row.mechanism) }));
}

export function filterSwitches(rows: SwitchRow[], filter: SwitchFilter, query = ""): SwitchRow[] {
  const q = query.trim().toLowerCase();
  const byFilter = rows.filter((row) => {
    switch (filter) {
      case "set": return row.is_set;
      case "补偿类": case "不变类": return row.class === filter;
      case "env": case "config": case "code": case "none": return row.type === filter;
      case "ineffective": return isIneffectiveSwitch(row);
      default: return true;
    }
  });
  if (!q) return byFilter;
  return byFilter.filter((row) => [row.mechanism, row.mechanism_name, row.name, row.category, row.compensates].some((text) => String(text ?? "").toLowerCase().includes(q)));
}

const SAFE_VALUE = /^[A-Za-z0-9_.,:-]+$/;
const PLACEHOLDER = "<值>";

function pickValue(value: string | null | undefined): string {
  return value && SAFE_VALUE.test(value) ? value : PLACEHOLDER;
}

/** 配置类开关当前是布尔就给相反的字面量，其余留占位让人自己填。 */
function configEnableLiteral(row: SwitchRow): string {
  const seen = (row.current ?? row.default ?? "").toLowerCase();
  if (seen === "false") return "true";
  if (seen === "true") return "false";
  return "<JSON 值>";
}

const API_ENV = "$HOME/.evolving-profile/profiles/evolving-profile-api.env";

/** 启用命令（只生成文本，控制台自己不执行任何东西）。code / none 类没有命令，返回 null。 */
export function enableCommand(row: SwitchRow, value?: string): string | null {
  if (isIneffectiveSwitch(row)) return null; // 翻了无效的开关不生成启用命令，免得误导
  if (row.type === "env" && row.name) {
    const val = pickValue(value ?? row.enable_value);
    if (row.name.startsWith("EVOLVING_PROFILE_API_")) {
      return [
        `# 启用「${row.mechanism_name ?? row.mechanism}」：写入 API 环境文件并重启 API；${val === PLACEHOLDER ? "先把 <值> 换成实际取值" : "值可按需调整"}`,
        `F="${API_ENV}"; cp "$F" "$F.bak-$(date +%Y%m%d%H%M%S)" && { grep -q '^${row.name}=' "$F" && sed -i '' 's|^${row.name}=.*|${row.name}=${val}|' "$F" || echo '${row.name}=${val}' >> "$F"; } && launchctl kickstart -k gui/$(id -u)/com.evolving-profile.api-shadow`,
      ].join("\n");
    }
    return [
      `# 启用「${row.mechanism_name ?? row.mechanism}」：这是宿主侧环境变量，放进宿主的启动环境（shell 配置或宿主 settings 的 env 段），新会话生效`,
      `export ${row.name}=${val}`,
    ].join("\n");
  }
  if (row.type === "config" && row.name && row.file?.endsWith(".json")) {
    const literal = configEnableLiteral(row);
    return [
      `# 启用「${row.mechanism_name ?? row.mechanism}」：改运行副本里的配置文件（先备份；仓库里的同名文件也要同步改，否则下次安装会被覆盖）${literal.startsWith("<") ? "；先把占位换成实际 JSON 值" : ""}`,
      `F="$HOME/.evolving-profile/runtime/${row.file}"; cp "$F" "$F.bak-$(date +%Y%m%d%H%M%S)" && python3 -c 'import json,sys; p,k,v=sys.argv[1:4]; d=json.load(open(p)); o=d; ks=k.split("."); [o:=o.setdefault(x,{}) for x in ks[:-1]]; o[ks[-1]]=json.loads(v); json.dump(d,open(p,"w"),ensure_ascii=False,indent=2)' "$F" '${row.name}' '${literal}'`,
    ].join("\n");
  }
  return null;
}

/** 回退命令：env 类删掉那一行（或恢复默认）后重启；config 类恢复备份。 */
export function rollbackCommand(row: SwitchRow): string | null {
  if (row.type === "env" && row.name) {
    if (row.name.startsWith("EVOLVING_PROFILE_API_")) {
      return `F="${API_ENV}"; sed -i '' '/^${row.name}=/d' "$F" && launchctl kickstart -k gui/$(id -u)/com.evolving-profile.api-shadow   # 或用启用时留下的 .bak-* 备份整体恢复`;
    }
    return `unset ${row.name}   # 并从宿主启动环境里删掉这一行，新会话生效`;
  }
  if (row.type === "config" && row.file?.endsWith(".json")) {
    return `F="$HOME/.evolving-profile/runtime/${row.file}"; cp "$(ls -t "$F".bak-* | head -1)" "$F"   # 恢复最近一次备份`;
  }
  return null;
}

export type DataGate = { id: string; name: string; current: number | null; threshold: number; unit: string; enables: string; progress: number | null; reached: boolean };

export function gateLabel(gate: DataGate, tx: (zh: string, en: string) => string = (zh) => zh): string {
  if (gate.current == null) return tx("无数据文件", "No data file");
  if (gate.id === "thompson_gate") return gate.reached ? tx("已打开", "Open") : tx("未打开", "Closed");
  return `${gate.current} / ${gate.threshold} ${gate.unit}`;
}

// ---------------------------------------------------------------- 宿主归因（API：llm-requests/by-host）

export type HostGroup = { host_id?: string | null; host_model_id?: string | null; count: number; errors: number; input_tokens: number; output_tokens: number; total_tokens: number };

/** 宿主标识的人话：null 是归因功能上线前的旧记录，background:<类型> 是后台任务。 */
export function describeHost(hostId: string | null | undefined): { label: string; kind: "host" | "background" | "legacy" } {
  if (hostId == null || hostId === "") return { label: "（归因上线前的记录）", kind: "legacy" };
  if (hostId.startsWith("background:")) return { label: `后台任务 · ${hostId.slice("background:".length) || "未分类"}`, kind: "background" };
  return { label: hostId, kind: "host" };
}

export function summarizeHostGroups(groups: HostGroup[]) {
  const total = groups.reduce((sum, row) => sum + row.total_tokens, 0);
  const calls = groups.reduce((sum, row) => sum + row.count, 0);
  const errors = groups.reduce((sum, row) => sum + row.errors, 0);
  const attributed = groups.filter((row) => row.host_id != null).reduce((sum, row) => sum + row.count, 0);
  return { totalTokens: total, calls, errors, attributedCalls: attributed, attributedShare: calls ? attributed / calls : null,
    rows: groups.map((row) => ({ ...row, ...describeHost(row.host_id), share: total ? row.total_tokens / total : 0 })) };
}

// ---------------------------------------------------------------- 工具用量（状态服务 /api/ep7/tool-usage）

export type ToolUsageTool = { calls: number; failed: number; empty: number; returned: number; entry: string | null; legacy_name: boolean; last_at: string | null };
export type ToolUsageMerged = { calls: number; via_new_name: number; via_legacy_name: number; failed: number; empty: number; legacy_tools: Record<string, number> };
export type ToolUsageChannel = {
  calls: number; timed_out: number; failed: number; empty: number; returned: number; kind: string | null; parents: Record<string, number>;
  latency_ms_p50: number | null; latency_ms_p90: number | null; empty_while_other_hit?: number;
};

/** 分子/分母的百分比文案；分母为 0 时写“—”而不是 0%。 */
export function ratioText(part: number, whole: number): string {
  return whole > 0 ? `${((part / whole) * 100).toFixed(part / whole < 0.1 ? 1 : 0)}%` : "—";
}

/** 选错分析（先空后换）排序成表：[路径, 次数]，次数大的在前。 */
export function switchRows(counts: Record<string, number> | null | undefined): Array<[string, number]> {
  return Object.entries(counts ?? {}).sort((a, b) => b[1] - a[1]);
}

// ---------------------------------------------------------------- 样本门槛进度（状态服务 /api/ep7/gates）

export type SampleGateState = "collecting" | "reached" | "blocked" | "unknown";
export type SampleGate = {
  id: string; prd: string; title: string; what_it_unlocks: string; current: number | null; threshold: number | null; unit: string;
  state: SampleGateState; blocked_reason: string | null; rate_per_day: number | null; eta_date: string | null; eta_note: string | null;
  next_step: string; auto_action: string; detail?: string | null; progress?: number | null; depends_on?: string[];
};

const GATE_ORDER: Record<SampleGateState, number> = { reached: 0, collecting: 1, blocked: 2, unknown: 3 };

/** 排序：已到线在前，其次在攒的（按预计日期），再是卡住的，最后是没有门槛或读不到的。 */
export function sortSampleGates(gates: SampleGate[]): SampleGate[] {
  return gates.slice().sort((a, b) => GATE_ORDER[a.state] - GATE_ORDER[b.state] || String(a.eta_date ?? "9999").localeCompare(String(b.eta_date ?? "9999")));
}

/** 进度条宽度（0–100）：没有门槛或读不到时为 null，不画条。 */
export function sampleGateWidth(gate: SampleGate): number | null {
  if (gate.current == null || !gate.threshold) return null;
  return Math.max(gate.current > 0 ? 2 : 0, Math.min(100, Math.round((gate.current / gate.threshold) * 100)));
}

/** 当前 / 门槛 的文字。读不到写“读不到数据”，没有门槛只写当前数。 */
export function sampleGateCount(gate: SampleGate, tx: (zh: string, en: string) => string = (zh) => zh): string {
  if (gate.current == null) return tx("读不到数据", "No data");
  if (gate.threshold == null) return tx(`${gate.current} ${gate.unit}（没有门槛）`, `${gate.current} ${gate.unit} (no threshold)`);
  return `${gate.current} / ${gate.threshold} ${gate.unit}`;
}

/** 什么时候到：到线 / 预计日期 / 卡住原因 / 说明。 */
export function sampleGateWhen(gate: SampleGate, tx: (zh: string, en: string) => string = (zh) => zh): string {
  if (gate.state === "reached") return tx("已到线", "Reached");
  if (gate.eta_date) return tx(`预计 ${gate.eta_date} 到线`, `Expected by ${gate.eta_date}`);
  if (gate.state === "blocked") return tx(`卡住了：${gate.blocked_reason ?? "原因未知"}`, `Stuck: ${gate.blocked_reason ?? "unknown reason"}`);
  if (gate.state === "unknown") return gate.blocked_reason ?? tx("读不到数据", "No data");
  return gate.eta_note ?? tx("还在攒，暂时算不出日期", "Collecting; no date yet");
}
