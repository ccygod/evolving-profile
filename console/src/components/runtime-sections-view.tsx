"use client";

import { createContext, useContext, useCallback, useEffect, useState, type ReactNode } from "react";
import { useLocale, useTranslations } from "next-intl";
import {
  Activity,
  ArrowDown,
  ArrowUp,
  Bot,
  CheckCircle2,
  Cloud,
  Database,
  FolderOpen,
  GripVertical,
  HardDrive,
  Route,
  Save,
  ShieldCheck,
  Star,
} from "lucide-react";

import { inlineUiText, enumUiText } from "@/lib/inline-i18n";
import { configurationSaveFeedback } from "@/lib/configuration-save-feedback";
import { ActionButton, FeedbackButton } from "@/components/ui/action-button";
import { useActionFeedback } from "@/lib/action-feedback";
import { JEV_BASE_URL, JEV_MODEL, JEV_SCOPE_DEFAULTS } from "@/lib/jev-provider";
import { RecallPolicySettings, updateRecallPolicy, RagMinimumRelevanceField, updateRagMinimumRelevance } from "./recall-policy-settings";
import { normalizeRecallPolicy } from "@/lib/recall-policy";
import { modelIdentityMatches } from "@/lib/retrieval-model-identity";
import {ScenarioCoverageSettings} from "./scenario-coverage-settings";
import { LocalModelsCard } from "./local-models-card";
import {RuntimeLoadStatus} from "./runtime-load-status";
import { epDateKey, epLocaleTimeString } from "@/lib/time-zone";
import { fetchRuntimeState } from "@/lib/runtime-state";
import { useEp7, type Ep7State } from "@/lib/use-ep7";
import { BudgetMemberSplit, ProviderUsage } from "./member-token-usage";
type Section = "runtime" | "memory" | "models" | "rag" | "providers" | "scenario" | "backup";

type RuntimeState = any;
const STATUS_STYLE: Record<string, string> = {
  healthy: "bg-emerald-500",
  attention: "bg-amber-500",
  unavailable: "bg-rose-500",
};

const moduleLabels: Record<string, string> = {
  facts: inlineUiText("事实"),
  experiences: inlineUiText("经历"),
  entities: inlineUiText("实体与关系"),
  preferences: inlineUiText("多维度偏好"),
  scenario_summary: inlineUiText("情景摘要"),
  mental_models: inlineUiText("融合心智模型"),
  source_readback: inlineUiText("原文回读"),
  background_reflection: inlineUiText("后台记录与反思"),
  agent_process_memory: inlineUiText("Agent 过程记忆"),
  agent_process_trajectory: inlineUiText("原始轨迹"),
  agent_process_observation: inlineUiText("过程观察"),
  agent_process_failure_episode: inlineUiText("失败事件"),
  agent_process_repair_pattern: inlineUiText("修复模式"),
  agent_process_capability: inlineUiText("能力观测"),
  agent_process_strategy: inlineUiText("可复用过程策略"),
  agent_process_revalidation: inlineUiText("迁移与再验证"),
};

export function RuntimeSectionsView({ section }: { section: Section }) {
  const english = !useLocale().startsWith("zh");
  const [state, setState] = useState<RuntimeState | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [directoryMessage, setDirectoryMessage] = useState<string | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const load = useCallback(async () => {
    setLoadError(null);
    const result = await fetchRuntimeState();
    if (result.ok) setState(result.state);
    else setLoadError(result.reason);
  }, []);
  useEffect(() => {
    void load();
  }, [load]);
  if (!state && loadError)
    return (
      <div role="alert" className="space-y-3 rounded-lg border border-rose-300 bg-rose-50 p-6 text-sm text-rose-900 dark:border-rose-900 dark:bg-rose-950/40 dark:text-rose-200">
        <p>{english ? "Could not read the runtime configuration, so nothing is shown rather than guessing." : "读取运行配置失败，为避免显示不准的值，这里什么都不显示。"}</p>
        <p className="font-mono text-xs">{loadError}</p>
        <button type="button" className="rounded border border-current px-3 py-1.5 text-xs" onClick={() => void load()}>{english ? "Retry" : "重试"}</button>
      </div>
    );
  if (!state)
    return (
      <div role="status" className="rounded-lg border p-6 text-sm text-muted-foreground">
        {english ? "Loading configuration… (this can take several seconds)" : `${inlineUiText("正在读取配置…")}（可能需要几秒）`}
      </div>
    );

  const save = async () => {
    setMessage(null);
    const response = await fetch("/api/evolving-profile/runtime-settings", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(state.runtimeSettings),
    });
    const body = await response.json();
    if (!response.ok || body.saved === false)
      throw new Error(body.error || inlineUiText("保存失败"));
    setMessage(inlineUiText("配置已保存，新一轮入口生效"));
  };

  const saveRecallPolicy = async () => {
    const submitted = normalizeRecallPolicy(state.runtimeSettings.recall_policy);
    setMessage(null);
    const response = await fetch("/api/evolving-profile/runtime-settings", {
      method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ recall_policy: submitted }),
    });
    const body = await response.json();
    if (!response.ok || body.saved === false) throw new Error(body.error || inlineUiText("保存失败"));
    const saved = normalizeRecallPolicy(body.recall_policy ?? submitted);
    setState((previous: RuntimeState) => {
      if (!previous || JSON.stringify(normalizeRecallPolicy(previous.runtimeSettings.recall_policy)) !== JSON.stringify(submitted)) return previous;
      return { ...previous, runtimeSettings: { ...previous.runtimeSettings, recall_policy: saved } };
    });
    setMessage(inlineUiText("配置已保存，新一轮入口生效"));
  };

  const updateModule = (name: string, action: string, checked: boolean) =>
    setState({
      ...state,
      runtimeSettings: {
        ...state.runtimeSettings,
        modules: {
          ...state.runtimeSettings.modules,
          [name]: {
            ...state.runtimeSettings.modules[name],
            [action]: checked,
            ...(action === "retrieve" && !checked ? { inject: false } : {}),
          },
        },
      },
    });
  const chooseDirectory = async () => {
    setDirectoryMessage(inlineUiText("正在打开系统目录选择器…"));
    const response = await fetch("/api/evolving-profile/select-directory", { method: "POST" });
    const body = await response.json();
    if (body.canceled) {
      setDirectoryMessage(inlineUiText("已取消选择"));
      return false;
    }
    if (!response.ok || !body.path) throw new Error(body.error || inlineUiText("目录选择失败"));
    setState({
      ...state,
      runtimeSettings: {
        ...state.runtimeSettings,
        routing: { ...state.runtimeSettings.routing, external_rag_enabled: true },
        rag: { ...state.runtimeSettings.rag, enabled: true, root_path: body.path },
      },
    });
    setDirectoryMessage(inlineUiText("目录已选择，请保存配置"));
  };

  if (section === "runtime") return <div className="space-y-6"><RuntimeOverview state={state} /><RecallPolicySettings value={state.runtimeSettings.recall_policy} onChange={(patch) => setState((previous: RuntimeState) => ({ ...previous, runtimeSettings: updateRecallPolicy(previous.runtimeSettings, patch) }))} onSave={saveRecallPolicy} /></div>;
  if (section === "memory") {
    const userModules = Object.entries(state.runtimeSettings.modules).filter(
      ([name]) => !name.startsWith("agent_process_")
    );
    const agentSettings = state.runtimeSettings.modules.agent_process_memory ?? {
      record: true,
      retrieve: true,
      inject: true,
    };
    const agentDimensions = Object.entries(state.runtimeSettings.modules).filter(
      ([name]) => name.startsWith("agent_process_") && name !== "agent_process_memory"
    );
    const moduleCard = ([name, settings]: [string, any]) => (
      <div className="rounded-lg border p-4" key={name}>
        <div className="font-medium">{moduleLabels[name] ?? name}</div>
        <div className="mt-3 flex flex-wrap gap-3 text-xs">
          {(["record", "retrieve", "inject"] as const).map((action) => (
            <label
              key={action}
              className={
                action === "inject" && !settings.retrieve ? "text-muted-foreground" : undefined
              }
            >
              <input
                type="checkbox"
                checked={Boolean(settings[action])}
                disabled={action === "inject" && !settings.retrieve}
                onChange={(e) => updateModule(name, action, e.target.checked)}
              />{" "}
              {action === "record"
                ? inlineUiText("记录")
                : action === "retrieve"
                  ? inlineUiText("检索")
                  : inlineUiText("注入")}
            </label>
          ))}
        </div>
        {name.startsWith("agent_process_") &&
          name !== "agent_process_memory" &&
          !settings.record && (
            <p className="mt-2 text-[11px] text-amber-700">
              {inlineUiText("已关闭记录：不会产生新的该类过程记忆，已有数据不会删除。")}
            </p>
          )}
      </div>
    );
    return (
      <section className="space-y-5">
        <ConfigSaveForm onSave={save} className="space-y-5">
          <SectionHeading
            icon={<Database className="h-4 w-4" />}
            title={english ? "User memory" : inlineUiText("用户记忆")}
            description={
              english
                ? "Runtime switches for facts, experiences, entities, preferences, scenario summaries, and source readback."
                : inlineUiText("事实、经历、实体、偏好、情景摘要和原文回读的运行开关。")
            }
            message={message}
          />
          <div className="grid gap-3 md:grid-cols-2">
            {userModules.map((entry) => moduleCard(entry as [string, any]))}
          </div>
          <BudgetFields state={state} setState={setState} />
          <SaveButton />
        </ConfigSaveForm>
        <ConfigSaveForm onSave={save} className="rounded-lg border p-5">
          <SectionHeading
            icon={<Bot className="h-4 w-4" />}
            title={inlineUiText("智能体记忆")}
            description={inlineUiText(
              "总控下按原始轨迹、失败事件、修复模式、能力观测、过程策略和再验证分别控制记录、检索与注入；关闭不会删除已有数据。"
            )}
            message={message}
          />
          <div className="rounded-lg border p-4">
            {moduleCard(["agent_process_memory", agentSettings])}
          </div>
          <div className="mt-3 grid gap-3 md:grid-cols-2">
            {agentDimensions.map((entry) => (
              <div key={entry[0]}>{moduleCard(entry as [string, any])}</div>
            ))}
          </div>
          <div className="mt-3 rounded border bg-muted/30 p-3 text-xs text-muted-foreground">
            {inlineUiText(
              "依赖提示：原始轨迹和过程观察是失败事件的来源；失败事件支撑修复模式；修复模式与验证结果支撑可复用过程策略。关闭上游记录不会删除下游历史，但会停止新增派生记录。"
            )}
          </div>
          <div className="mt-4 grid grid-cols-2 gap-2 text-sm">
            <div className="rounded border p-3">
              <div className="text-xs text-muted-foreground">{inlineUiText("过程记录")}</div>
              <div className="mt-1 text-lg font-semibold">
                {state.processMemory?.record_count ?? 0}
              </div>
            </div>
            <div className="rounded border p-3">
              <div className="text-xs text-muted-foreground">{inlineUiText("失败事件")}</div>
              <div className="mt-1 text-lg font-semibold">
                {state.processMemory?.by_kind?.episode ?? 0}
              </div>
            </div>
            <div className="rounded border p-3">
              <div className="text-xs text-muted-foreground">{inlineUiText("修复模式")}</div>
              <div className="mt-1 text-lg font-semibold">
                {state.processMemory?.by_kind?.pattern ?? 0}
              </div>
            </div>
            <div className="rounded border p-3">
              <div className="text-xs text-muted-foreground">{inlineUiText("可复用过程策略")}</div>
              <div className="mt-1 text-lg font-semibold">
                {state.processMemory?.by_kind?.skill ?? 0}
              </div>
            </div>
          </div>
          <div className="mt-4">
            <SaveButton />
          </div>
        </ConfigSaveForm>
      </section>
    );
  }
  if (section === "models") return <RetrievalModelsPanel state={state} setState={setState} />;
  if (section === "rag")
    return (
      <RagPanel
        state={state}
        setState={setState}
        chooseDirectory={chooseDirectory}
        directoryMessage={directoryMessage}
        onSave={save}
        message={message}
      />
    );
  if (section === "providers") return <ProviderPanel state={state} />;
  if (section === "scenario") return <><ScenarioPanel state={state} /><ScenarioCoverageSettings value={state.runtimeSettings.scenario_coverage} onChange={value=>setState({...state,runtimeSettings:{...state.runtimeSettings,scenario_coverage:value}})} onSave={async()=>{const response=await fetch("/api/evolving-profile/runtime-settings",{method:"POST",headers:{"content-type":"application/json"},body:JSON.stringify({scenario_coverage:state.runtimeSettings.scenario_coverage})});if(!response.ok)throw new Error(inlineUiText("保存失败"));return response.json();}}/></>;
  return (
    <BackupPanel
      state={state}
      setState={setState}
      onSave={async () => {
        const response = await fetch("/api/evolving-profile/backup-settings", {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify(state.backup.settings),
        });
        const body = await response.json().catch(() => ({}));
        setMessage(configurationSaveFeedback(response.ok, body, english ? "en" : "zh-CN"));
      }}
      message={message}
    />
  );
}

function RagPanel({ state, setState, chooseDirectory, directoryMessage, onSave, message }: any) {
  const rag = state.runtimeSettings.rag;
  const models = state.runtimeSettings.retrieval_models;
  const update = (field: string, value: any) =>
    setState({
      ...state,
      runtimeSettings: { ...state.runtimeSettings, rag: { ...rag, [field]: value } },
    });
  const rerankReady = Boolean(models?.reranker?.enabled && models?.reranker?.model);
  return (
    <ConfigSaveForm onSave={onSave} className="space-y-4">
      <SectionHeading
        icon={<FolderOpen className="h-4 w-4" />}
        title={inlineUiText("旧版外部 RAG（兼容入口）")}
        description={inlineUiText("只读取外部资料目录，不进入 EP Bank。")}
        message={message}
      />
      <div className="rounded-md border border-dashed bg-muted/40 px-3 py-2 text-xs leading-relaxed text-muted-foreground">
        {inlineUiText(
          "这里是旧版 rag_search 的开关，和 EP 知识库无关。EP 知识库（知识平面：kb_search / kb_read，三个挂载库）独立运行，这里关着不影响它；它的启用状态、挂载库和索引时间在侧栏「知识平面 → 知识库」查看。",
        )}
      </div>
      <div className="grid gap-4 md:grid-cols-2">
        <label className="flex items-center gap-2 text-sm">
          <input
            type="checkbox"
            checked={Boolean(rag.enabled)}
            onChange={(e) =>
              setState({
                ...state,
                runtimeSettings: {
                  ...state.runtimeSettings,
                  rag: { ...rag, enabled: e.target.checked },
                  routing: {
                    ...state.runtimeSettings.routing,
                    external_rag_enabled: e.target.checked,
                  },
                },
              })
            }
          />
          {inlineUiText("启用外部 RAG")}
        </label>
        <label className="space-y-1">
          <span className="text-xs text-muted-foreground">{inlineUiText("资料目录")}</span>
          <div className="flex gap-2">
            <input
              readOnly
              className="h-9 min-w-0 flex-1 rounded border bg-background px-2 font-mono text-xs"
              value={rag.root_path}
              placeholder={inlineUiText("点击按钮选择目录")}
            />
            <ActionButton
              type="button"
              onAction={chooseDirectory}
              variant="outline"
              className="inline-flex items-center gap-1 rounded border px-3 text-xs"
            >
              <FolderOpen className="h-3.5 w-3.5" />
              {inlineUiText("选择目录")}
            </ActionButton>
          </div>
          {directoryMessage && (
            <span className="text-xs text-muted-foreground">{directoryMessage}</span>
          )}
        </label>
        <label className="flex items-center gap-2 text-sm">
          <input
            type="checkbox"
            checked={rag.lexical_enabled ?? true}
            onChange={(e) => update("lexical_enabled", e.target.checked)}
          />
          {inlineUiText("词法检索")}
        </label>
        <label className="flex items-center gap-2 text-sm">
          <input
            type="checkbox"
            checked={rag.vector_enabled ?? true}
            onChange={(e) => update("vector_enabled", e.target.checked)}
          />
          {inlineUiText("向量检索")}
        </label>
        <label className="flex items-center gap-2 text-sm">
          <input
            type="checkbox"
            checked={rag.rerank_enabled ?? true}
            onChange={(e) => update("rerank_enabled", e.target.checked)}
          />
          Re-rank
        </label>
        <label className="space-y-1">
          <span className="text-xs text-muted-foreground">Top-K</span>
          <input
            type="number"
            min="1"
            max="100"
            className="h-9 w-24 rounded border bg-background px-2"
            value={rag.top_k ?? 20}
            onChange={(e) => update("top_k", Number(e.target.value))}
          />
        </label>
      </div>
      <div className="grid gap-3 rounded-lg border p-4 md:grid-cols-2">
        <RagMinimumRelevanceField value={rag.minimum_relevance} onChange={(level) => setState((previous: RuntimeState) => ({ ...previous, runtimeSettings: updateRagMinimumRelevance(previous.runtimeSettings, level) }))} />
        <label className="space-y-1 text-xs">
          <span>{inlineUiText("绑定 Embedding 配置")}</span>
          <select
            className="h-9 w-full rounded border bg-background px-2 font-mono text-xs"
            value={rag.embedding_profile_id ?? models?.embedding?.profile_id}
            onChange={(e) => update("embedding_profile_id", e.target.value)}
          >
            {(models?.embedding_profiles?.length ? models.embedding_profiles : [models?.embedding])
              .filter(Boolean)
              .map((profile: any) => (
                <option key={profile.profile_id} value={profile.profile_id}>
                  {profile.profile_id} · {profile.model}
                </option>
              ))}
          </select>
        </label>
        <label className="space-y-1 text-xs">
          <span>{inlineUiText("绑定 Rerank 配置")}</span>
          <select
            className="h-9 w-full rounded border bg-background px-2 font-mono text-xs"
            value={rag.reranker_profile_id ?? models?.reranker?.profile_id}
            onChange={(e) => update("reranker_profile_id", e.target.value)}
          >
            {(models?.reranker_profiles?.length ? models.reranker_profiles : [models?.reranker])
              .filter(Boolean)
              .map((profile: any) => (
                <option key={profile.profile_id} value={profile.profile_id}>
                  {profile.profile_id} · {profile.model}
                </option>
              ))}
          </select>
        </label>
      </div>
      <div
        className={`rounded-lg border p-4 text-xs ${rag.rerank_enabled && !rerankReady ? "border-amber-300 bg-amber-50 text-amber-900" : "border-dashed text-muted-foreground"}`}
      >
        {rag.rerank_enabled && !rerankReady
          ? inlineUiText(
              "当前 Re-rank 开关已打开，但未启用可加载的 Rerank 模型；实际检索会回退为候选顺序，建议先到“检索与判断模型”启用并验证模型。"
            )
          : inlineUiText(
              "RAG 会按上面的绑定读取检索与判断模型；更换 Embedding 后需重建外部索引，避免旧向量与新维度混用。"
            )}
      </div>
      <BudgetFields state={state} setState={setState} />
      <SaveButton />
    </ConfigSaveForm>
  );
}
function SectionHeading({ icon, title, description, message }: any) {
  return (
    <div className="flex items-start justify-between gap-4 border-b pb-4">
      <div>
        <div className="flex items-center gap-2 text-sm font-semibold">
          {icon}
          {title}
        </div>
        <p className="mt-1 text-xs text-muted-foreground">{description}</p>
      </div>
      {message && <span className="text-xs text-muted-foreground">{message}</span>}
    </div>
  );
}
const SaveFeedbackContext = createContext<ReturnType<typeof useActionFeedback> | null>(null);
function ConfigSaveForm({
  onSave,
  className,
  children,
}: {
  onSave: () => Promise<unknown>;
  className?: string;
  children: ReactNode;
}) {
  const feedback = useActionFeedback();
  return (
    <SaveFeedbackContext.Provider value={feedback}>
      <form
        className={className}
        onChange={feedback.reset}
        onSubmit={(event) => {
          event.preventDefault();
          void feedback.run(onSave);
        }}
      >
        {children}
      </form>
    </SaveFeedbackContext.Provider>
  );
}
function SaveButton() {
  const feedback = useContext(SaveFeedbackContext);
  const actionText = useTranslations("actionFeedback");
  const commonText = useTranslations("common");
  return (
    <FeedbackButton
      type="submit"
      status={feedback?.status ?? "idle"}
      error={feedback?.error}
      pendingLabel={commonText("saving")}
      successLabel={actionText("saved")}
      errorLabel={actionText("saveFailed")}
    >
      <Save className="h-4 w-4" />
      {inlineUiText("保存配置")}
    </FeedbackButton>
  );
}
function BudgetFields({ state, setState }: any) {
  return (
    <div className="grid gap-4 md:grid-cols-3">
      <NumberField
        label={inlineUiText("EP Token 预算")}
        value={state.runtimeSettings.budgets.ep_total_tokens ?? 4000}
        onChange={(value: number) =>
          setState({
            ...state,
            runtimeSettings: {
              ...state.runtimeSettings,
              budgets: { ...state.runtimeSettings.budgets, ep_total_tokens: value },
            },
          })
        }
      />
      <NumberField
        label={inlineUiText("RAG Token 预算")}
        value={state.runtimeSettings.budgets.rag_total_tokens ?? 4000}
        onChange={(value: number) =>
          setState({
            ...state,
            runtimeSettings: {
              ...state.runtimeSettings,
              budgets: { ...state.runtimeSettings.budgets, rag_total_tokens: value },
            },
          })
        }
      />
      <NumberField
        label={inlineUiText("总 Token 上限")}
        value={state.runtimeSettings.budgets.total_tokens ?? 6000}
        onChange={(value: number) =>
          setState({
            ...state,
            runtimeSettings: {
              ...state.runtimeSettings,
              budgets: { ...state.runtimeSettings.budgets, total_tokens: value },
            },
          })
        }
      />
    </div>
  );
}
function NumberField({
  label,
  value,
  onChange,
}: {
  label: string;
  value: number;
  onChange: (value: number) => void;
}) {
  return (
    <label className="space-y-1">
      <span className="text-xs text-muted-foreground">{label}</span>
      <input
        type="number"
        className="block h-9 w-32 rounded border bg-background px-2"
        value={value}
        onChange={(e) => onChange(Number(e.target.value))}
      />
    </label>
  );
}
/**
 * 档案列表里的状态要和"当前生效的那一条"对得上：文件里存的 status 是历史快照
 * （例如当前正在用的档案被标成 archived_configured），所以当前档案一律显示"当前使用"。
 */
export function profileStatusLabel(profile: any, current: any, locale: string) {
  const zh = locale.startsWith("zh");
  if (modelIdentityMatches(profile, current) && profile?.profile_id === current?.profile_id)
    return current?.enabled === false ? (zh ? "当前档案（未启用）" : "Current profile (disabled)") : (zh ? "当前使用" : "In use");
  const status = profile?.status || "configured";
  if (status === "archived_configured" || status === "configured") return zh ? "备选档案" : "Alternate profile";
  return enumUiText(status);
}
function RetrievalModelsPanel({ state, setState }: any) {
  const jevText = useTranslations("jevConnection");
  const actionText = useTranslations("actionFeedback");
  const commonText = useTranslations("common");
  const scopeText = useTranslations("jevScopes");
  const locale = useLocale();
  const [message, setMessage] = useState<string | null>(null);
  const [jevTesting, setJevTesting] = useState(false);
  const [jevResult, setJevResult] = useState<{
    ok: boolean;
    code: string;
    status?: number | string;
    latency_ms?: number;
    checked_at?: string;
    usage?: { input_tokens?: number | null };
  } | null>(null);
  const models = state.runtimeSettings.retrieval_models;
  useEffect(() => {
    let active = true;
    fetch("/api/evolving-profile/retrieval-model-settings", { cache: "no-store" })
      .then((response) => (response.ok ? response.json() : null))
      .then((payload) => {
        if (!active || !payload) return;
        setState((previous: any) => ({
          ...previous,
          runtimeSettings: {
            ...previous.runtimeSettings,
            retrieval_models: { ...previous.runtimeSettings.retrieval_models, ...payload },
          },
        }));
      })
      .catch(() => undefined);
    return () => {
      active = false;
    };
  }, [setState]);
  const update = (group: string, field: string, value: any) =>
    setState({
      ...state,
      runtimeSettings: {
        ...state.runtimeSettings,
        retrieval_models: { ...models, [group]: { ...models[group], [field]: value } },
      },
    });
  const save = async () => {
    const response = await fetch("/api/evolving-profile/retrieval-model-settings", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(models),
    });
    const body = await response.json();
    setMessage(configurationSaveFeedback(response.ok, body, locale));
  };
  const testJev = async () => {
    if (jevTesting) return;
    setJevResult(null);
    setJevTesting(true);
    const controller = new AbortController();
    const timeout = window.setTimeout(() => controller.abort(), 12000);
    try {
      const response = await fetch("/api/evolving-profile/jev-test", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ api_key: models.judge.api_key ?? "" }),
        signal: controller.signal,
      });
      const body = await response.json().catch(() => null);
      const ok = response.ok && body?.ok === true && body?.response_verified === true;
      setJevResult({
        ok,
        code: ok ? "connected" : body?.code || "invalid_response",
        status: body?.status ?? response.status,
        latency_ms: body?.latency_ms,
        checked_at: body?.checked_at || new Date().toISOString(),
        usage: body?.usage,
      });
    } catch (error) {
      setJevResult({
        ok: false,
        code: error instanceof Error && error.name === "AbortError" ? "timeout" : "network_error",
        checked_at: new Date().toISOString(),
      });
    } finally {
      window.clearTimeout(timeout);
      setJevTesting(false);
    }
  };
  useEffect(() => {
    setJevResult(null);
  }, [models.judge.api_key]);
  const cloneProfile = (kind: "embedding" | "reranker", profile: any) => {
    const key = `${kind}_profiles`;
    const profiles = Array.isArray(models[key]) ? models[key] : [models[kind]];
    const baseId = String(profile?.profile_id || kind);
    let profileId = `${baseId}-copy`;
    let index = 2;
    while (profiles.some((item: any) => item.profile_id === profileId))
      profileId = `${baseId}-copy-${index++}`;
    setState({
      ...state,
      runtimeSettings: {
        ...state.runtimeSettings,
        retrieval_models: {
          ...models,
          [key]: [...profiles, { ...profile, profile_id: profileId, status: "draft" }],
        },
      },
    });
  };
  const activateProfile = (kind: "embedding" | "reranker", profile: any) => {
    setState({
      ...state,
      runtimeSettings: {
        ...state.runtimeSettings,
        retrieval_models: { ...models, [kind]: { ...profile, status: "configured" } },
      },
    });
    setMessage(
      `${kind === "embedding" ? "Embedding" : "Rerank"} · ${inlineUiText("档案已选择，保存后应用；身份变化需要重建索引")}`
    );
  };
  return (
    <section className="space-y-4">
      <SectionHeading
        icon={<Bot className="h-4 w-4" />}
        title={inlineUiText("检索与判断模型")}
        description={inlineUiText(
          "统一管理 Embedding、Rerank、融合算法，以及可选的 JEV 判断服务。"
        )}
        message={message || (models.configuration_status === "unconfigured" ? enumUiText("unconfigured") : null)}
      />
      <LocalModelsCard />
      <div className="grid gap-4 md:grid-cols-2">
        <ModelCard
          title={inlineUiText("向量模型（Embedding）")}
          model={models.embedding}
          update={(f: string, v: any) => update("embedding", f, v)}
          fields={["model", "local_path", "dimensions", "device"]}
          kind="embedding"
          inventory={models.local_inventory}
          profiles={models.embedding_profiles}
        />
        <ModelCard
          title={inlineUiText("重排模型（Rerank）")}
          model={models.reranker}
          update={(f: string, v: any) => update("reranker", f, v)}
          fields={["model", "local_path", "device"]}
          kind="reranker"
          inventory={models.local_inventory}
        />
      </div>
      <div className="grid gap-4 md:grid-cols-2">
        {(["embedding", "reranker"] as const).map((kind) => {
          const key = `${kind}_profiles` as const;
          const profiles =
            Array.isArray(models[key]) && models[key].length ? models[key] : [models[kind]];
          return (
            <div key={kind} className="rounded-lg border p-4">
              <div className="flex items-center justify-between gap-3">
                <div className="font-medium">
                  {kind === "embedding"
                    ? inlineUiText("Embedding 配置档案")
                    : inlineUiText("Rerank 配置档案")}
                </div>
                <span className="text-xs text-muted-foreground">{profiles.length} {inlineUiText("条")}</span>
              </div>
              <div className="mt-3 space-y-2">
                {profiles.map((profile: any) => (
                  <div
                    key={profile.profile_id}
                    className="flex items-center justify-between gap-2 rounded border px-3 py-2 text-xs"
                  >
                    <div className="min-w-0">
                      <div className="truncate font-mono">{profile.profile_id}</div>
                      <div className="truncate text-muted-foreground">
                        {profile.model} · {profileStatusLabel(profile, models[kind], locale)}
                      </div>
                    </div>
                    <div className="flex shrink-0 gap-1">
                      <button
                        type="button"
                        className="rounded border px-2 py-1"
                        onClick={() => activateProfile(kind, profile)}
                        disabled={modelIdentityMatches(profile, models[kind])}
                      >
                        {inlineUiText("设为当前")}
                      </button>
                      <button
                        type="button"
                        className="rounded border px-2 py-1"
                        onClick={() => cloneProfile(kind, profile)}
                      >
                        {inlineUiText("复制")}
                      </button>
                    </div>
                  </div>
                ))}
              </div>
              <p className="mt-3 text-[11px] text-muted-foreground">
                {inlineUiText(
                  "档案保存后可在外部 RAG 页面选择；更换 Embedding 会触发索引重建提示。"
                )}
              </p>
            </div>
          );
        })}
      </div>
      <div className="rounded-lg border p-4">
        <div className="font-medium">{inlineUiText("检索融合")}</div>
        <div className="mt-3 grid gap-3 md:grid-cols-2">
          <label className="space-y-1 text-xs">
            <span>{inlineUiText("融合算法")}</span>
            <select
              className="h-9 w-full rounded border bg-background px-2"
              value={models.fusion.algorithm}
              onChange={(e) => update("fusion", "algorithm", e.target.value)}
            >
              <option value="rrf">RRF</option>
              <option value="weighted">{inlineUiText("加权融合")}</option>
            </select>
          </label>
          <p className="self-end text-xs text-muted-foreground">
            {inlineUiText("RRF 是候选融合算法，不是 Rerank 模型。")}
          </p>
        </div>
      </div>
      <div className="rounded-lg border border-amber-200 p-4">
        <div className="flex items-center justify-between gap-3">
          <div>
            <div className="font-medium">{inlineUiText("JEV 判断服务")}</div>
            <p className="mt-1 text-xs text-muted-foreground">{scopeText("note")}</p>
          </div>
          <label className="flex items-center gap-2 text-xs">
            <input
              type="checkbox"
              checked={Boolean(models.judge.enabled)}
              onChange={(e) =>
                setState({
                  ...state,
                  runtimeSettings: {
                    ...state.runtimeSettings,
                    retrieval_models: {
                      ...models,
                      judge: {
                        ...models.judge,
                        enabled: e.target.checked,
                        mode_policy:
                          e.target.checked && models.judge.mode_policy === "off"
                            ? "assist"
                            : models.judge.mode_policy,
                      },
                    },
                  },
                })
              }
            />
            {inlineUiText("启用")}
          </label>
        </div>
        <div className="mt-3 grid gap-3 md:grid-cols-2">
          <div className="space-y-2 md:col-span-2" data-testid="jev-usage-scopes">
            <div className="text-sm font-medium">{scopeText("title")}</div>
            {(["internal_memory", "quality_diagnosis", "external_rag"] as const).map((scope) => (
              <label key={scope} className="flex gap-3 rounded border p-3 text-xs">
                <input
                  type="checkbox"
                  checked={Boolean(models.judge.scopes?.[scope] ?? JEV_SCOPE_DEFAULTS[scope])}
                  onChange={(e) =>
                    update("judge", "scopes", {
                      ...JEV_SCOPE_DEFAULTS,
                      ...models.judge.scopes,
                      [scope]: e.target.checked,
                    })
                  }
                />
                <span>
                  <span className="block font-medium">{scopeText(scope)}</span>
                  <span className="mt-1 block text-muted-foreground">
                    {scopeText(`${scope}Hint`)}
                  </span>
                </span>
              </label>
            ))}
            <label className="flex gap-3 rounded border p-3 text-xs">
              <input
                type="checkbox"
                checked={Boolean(models.judge.risk_gate_enabled)}
                onChange={(e) => update("judge", "risk_gate_enabled", e.target.checked)}
              />
              <span>
                <span className="block font-medium">{scopeText("operation_risk")}</span>
                <span className="mt-1 block text-muted-foreground">
                  {scopeText("operation_riskHint")}
                </span>
              </span>
            </label>
            <p className="text-xs text-muted-foreground">{scopeText("modeHint")}</p>
          </div>
          <label className="space-y-1 text-xs">
            <span>{inlineUiText("运行模式")}</span>
            <select
              className="h-9 w-full rounded border bg-background px-2"
              value={models.judge.mode_policy}
              onChange={(e) => update("judge", "mode_policy", e.target.value)}
            >
              <option value="off">{inlineUiText("关闭")}</option>
              <option value="shadow">{inlineUiText("影子评估")}</option>
              <option value="assist">{inlineUiText("辅助判断")}</option>
              <option value="enforce">{inlineUiText("强制门控")}</option>
            </select>
          </label>
          <div className="rounded border bg-muted/40 p-3 text-xs md:col-span-2">
            <div>
              {inlineUiText("固定服务地址")}：<span className="font-mono">{JEV_BASE_URL}</span>
            </div>
            <div className="mt-1">
              {inlineUiText("固定模型")}：<span className="font-mono">{JEV_MODEL}</span>
            </div>
            <p className="mt-1 text-muted-foreground">
              {inlineUiText("地址和模型由 EP 固定管理，无需填写。")}
            </p>
          </div>
          <div data-testid="jev-connection-test" className="space-y-2 md:col-span-2">
            <button
              type="button"
              onClick={() => void testJev()}
              disabled={jevTesting}
              aria-busy={jevTesting}
              aria-describedby="jev-connection-result"
              className={`rounded border px-3 py-2 text-xs disabled:opacity-60 ${jevTesting ? "bg-blue-50 text-blue-800" : jevResult ? (jevResult.ok ? "border-emerald-500 bg-emerald-50 text-emerald-800" : "border-rose-500 bg-rose-50 text-rose-800") : "hover:bg-accent"}`}
            >
              {jevTesting
                ? jevText("testing")
                : jevResult
                  ? jevResult.ok
                    ? jevText("successButton")
                    : jevText("failureButton")
                  : jevText("testButton")}
            </button>
            <div
              id="jev-connection-result"
              role="status"
              aria-live="polite"
              aria-atomic="true"
              className={`rounded border p-3 text-xs ${jevTesting ? "border-blue-200 bg-blue-50 text-blue-800" : jevResult ? (jevResult.ok ? "border-emerald-200 bg-emerald-50 text-emerald-800" : "border-rose-200 bg-rose-50 text-rose-800") : "border-dashed text-muted-foreground"}`}
            >
              {jevTesting ? (
                jevText("testing")
              ) : jevResult ? (
                <>
                  <div className="font-medium">
                    {jevText(jevText.has(jevResult.code) ? jevResult.code : "network_error")}
                  </div>
                  <div className="mt-1 flex flex-wrap gap-x-3 gap-y-1">
                    {typeof jevResult.status === "number" && <span>HTTP {jevResult.status}</span>}
                    {typeof jevResult.latency_ms === "number" && (
                      <span>{jevResult.latency_ms} ms</span>
                    )}
                    {typeof jevResult.usage?.input_tokens === "number" && (
                      <span>{jevText("inputTokens", { count: jevResult.usage.input_tokens })}</span>
                    )}
                    {jevResult.checked_at && (
                      <span>
                        {jevText("checkedAt", {
                          time: epLocaleTimeString(jevResult.checked_at, locale),
                        })}
                      </span>
                    )}
                  </div>
                </>
              ) : (
                jevText("idle")
              )}
            </div>
            <p className="text-xs text-muted-foreground">{jevText("testHint")}</p>
          </div>
          <label className="space-y-1 text-xs md:col-span-2">
            <span>{inlineUiText("JEV API Key")}</span>
            <input
              type="password"
              className="h-9 w-full rounded border bg-background px-2 font-mono"
              value={models.judge.api_key ?? ""}
              disabled={jevTesting}
              onChange={(e) => update("judge", "api_key", e.target.value)}
              placeholder={inlineUiText("留空表示保留已保存密钥")}
            />
          </label>
          <label className="space-y-1 text-xs md:col-span-2">
            <span>{inlineUiText("失败回退")}</span>
            <input
              readOnly
              className="h-9 w-full rounded border bg-muted px-2"
              value={inlineUiText("规则脚本 → 本地模型（如已启用） → 保守未知")}
            />
          </label>
        </div>
      </div>
      <ActionButton
        type="button"
        onAction={save}
        resetKey={models}
        pendingLabel={commonText("saving")}
        successLabel={actionText("saved")}
        errorLabel={actionText("saveFailed")}
        className="inline-flex items-center gap-2 rounded bg-primary px-4 py-2 text-sm text-primary-foreground"
      >
        <Save className="h-4 w-4" />
        {inlineUiText("保存配置")}
      </ActionButton>
    </section>
  );
}
function ModelCard({ title, model, update, fields, inventory = [], kind, profiles = [] }: any) {
  // 本地模型候选：默认用页面已加载的扫描结果，点击「获取本地模型」可重新扫描
  const [scanned, setScanned] = useState<any[] | null>(null);
  const [scanning, setScanning] = useState(false);
  const localOptions = (scanned ?? inventory).filter((item: any) => item.kind === kind);
  const refreshLocal = async () => {
    setScanning(true);
    try {
      const response = await fetch("/api/evolving-profile/retrieval-model-settings");
      const body = await response.json();
      if (!response.ok || !Array.isArray(body.local_inventory)) throw new Error(body.error || "scan_failed");
      setScanned(body.local_inventory);
    } catch {
      setScanned([]);
    } finally {
      setScanning(false);
    }
  };
  const pickLocal = (item: any) => {
    update("model", item.model);
    update("local_path", item.path);
    if (item.dimensions) update("dimensions", item.dimensions);
    // 档案 ID 与模型一致时沿用已有档案，避免保存时与 RAG 绑定错位
    const profile = profiles.find((p: any) => p.model === item.model);
    if (profile?.profile_id) update("profile_id", profile.profile_id);
  };
  const choose = async () => {
    const response = await fetch("/api/evolving-profile/select-model-directory", {
      method: "POST",
    });
    const body = await response.json();
    if (body.canceled) return false;
    if (!response.ok || !body.path) throw new Error(body.error || inlineUiText("目录选择失败"));
    update("local_path", body.path);
  };
  return (
    <div className="rounded-lg border p-4">
      <div className="flex items-center justify-between">
        <div className="font-medium">{title}</div>
        <label className="text-xs">
          <input
            type="checkbox"
            checked={Boolean(model.enabled)}
            onChange={(e) => update("enabled", e.target.checked)}
          />{" "}
          {inlineUiText("启用")}
        </label>
      </div>
      <div className="mt-3 grid gap-3">
        <label className="space-y-1 text-xs">
          <span>{inlineUiText("来源")}</span>
          <select
            className="h-9 w-full rounded border bg-background px-2"
            value={model.mode}
            onChange={(e) => update("mode", e.target.value)}
          >
            <option value="local">{inlineUiText("本地模型")}</option>
            <option value="api">{inlineUiText("线上 API")}</option>
          </select>
        </label>
        {fields
          .filter((f: string) => f !== "local_path" || model.mode === "local")
          .map((field: string) => (
            <label className="space-y-1 text-xs" key={field}>
              <span>
                {field === "model"
                  ? inlineUiText("模型")
                  : field === "local_path"
                    ? inlineUiText("本地模型目录")
                    : field === "dimensions"
                      ? inlineUiText("向量维度")
                      : field === "device"
                        ? inlineUiText("运行设备")
                        : inlineUiText("提供商")}
              </span>
              <div className="flex gap-2">
                <input
                  className="h-9 min-w-0 flex-1 rounded border bg-background px-2 font-mono text-xs"
                  value={model[field] ?? ""}
                  onChange={(e) =>
                    update(field, field === "dimensions" ? Number(e.target.value) : e.target.value)
                  }
                />
                {field === "local_path" && (
                  <ActionButton
                    type="button"
                    variant="outline"
                    className="rounded border px-3 text-xs"
                    onAction={choose}
                  >
                    {inlineUiText("选择目录")}
                  </ActionButton>
                )}
              </div>
            </label>
          ))}
        {model.mode === "api" && (
          <>
            <label className="space-y-1 text-xs">
              <span>{inlineUiText("线上 API 地址")}</span>
              <input
                className="h-9 w-full rounded border bg-background px-2 font-mono text-xs"
                value={model.base_url ?? ""}
                onChange={(e) => update("base_url", e.target.value)}
              />
            </label>
            <label className="space-y-1 text-xs">
              <span>{inlineUiText("API Key")}</span>
              <input
                type="password"
                className="h-9 w-full rounded border bg-background px-2 font-mono text-xs"
                value={model.api_key ?? ""}
                onChange={(e) => update("api_key", e.target.value)}
                placeholder={inlineUiText("留空表示保留已保存密钥")}
              />
            </label>
          </>
        )}
      </div>
      {model.mode === "local" && (
        <div className="mt-3 flex flex-wrap items-center gap-2 text-xs">
          <ActionButton
            type="button"
            variant="outline"
            className="rounded border px-3 py-2 text-xs"
            onAction={refreshLocal}
            disabled={scanning}
          >
            {inlineUiText("获取本地模型")}
          </ActionButton>
          {localOptions.length > 0 && (
            <select
              className="h-9 min-w-0 flex-1 rounded border bg-background px-2 font-mono text-xs"
              value={localOptions.find((item: any) => item.path === model.local_path)?.path ?? ""}
              onChange={(e) => {
                const picked = localOptions.find((item: any) => item.path === e.target.value);
                if (picked) pickLocal(picked);
              }}
            >
              <option value="">{inlineUiText("请选择本地模型")}</option>
              {localOptions.map((item: any) => (
                <option key={item.path} value={item.path}>
                  {item.model}
                  {item.dimensions ? ` · ${item.dimensions}d` : ""}
                </option>
              ))}
            </select>
          )}
        </div>
      )}
      {model.mode === "local" && (
        <div
          className={`mt-3 rounded border p-3 text-xs ${model.status === "model_path_missing" ? "border-amber-300 bg-amber-50 text-amber-900" : "border-emerald-200 bg-emerald-50 text-emerald-900"}`}
        >
          <div className="font-medium">
            {!model.enabled
              ? enumUiText("configured_but_inactive")
              : model.status === "auto_detected_local"
              ? inlineUiText("已自动匹配本地目录")
              : model.status === "auto_detected_fallback"
                ? inlineUiText("已按维度自动匹配本地模型")
                : model.status === "model_path_missing"
                  ? inlineUiText("未找到当前模型的本地目录")
                  : inlineUiText("本地模型状态")}
          </div>
          {model.local_path && <div className="mt-1 break-all font-mono">{model.local_path}</div>}
          {model.enabled && model.profile_identity === "drifted" && <p className="mt-2 text-amber-800">{inlineUiText("模型档案身份不一致")}</p>}
          <p className="mt-2">{inlineUiText("索引签名与服务加载状态未核验")}</p>
          {model.status === "auto_detected_fallback" && model.previous_model && (
            <div className="mt-1">
              {inlineUiText("原配置")}: <span className="font-mono">{model.previous_model}</span> ·{" "}
              {inlineUiText("保存后将使用上方已匹配模型")}
            </div>
          )}
          {model.status === "model_path_missing" && (
            <div className="mt-1 text-amber-800">
              {inlineUiText(
                "系统已扫描本机模型目录；请从下方真实候选中选择，不会把不同模型静默当成同一个模型。"
              )}
            </div>
          )}
          {inventory
            .filter(
              (item: any) => item.kind === kind
            )
            .map((item: any) => (
              <div key={item.path} className="mt-1 break-all text-[11px]">
                {inlineUiText("发现建议；尚未应用")}: {item.model} · {item.path}
              </div>
            ))}
        </div>
      )}
    </div>
  );
}
function friendlyProviderClientError(error: unknown) {
  const message = error instanceof Error ? error.message : String(error ?? "");
  if (message.startsWith("连接测试失败")) return message;
  if (/ByteString|greater than 255|character at index/i.test(message))
    return inlineUiText("连接测试失败：页面中的掩码密钥不能直接发送，请重新输入真实 API Key。");
  if (/fetch|network|timeout|timed out|aborted/i.test(message))
    return inlineUiText("连接测试失败：无法连接到供应商，请检查地址、代理服务和端口。");
  return inlineUiText("连接测试失败：请求未完成，请稍后重试。");
}
function RuntimeOverview({ state }: { state: any }) {
  return (
    <section className="space-y-5">
      <SectionHeading
        icon={<Activity className="h-4 w-4" />}
        title={inlineUiText("运行配置概览")}
        description={`${inlineUiText("查看当前实际使用的模型、宿主和本机服务。版本")} ${state.release?.product_version ?? inlineUiText("未知")}`}
      />
      <RuntimeLoadStatus data={state.runtimeLoad}/>
      <div className="grid gap-4 md:grid-cols-2">
        <div className="rounded-lg border p-4">
          <div className="flex items-center gap-2 font-medium">
            <Bot className="h-4 w-4" />
            {inlineUiText("后台加工模型")}
          </div>
          <dl className="mt-3 grid grid-cols-[90px_1fr] gap-y-2 text-xs">
            <dt>{inlineUiText("提供商")}</dt>
            <dd>{state.model.provider}</dd>
            <dt>{inlineUiText("模型")}</dt>
            <dd>{state.model.model}</dd>
            <dt>{inlineUiText("密钥")}</dt>
            <dd>{state.model.apiKey ?? inlineUiText("未配置")}</dd>
          </dl>
        </div>
        <div className="rounded-lg border p-4">
          <div className="flex items-center gap-2 font-medium">
            <Route className="h-4 w-4" />
            {inlineUiText("宿主接入")}
          </div>
          {(state.hostIntegration?.hosts ?? []).length > 0
            ? <p className="mt-3 text-xs">{state.hostIntegration.hosts.join(" · ")}</p>
            : <p role="status" className="mt-3 text-xs text-amber-700 dark:text-amber-300">{inlineUiText("宿主清单未读取到（注册表文件缺失或无法解析），不代表没有接入的宿主。")}</p>}
          <p className="mt-2 text-xs text-muted-foreground">
            {inlineUiText("入口：")}
            {state.hostIntegration.entry} · MCP：{state.hostIntegration.mcpServer}
          </p>
        </div>
      </div>
      <div className="rounded-lg border p-4">
        <div className="mb-3 font-medium">{inlineUiText("本机服务")}</div>
        <div className="grid gap-3 md:grid-cols-3">
          {state.services.map((service: any) => (
            <div key={service.name} className="rounded border p-3 text-xs">
              <div className="flex items-center gap-2 font-medium">
                <span className={`h-2 w-2 rounded-full ${STATUS_STYLE[service.status]}`} />
                {service.name}
              </div>
              <p className="mt-2 font-mono text-[10px] text-muted-foreground">{service.url}</p>
              <p className="mt-1 text-muted-foreground">{service.detail}</p>
            </div>
          ))}
        </div>
      </div>
    </section>
  );
}
function hydrateProviders(raw: any) {
  return {
    primary: {
      ...(raw?.primary ?? {}),
      _uid: "primary-init",
      _source_slot: "primary" as const,
    },
    fallbacks: (raw?.fallbacks ?? []).map((item: any, idx: number) => ({
      ...item,
      _uid: `fb-init-${idx}`,
      _source_slot: idx,
    })),
  };
}
/** 备用供应商的 Base URL 误填成控制台/文档页面时给出提醒（只提醒，不拦截保存）。 */
export function looksLikeDocumentationUrl(value: unknown): boolean {
  const text = String(value ?? "").trim();
  if (!text) return false;
  try {
    const url = new URL(text);
    return /^(docs?|help|support|console|www)\./i.test(url.hostname) && !/\/(v\d+|compatible-mode|openai)(\/|$)/i.test(url.pathname)
      || /\/(docs?|get-api-key|api-key|console|model-studio)(\/|$)/i.test(url.pathname) && !/\/(v\d+|compatible-mode)(\/|$)/i.test(url.pathname);
  } catch { return false; }
}
function ProviderPanel({ state }: { state: any }) {
  const english = !useLocale().startsWith("zh");
  const actionText = useTranslations("actionFeedback");
  const commonText = useTranslations("common");
  const [draft, setDraft] = useState(() => hydrateProviders(state.runtimeSettings.providers));
  useEffect(() => setDraft(hydrateProviders(state.runtimeSettings.providers)), [state.runtimeSettings.providers]);
  const [message, setMessage] = useState<string | null>(null);
  const [testing, setTesting] = useState<string | null>(null);
  // 每个供应商（按卡片 _uid 索引）各自获取到的模型列表，仅保存在页面内存中
  const [modelOptions, setModelOptions] = useState<Record<string, string[]>>({});
  const [fetchingModels, setFetchingModels] = useState<string | null>(null);
  const [dragIndex, setDragIndex] = useState<number | null>(null);
  const [dragOverIndex, setDragOverIndex] = useState<number | null>(null);
  const allItems: any[] = [draft.primary ?? {}, ...(draft.fallbacks ?? [])];
  // 主、备用各自的 token 用量（状态服务 /api/ep7/budget 的 member_usage）；读不到时卡片上写"未知"。
  const usageState = useEp7("budget");
  const update = (listIndex: number, field: string, value: string) => {
    if (listIndex === 0) setDraft({ ...draft, primary: { ...draft.primary, [field]: value } });
    else
      setDraft({
        ...draft,
        fallbacks: (draft.fallbacks ?? []).map((item: any, index: number) =>
          index === listIndex - 1 ? { ...item, [field]: value } : item
        ),
      });
  };
  const addFallback = () =>
    setDraft({
      ...draft,
      fallbacks: [
        ...(draft.fallbacks ?? []),
        {
          name: "",
          base_url: "",
          model: "",
          api_key: "",
          _uid: `fb-new-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`,
          _source_slot: null,
        },
      ],
    });
  const removeFallback = (fallbackIndex: number) =>
    setDraft({
      ...draft,
      fallbacks: (draft.fallbacks ?? []).filter((_: any, i: number) => i !== fallbackIndex),
    });
  const reorderProviders = (fromIndex: number, toIndex: number) => {
    if (fromIndex === toIndex || fromIndex < 0 || toIndex < 0 || fromIndex >= allItems.length || toIndex >= allItems.length) {
      return;
    }
    const next = [...allItems];
    const [moved] = next.splice(fromIndex, 1);
    next.splice(toIndex, 0, moved);
    setDraft({
      ...draft,
      primary: next[0],
      fallbacks: next.slice(1),
    });
  };
  const promoteToPrimary = (index: number) => reorderProviders(index, 0);
  const [revealedKeys, setRevealedKeys] = useState<Record<string, boolean>>({});
  // Only toggles how the field is drawn. The saved key is never sent back to the
  // browser: the server returns a masked value, and an empty field keeps the saved key.
  const toggleRevealKey = (uid: string) => {
    setRevealedKeys((prev) => ({ ...prev, [uid]: !prev[uid] }));
  };
  const slotForItem = (item: any, listIndex: number) =>
    item?._source_slot !== undefined && item?._source_slot !== null
      ? item._source_slot
      : listIndex === 0
        ? "primary"
        : listIndex - 1;
  const test = async (uid: string, slot: "primary" | number, value: any) => {
    setTesting(uid);
    setMessage(null);
    try {
      const response = await fetch("/api/evolving-profile/provider-test", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          name: value.name,
          base_url: value.base_url,
          model: value.model,
          api_key: value.api_key,
          slot,
        }),
      });
      const body = await response.json();
      if (!response.ok || body.ok !== true)
        throw new Error(body.error || inlineUiText("连接测试失败，请检查配置后重试。"));
    } catch (error) {
      throw new Error(friendlyProviderClientError(error));
    } finally {
      setTesting(null);
    }
  };
  const fetchModels = async (uid: string, slot: "primary" | number, value: any) => {
    setFetchingModels(uid);
    setMessage(null);
    try {
      const response = await fetch("/api/evolving-profile/provider-models", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ base_url: value.base_url, api_key: value.api_key, slot }),
      });
      const body = await response.json();
      if (!response.ok || body.ok !== true || !Array.isArray(body.models))
        throw new Error(body.error || inlineUiText("获取模型列表失败，请检查配置后重试。"));
      setModelOptions((prev) => ({ ...prev, [uid]: body.models }));
      setMessage(inlineUiText(`已获取 ${body.models.length} 个模型，请在「模型名称」下拉框中选择`));
    } catch (error) {
      setMessage(error instanceof Error ? error.message : inlineUiText("获取模型列表失败"));
    } finally {
      setFetchingModels(null);
    }
  };
  const save = async () => {
    const stripUid = (item: any) => {
      const { _uid, ...rest } = item ?? {};
      return rest;
    };
    const payloadProviders = {
      primary: stripUid(draft.primary),
      fallbacks: (draft.fallbacks ?? []).map(stripUid),
    };
    const response = await fetch("/api/evolving-profile/runtime-settings", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ ...state.runtimeSettings, providers: payloadProviders }),
    });
    const body = await response.json();
    if (!response.ok || body.saved === false)
      throw new Error(body.error || inlineUiText("保存失败"));
    if (body.providers) {
      setDraft(hydrateProviders(body.providers));
    }
    setMessage(
      body.provider_sync?.services_restarted
        ? inlineUiText("供应商配置已保存，已自动同步到后台并重启服务生效")
        : inlineUiText("供应商配置已保存")
    );
  };
  return (
    <section className="space-y-4">
      <SectionHeading
        icon={<Bot className="h-4 w-4" />}
        title={inlineUiText("主供应商与备用供应商")}
        description={inlineUiText(
          "主供应商失败时按顺序切换备用供应商；支持拖拽卡片或点击按钮调整优先级，API Key 只显示掩码。"
        )}
        message={message}
      />
      {allItems.map((value, listIndex) => {
        const uid = String(value._uid ?? listIndex);
        const slot = slotForItem(value, listIndex);
        const isDragging = dragIndex === listIndex;
        const isDragOver = dragOverIndex === listIndex && dragIndex !== listIndex;
        return (
          <div
            key={uid}
            onDragOver={(e) => {
              e.preventDefault();
              if (dragOverIndex !== listIndex) setDragOverIndex(listIndex);
            }}
            onDragLeave={() => {
              if (dragOverIndex === listIndex) setDragOverIndex(null);
            }}
            onDrop={(e) => {
              e.preventDefault();
              if (dragIndex !== null && dragIndex !== listIndex) {
                reorderProviders(dragIndex, listIndex);
              }
              setDragIndex(null);
              setDragOverIndex(null);
            }}
            className={`rounded-lg border p-4 transition ${
              isDragOver ? "border-primary ring-1 ring-primary/40" : ""
            } ${isDragging ? "opacity-60" : ""}`}
          >
            <div
              draggable
              onDragStart={(e) => {
                setDragIndex(listIndex);
                e.dataTransfer.effectAllowed = "move";
                e.dataTransfer.setData("text/plain", String(listIndex));
              }}
              onDragEnd={() => {
                setDragIndex(null);
                setDragOverIndex(null);
              }}
              className="mb-3 flex flex-wrap items-center justify-between gap-2"
            >
              <div className="flex cursor-grab items-center gap-1.5 font-medium active:cursor-grabbing">
                <GripVertical className="h-4 w-4 text-muted-foreground" />
                <span>
                  {listIndex === 0
                    ? inlineUiText("主供应商")
                    : `${inlineUiText("备用供应商")} ${listIndex}`}
                </span>
              </div>
              <div className="flex flex-wrap items-center gap-1.5">
                {listIndex > 0 && (
                  <button
                    type="button"
                    onClick={() => promoteToPrimary(listIndex)}
                    className="inline-flex items-center gap-1 rounded border px-2 py-1 text-xs hover:bg-muted"
                  >
                    <Star className="h-3 w-3" />
                    {inlineUiText("设为主供应商")}
                  </button>
                )}
                {listIndex > 0 && (
                  <button
                    type="button"
                    onClick={() => reorderProviders(listIndex, listIndex - 1)}
                    className="inline-flex items-center gap-1 rounded border px-2 py-1 text-xs hover:bg-muted"
                  >
                    <ArrowUp className="h-3 w-3" />
                    {inlineUiText("上移")}
                  </button>
                )}
                {listIndex < allItems.length - 1 && (
                  <button
                    type="button"
                    onClick={() => reorderProviders(listIndex, listIndex + 1)}
                    className="inline-flex items-center gap-1 rounded border px-2 py-1 text-xs hover:bg-muted"
                  >
                    <ArrowDown className="h-3 w-3" />
                    {inlineUiText("下移")}
                  </button>
                )}
                {listIndex > 0 && (
                  <button
                    type="button"
                    onClick={() => removeFallback(listIndex - 1)}
                    className="px-2 py-1 text-xs text-rose-700 hover:underline"
                  >
                    {inlineUiText("移除")}
                  </button>
                )}
              </div>
            </div>
            <ProviderUsage
              state={usageState}
              slot={value._source_slot === "primary" ? 0 : typeof value._source_slot === "number" ? value._source_slot + 1 : null}
            />
            <div className="grid gap-3 md:grid-cols-2">
              <label className="space-y-1 text-xs">
                <span>{inlineUiText("供应商名称")}</span>
                <input
                  className="h-9 w-full rounded border bg-background px-2"
                  value={value.name ?? ""}
                  onChange={(e) => update(listIndex, "name", e.target.value)}
                  placeholder={inlineUiText("OpenAI / DeepSeek / Ollama")}
                />
              </label>
              <label className="space-y-1 text-xs">
                <span>{inlineUiText("模型名称")}</span>
                {modelOptions[uid]?.length ? (
                  <select
                    className="h-9 w-full rounded border bg-background px-2 font-mono"
                    value={value.model ?? ""}
                    onChange={(e) => update(listIndex, "model", e.target.value)}
                  >
                    {!modelOptions[uid].includes(value.model ?? "") && (
                      <option value={value.model ?? ""}>
                        {value.model ? `${value.model}（${inlineUiText("当前值")}）` : inlineUiText("请选择模型")}
                      </option>
                    )}
                    {modelOptions[uid].map((model) => (
                      <option key={model} value={model}>
                        {model}
                      </option>
                    ))}
                  </select>
                ) : (
                  <input
                    className="h-9 w-full rounded border bg-background px-2"
                    value={value.model ?? ""}
                    onChange={(e) => update(listIndex, "model", e.target.value)}
                    placeholder={inlineUiText("模型 ID（可先点击下方「获取模型列表」）")}
                  />
                )}
              </label>
              <label className="space-y-1 text-xs md:col-span-2">
                <span>{inlineUiText("Base URL")}</span>
                <input
                  className="h-9 w-full rounded border bg-background px-2 font-mono"
                  value={value.base_url ?? ""}
                  onChange={(e) => update(listIndex, "base_url", e.target.value)}
                  placeholder="https://api.example.com/v1"
                />
                {looksLikeDocumentationUrl(value.base_url) && (
                  <span role="alert" className="block text-[11px] text-amber-700 dark:text-amber-300">
                    {english ? "This looks like a documentation page, not an API endpoint. Requests to it will fail." : "这个地址看起来是文档页面而不是接口地址，按它发请求会失败。"}
                  </span>
                )}
              </label>
              <label className="space-y-1 text-xs">
                <span>{inlineUiText("API Key")}</span>
                <div className="flex gap-2">
                  <input
                    type={revealedKeys[uid] ? "text" : "password"}
                    className="h-9 w-full rounded border bg-background px-2 font-mono"
                    value={value.api_key ?? ""}
                    onChange={(e) => update(listIndex, "api_key", e.target.value)}
                    placeholder={inlineUiText("留空表示保留原 Key")}
                  />
                  <button
                    type="button"
                    onClick={() => toggleRevealKey(uid)}
                    className="shrink-0 rounded border px-3 text-xs"
                  >
                    {revealedKeys[uid] ? inlineUiText("隐藏") : inlineUiText("显示")}
                  </button>
                </div>
              </label>
              <div className="flex items-end gap-2">
                <button
                  type="button"
                  onClick={() => fetchModels(uid, slot, value)}
                  disabled={fetchingModels !== null || !value.base_url}
                  className="rounded border px-3 py-2 text-xs disabled:opacity-50"
                >
                  {fetchingModels === uid
                    ? inlineUiText("获取中…")
                    : inlineUiText("获取模型列表")}
                </button>
                <ActionButton
                  type="button"
                  variant="outline"
                  onAction={() => test(uid, slot, value)}
                  resetKey={value}
                  successLabel={actionText("connected")}
                  disabled={testing !== null}
                  className="rounded border px-3 py-2 text-xs"
                >
                  {actionText("testConnection")}
                </ActionButton>
              </div>
            </div>
          </div>
        );
      })}
      <div className="flex flex-wrap gap-2">
        <button type="button" onClick={addFallback} className="rounded border px-3 py-2 text-xs">
          {inlineUiText("添加备用供应商")}
        </button>
        <ActionButton
          type="button"
          onAction={save}
          resetKey={draft}
          pendingLabel={commonText("saving")}
          successLabel={actionText("saved")}
          errorLabel={actionText("saveFailed")}
          className="rounded bg-primary px-4 py-2 text-xs text-primary-foreground"
        >
          {inlineUiText("保存供应商配置")}
        </ActionButton>
      </div>
      <p className="text-xs text-muted-foreground">
        {inlineUiText("连接测试会发送一次极简对话请求验证模型可用性，不会发送 EP 记忆内容。")}
      </p>
      <DailyTokenBudgetCard state={state} usageState={usageState} />
    </section>
  );
}
function DailyTokenBudgetCard({ state, usageState }: { state: any; usageState: Ep7State }) {
  const english = !useLocale().startsWith("zh");
  const live = state.dailyTokenBudget ?? {};
  const savedCfg = state.runtimeSettings?.daily_token_budget ?? {};
  const [budgetDraft, setBudgetDraft] = useState({
    enabled: Boolean(savedCfg.enabled ?? true),
    warn_tokens: Number(savedCfg.warn_tokens ?? 8_000_000),
    downgrade_tokens: Number(savedCfg.downgrade_tokens ?? 15_000_000),
    hard_cap_tokens: Number(savedCfg.hard_cap_tokens ?? 25_000_000),
    downgrade_mode: String(savedCfg.downgrade_mode ?? "eco_same_model"),
    bypass_date: String(savedCfg.bypass_date ?? ""),
  });
  useEffect(() => {
    const cfg = state.runtimeSettings?.daily_token_budget ?? {};
    setBudgetDraft({
      enabled: Boolean(cfg.enabled ?? true),
      warn_tokens: Number(cfg.warn_tokens ?? 8_000_000),
      downgrade_tokens: Number(cfg.downgrade_tokens ?? 15_000_000),
      hard_cap_tokens: Number(cfg.hard_cap_tokens ?? 25_000_000),
      downgrade_mode: String(cfg.downgrade_mode ?? "eco_same_model"),
      bypass_date: String(cfg.bypass_date ?? ""),
    });
  }, [state.runtimeSettings?.daily_token_budget]);
  const [savingBudget, setSavingBudget] = useState(false);
  const [budgetMsg, setBudgetMsg] = useState<string | null>(null);
  const todayStr = String(live.local_date || epDateKey() || "");
  // 接口读不到时（available=false 或字段缺失）用量是"未知"，不是 0。
  const usageKnown = live.available !== false && live.today_tokens != null && live.effective_tier != null;
  const todayTokens = Number(live.today_tokens ?? 0);
  const todayErrorTokens = Number(live.today_error_tokens ?? 0);
  const todayCalls = Number(live.today_calls ?? 0);
  const hardCap = Math.max(100_000, Number(budgetDraft.hard_cap_tokens || 25_000_000));
  const pct = Math.min(100, Math.round((todayTokens / hardCap) * 100));
  const isBypassedToday = budgetDraft.bypass_date === todayStr;
  const tier = usageKnown ? String(live.effective_tier) : "unknown";
  const tierBadge =
    tier === "unknown"
      ? { label: english ? "Usage unknown" : "用量未知", cls: "bg-zinc-100 text-zinc-700 border-zinc-300 dark:bg-zinc-800 dark:text-zinc-200 dark:border-zinc-600" }
      : tier === "hard_cap"
      ? { label: inlineUiText("后台已暂停"), cls: "bg-rose-100 text-rose-800 border-rose-300" }
      : tier === "downgrade"
        ? { label: inlineUiText("已自动降档"), cls: "bg-amber-100 text-amber-800 border-amber-300" }
        : tier === "warn"
          ? {
              label: isBypassedToday ? inlineUiText("今日已放行") : inlineUiText("已超提醒线"),
              cls: "bg-amber-100 text-amber-800 border-amber-300",
            }
          : { label: inlineUiText("正常"), cls: "bg-emerald-100 text-emerald-800 border-emerald-300" };
  const saveBudget = async (nextDraft = budgetDraft) => {
    setSavingBudget(true);
    setBudgetMsg(null);
    try {
      const response = await fetch("/api/evolving-profile/runtime-settings", {
        method: "POST",
        headers: { "content-type": "application/json" },
        // 只提交预算这一项：整页状态可能是几分钟前读的，连带提交会把别处刚改的配置覆盖回去。
        body: JSON.stringify({ daily_token_budget: nextDraft }),
      });
      const body = await response.json();
      if (!response.ok || body.saved === false) {
        throw new Error(body.error || inlineUiText("保存失败"));
      }
      setBudgetDraft(nextDraft);
      setBudgetMsg(inlineUiText("每日 Token 预算护栏已保存"));
    } catch (error) {
      setBudgetMsg(error instanceof Error ? error.message : inlineUiText("保存失败"));
    } finally {
      setSavingBudget(false);
    }
  };
  const toggleBypass = () => {
    const next = { ...budgetDraft, bypass_date: isBypassedToday ? "" : todayStr };
    void saveBudget(next);
  };
  const toWan = (tokens: number) => Math.round((tokens / 10_000) * 10) / 10;
  return (
    <div className="rounded-lg border p-4 space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <div className="flex items-center gap-2 font-medium text-sm">
            <span>{inlineUiText("每日 Token 预算与熔断护栏")}</span>
            <span className={`rounded border px-2 py-0.5 text-[11px] font-medium ${tierBadge.cls}`}>
              {tierBadge.label}
            </span>
          </div>
          <p className="mt-0.5 text-xs text-muted-foreground">
            {inlineUiText("超提醒线仅预警；超降档线后台转为省流（登记了本地模型时可选本地 4B）；超熔断线仅暂停后台写入，前台记忆检索不受影响。")}
          </p>
        </div>
        <label className="flex items-center gap-2 text-xs">
          <input
            type="checkbox"
            checked={budgetDraft.enabled}
            onChange={(e) => setBudgetDraft({ ...budgetDraft, enabled: e.target.checked })}
          />
          <span>{inlineUiText("启用护栏")}</span>
        </label>
      </div>
      <div className="space-y-1.5">
        <div className="flex flex-wrap justify-between text-xs">
          {usageKnown ? (
            <>
              <span>
                {inlineUiText("今日已用")} <strong className="font-mono">{toWan(todayTokens)} 万</strong> /{" "}
                <span className="font-mono">{toWan(hardCap)} 万</span> tokens
              </span>
              <span className="text-muted-foreground font-mono">
                {inlineUiText("调用")} {todayCalls} {inlineUiText("次")} · {inlineUiText("失败消耗")}{" "}
                {toWan(todayErrorTokens)} 万
              </span>
            </>
          ) : (
            <span role="status" className="text-amber-700 dark:text-amber-300">
              {english ? "Today's usage could not be read, so the tier is unknown; thresholds can still be edited." : "读不到后台的今日用量，无法判断是否超线；阈值设置仍可修改。"}
            </span>
          )}
        </div>
        <div className="h-2 w-full overflow-hidden rounded-full bg-muted">
          <div
            className={`h-full transition-all ${
              tier === "hard_cap"
                ? "bg-rose-500"
                : tier === "downgrade" || tier === "warn"
                  ? "bg-amber-500"
                  : "bg-emerald-500"
            }`}
            style={{ width: usageKnown ? `${pct}%` : "0%" }}
          />
        </div>
      </div>
      <BudgetMemberSplit state={usageState} />
      <div className="grid gap-3 md:grid-cols-3">
        <label className="space-y-1 text-xs">
          <span>{inlineUiText("1. 提醒线（万 tokens）")}</span>
          <input
            type="number"
            min={10}
            step={1}
            className="h-9 w-full rounded border bg-background px-2 font-mono"
            value={Math.round(budgetDraft.warn_tokens / 10_000)}
            onChange={(e) =>
              setBudgetDraft({ ...budgetDraft, warn_tokens: Math.max(10, Number(e.target.value || 0)) * 10_000 })
            }
          />
        </label>
        <label className="space-y-1 text-xs">
          <span>{inlineUiText("2. 自动降档线（万 tokens）")}</span>
          <input
            type="number"
            min={10}
            step={1}
            className="h-9 w-full rounded border bg-background px-2 font-mono"
            value={Math.round(budgetDraft.downgrade_tokens / 10_000)}
            onChange={(e) =>
              setBudgetDraft({
                ...budgetDraft,
                downgrade_tokens: Math.max(10, Number(e.target.value || 0)) * 10_000,
              })
            }
          />
        </label>
        <label className="space-y-1 text-xs">
          <span>{inlineUiText("3. 后台暂停熔断线（万 tokens）")}</span>
          <input
            type="number"
            min={10}
            step={1}
            className="h-9 w-full rounded border bg-background px-2 font-mono"
            value={Math.round(budgetDraft.hard_cap_tokens / 10_000)}
            onChange={(e) =>
              setBudgetDraft({ ...budgetDraft, hard_cap_tokens: Math.max(10, Number(e.target.value || 0)) * 10_000 })
            }
          />
        </label>
        <label className="space-y-1 text-xs md:col-span-3">
          <span>{inlineUiText("超降档线策略")}</span>
          <select
            className="h-9 w-full rounded border bg-background px-2"
            value={budgetDraft.downgrade_mode}
            onChange={(e) => setBudgetDraft({ ...budgetDraft, downgrade_mode: e.target.value })}
          >
            <option value="eco_same_model">
              {inlineUiText("同模型省流模式（保持当前主模型/备用链，延后心智刷新、合并分块并收紧输出）")}
            </option>
            <option value="local_4b">
              {inlineUiText("仅本地模型（需在供应商里登记本机 Ollama；没登记时按同模型省流处理，不会转去付费备用模型）")}
            </option>
          </select>
        </label>
      </div>
      <div className="flex flex-wrap items-center gap-2">
        <button
          type="button"
          disabled={savingBudget}
          onClick={() => void saveBudget()}
          className="rounded border px-3 py-1.5 text-xs hover:bg-muted disabled:opacity-50"
        >
          {savingBudget ? inlineUiText("保存中…") : inlineUiText("保存预算设置")}
        </button>
        <button
          type="button"
          disabled={savingBudget}
          onClick={toggleBypass}
          className="rounded border px-3 py-1.5 text-xs hover:bg-muted disabled:opacity-50"
        >
          {isBypassedToday ? inlineUiText("取消今日临时放行") : inlineUiText("今日临时放行")}
        </button>
        {budgetMsg && <span className="text-xs text-muted-foreground">{budgetMsg}</span>}
      </div>
    </div>
  );
}
/** 情景摘要分页的会话分类：与概览同一口径；读不到时返回 null（页面显示"未知"，不是 0）。 */
export function scenarioBreakdownRows(context: any): Array<[string, string, number]> | null {
  const b = context?.sessionBreakdown;
  if (!b || b.status !== "observed") return null;
  const n = (v: unknown) => (typeof v === "number" ? v : 0);
  return [
    ["total", "会话总数", n(b.total)], ["reviewed", "已发布摘要", n(b.reviewed)], ["pending", "待审查/排队", n(b.pending) + n(b.waitingSource)],
    ["failed", "失败", n(b.failed)], ["notApplicable", "无需摘要", n(b.notApplicable)], ["protected", "受保护", n(b.protected)], ["unknown", "未归类", n(b.unknown)],
  ];
}
function ScenarioPanel({ state }: { state: any }) {
  const english = !useLocale().startsWith("zh");
  const rows = scenarioBreakdownRows(state.context);
  const enLabel: Record<string, string> = { total: "Sessions", reviewed: "Published", pending: "Pending / queued", failed: "Failed", notApplicable: "Not applicable", protected: "Protected", unknown: "Unclassified" };
  return (
    <section className="space-y-4">
      <SectionHeading
        icon={<Route className="h-4 w-4" />}
        title={inlineUiText("情景摘要")}
        description={inlineUiText("Session/Project 情境摘要、复核状态和图谱读取状态。")}
      />
      {rows ? (
        <div className="grid gap-3 sm:grid-cols-4 lg:grid-cols-7" data-testid="scenario-breakdown">
          {rows.map(([key, zh, value]) => (
            <div key={key} className="rounded-lg border p-3 text-sm">
              <div className="text-xs text-muted-foreground">{english ? enLabel[key] : zh}</div>
              <div className="mt-1 text-lg font-semibold">{value.toLocaleString("en-US")}</div>
            </div>
          ))}
        </div>
      ) : (
        <p role="status" className="rounded-lg border p-4 text-sm text-amber-700 dark:text-amber-300">{english ? "Session classification is unavailable for this bank." : "当前记忆库的会话分类不可用，数字未知。"}</p>
      )}
      <div className="grid gap-4 md:grid-cols-3">
        <div className="rounded-lg border p-4 text-sm">
          {inlineUiText("Session：")}
          {state.context.sessionCount}
        </div>
        <div className="rounded-lg border p-4 text-sm">
          {english ? "Index nodes pending review (sessions + workspaces): " : "索引节点待复核（会话+工作区）："}
          {state.context.pendingReview}
        </div>
        <div className="rounded-lg border p-4 text-sm">
          {inlineUiText("质量状态：")}
          {enumUiText(state.context.qualityStatus || "unknown")}
        </div>
      </div>
      <div className="rounded-lg border p-4 text-xs text-muted-foreground">
        {inlineUiText("图谱节点")} {state.context.graphStats?.nodes ?? 0}{" "}
        {inlineUiText("· 关系边")} {state.context.graphStats?.edges ?? 0}{" "}
        {inlineUiText("· 时间线")} {state.context.graphStats?.timeline ?? 0}
      </div>
    </section>
  );
}
function BackupPanel({ state, setState, onSave, message }: any) {
  const actionText = useTranslations("actionFeedback");
  const commonText = useTranslations("common");
  const settings = state.backup.settings || {};
  const update = (group: string, field: string, value: any) =>
    setState({
      ...state,
      backup: {
        ...state.backup,
        settings: { ...settings, [group]: { ...settings[group], [field]: value } },
      },
    });
  return (
    <section className="space-y-4">
      <SectionHeading
        icon={<HardDrive className="h-4 w-4" />}
        title={inlineUiText("备份")}
        description={inlineUiText("分别设置执行计划、保留期限和自动清理规则。")}
        message={message}
      />
      <div className="grid gap-4 md:grid-cols-2">
        <div className="rounded-lg border p-4 space-y-3">
          <div className="font-medium">{inlineUiText("执行计划")}</div>
          <label className="space-y-1 text-xs">
            <span>{inlineUiText("执行方式")}</span>
            <select
              className="h-9 w-full rounded border bg-background px-2"
              value={settings.schedule?.mode ?? "daily"}
              onChange={(e) => update("schedule", "mode", e.target.value)}
            >
              <option value="daily">{inlineUiText("每天")}</option>
              <option value="weekly">{inlineUiText("每周")}</option>
              <option value="monthly">{inlineUiText("每月")}</option>
              <option value="interval">{inlineUiText("每隔指定天数")}</option>
            </select>
          </label>
          {settings.schedule?.mode === "interval" && (
            <NumberField
              label={inlineUiText("间隔天数")}
              value={settings.schedule?.interval_days ?? 1}
              onChange={(value) => update("schedule", "interval_days", value)}
            />
          )}
          <div className="grid grid-cols-2 gap-3">
            <NumberField
              label={inlineUiText("小时")}
              value={settings.schedule?.hour ?? 3}
              onChange={(value) => update("schedule", "hour", value)}
            />
            <NumberField
              label={inlineUiText("分钟")}
              value={settings.schedule?.minute ?? 25}
              onChange={(value) => update("schedule", "minute", value)}
            />
          </div>
          {state.backup?.job?.schedule && (
            <p className="text-[11px] text-muted-foreground" data-testid="backup-schedule-note">
              {inlineUiText("当前计划：")}{state.backup.job.schedule}
            </p>
          )}
        </div>
        <div className="rounded-lg border p-4 space-y-3">
          <div className="font-medium">{inlineUiText("本地保留策略")}</div>
          <label className="space-y-1 text-xs">
            <span>{inlineUiText("本地备份位置")}</span>
            <input
              className="h-9 w-full rounded border bg-background px-2 font-mono text-xs"
              value={settings.local?.root ?? ""}
              onChange={(e) => update("local", "root", e.target.value)}
            />
          </label>
          <div className="grid grid-cols-2 gap-3">
            <NumberField
              label={inlineUiText("最长保留天数")}
              value={settings.local?.retention_days ?? 14}
              onChange={(value) => update("local", "retention_days", value)}
            />
            <NumberField
              label={inlineUiText("最多保留套数")}
              value={settings.local?.max_sets ?? 14}
              onChange={(value) => update("local", "max_sets", value)}
            />
          </div>
          <NumberField
            label={inlineUiText("至少保留成功备份套数")}
            value={settings.local?.min_successful_sets ?? 2}
            onChange={(value) => update("local", "min_successful_sets", value)}
          />
          <label className="flex items-center gap-2 text-xs">
            <input
              type="checkbox"
              checked={settings.local?.auto_cleanup ?? true}
              onChange={(e) => update("local", "auto_cleanup", e.target.checked)}
            />
            {inlineUiText("超过期限或数量后自动清理最旧备份")}
          </label>
        </div>
      </div>
      <div className="rounded-lg border p-4">
        <div className="font-medium">{inlineUiText("云端保留")}</div>
        <div className="mt-3 grid gap-3 md:grid-cols-2">
          <NumberField
            label={inlineUiText("最多保留云端套数")}
            value={settings.cloud?.retention_sets ?? 2}
            onChange={(value) => update("cloud", "retention_sets", value)}
          />
          <label className="flex items-end gap-2 pb-2 text-xs">
            <input
              type="checkbox"
              checked={settings.cloud?.enabled ?? true}
              onChange={(e) => update("cloud", "enabled", e.target.checked)}
            />
            {inlineUiText("启用云端镜像")}
          </label>
        </div>
      </div>
      <ActionButton
        type="button"
        onAction={onSave}
        resetKey={settings}
        pendingLabel={commonText("saving")}
        successLabel={actionText("saved")}
        errorLabel={actionText("saveFailed")}
      >
        <Save className="h-4 w-4" />
        {inlineUiText("保存备份设置")}
      </ActionButton>
    </section>
  );
}
