"use client";

import { useEffect, useState } from "react";
import { inlineUiText } from "@/lib/inline-i18n";
import { IDLE_CHOICES, type LocalModelId, type LocalModelSettings } from "@/lib/local-models";

type Payload = { settings: LocalModelSettings; memory_mb?: { api?: number | null; worker?: number | null } };

const gb = (mb?: number | null) => (mb == null ? "—" : `${(mb / 1024).toFixed(1)} GB`);

/** Which models run on this Mac, what each costs in memory, and a switch for the optional ones. */
export function LocalModelsCard() {
  const [data, setData] = useState<Payload | null>(null);
  const [draft, setDraft] = useState<LocalModelSettings | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    let active = true;
    fetch("/api/evolving-profile/local-models", { cache: "no-store" })
      .then(async (response) => (response.ok ? response.json() : Promise.reject(new Error("unreadable"))))
      .then((payload: Payload) => {
        if (!active) return;
        setData(payload);
        setDraft(payload.settings);
      })
      .catch(() => active && setMessage(inlineUiText("本地模型状态读取失败")));
    return () => {
      active = false;
    };
  }, []);

  const save = async () => {
    if (!draft) return;
    setSaving(true);
    setMessage(inlineUiText("正在保存并重启检索服务，约需一分钟"));
    try {
      const response = await fetch("/api/evolving-profile/local-models", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify(draft),
      });
      const body = await response.json();
      if (!response.ok) throw new Error(body.error);
      setData((previous) => ({ ...previous, ...body }));
      setDraft(body.settings);
      setMessage(
        body.applied ? inlineUiText("已保存并生效") : inlineUiText("已保存，但服务重启未确认，请查看运行状态")
      );
    } catch {
      setMessage(inlineUiText("保存失败，原设置未变"));
    } finally {
      setSaving(false);
    }
  };

  const rows: { id: LocalModelId | "e5"; name: string; role: string; memory: string; effect: string }[] = [
    {
      id: "e5",
      name: "multilingual-e5-small",
      role: inlineUiText("基础检索"),
      memory: "0.2 GB",
      effect: inlineUiText("必需。全部记忆的向量都用它生成，换模型要重算整个记忆库"),
    },
    {
      id: "gemma",
      name: "EmbeddingGemma-300M",
      role: inlineUiText("补充检索"),
      memory: "0.5 GB",
      effect: inlineUiText("180 道测试题里，正确来源进前 10 名的从 134 道增加到 144 道"),
    },
    {
      id: "qwen3",
      name: "Qwen3-Embedding-0.6B",
      role: inlineUiText("补充检索"),
      memory: "1.0 GB",
      effect: inlineUiText("180 道测试题里，正确来源进前 5 名的从 124 道增加到 132 道。占内存最多，要省内存先关它"),
    },
    {
      id: "rerank",
      name: "bge-reranker-v2-m3",
      role: inlineUiText("前 10 条重新排序"),
      memory: "0.8 GB",
      effect: inlineUiText("只改变前 10 条的先后，但作用最大：323 道测试题里，正确来源排第一的从 112 道增加到 151 道"),
    },
  ];
  const dirty = Boolean(draft && data && JSON.stringify(draft) !== JSON.stringify(data.settings));

  return (
    <div className="rounded-lg border p-4" data-guide="local-models">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <div className="font-medium">{inlineUiText("本地模型与内存")}</div>
        <div className="text-xs text-muted-foreground">
          {inlineUiText("当前占用")}：{inlineUiText("检索服务")} {gb(data?.memory_mb?.api)} ·{" "}
          {inlineUiText("后台整理")} {gb(data?.memory_mb?.worker)}
        </div>
      </div>
      <div className="mt-3 divide-y rounded border">
        {rows.map((row) => (
          <label key={row.id} className="flex items-start gap-3 px-3 py-2 text-xs">
            <input
              type="checkbox"
              className="mt-0.5"
              aria-label={row.name}
              checked={row.id === "e5" ? true : Boolean(draft?.[row.id])}
              disabled={row.id === "e5" || !draft || saving}
              onChange={(event) =>
                row.id !== "e5" && draft && setDraft({ ...draft, [row.id]: event.target.checked })
              }
            />
            <span className="min-w-0 flex-1">
              <span className="font-mono">{row.name}</span>
              <span className="text-muted-foreground"> · {row.role}</span>
              <span className="mt-0.5 block text-muted-foreground">{row.effect}</span>
            </span>
            <span className="shrink-0 tabular-nums">{row.memory}</span>
          </label>
        ))}
      </div>
      <div className="mt-3 flex flex-wrap items-center gap-3 text-xs">
        <label className="flex items-center gap-2">
          {inlineUiText("补充检索和重排模型闲置多久后释放内存")}
          <select
            className="h-8 rounded border bg-background px-2"
            value={draft?.idle_minutes ?? 0}
            disabled={!draft || !(draft.gemma || draft.qwen3 || draft.rerank) || saving}
            onChange={(event) => draft && setDraft({ ...draft, idle_minutes: Number(event.target.value) })}
          >
            {[...new Set([...IDLE_CHOICES, draft?.idle_minutes ?? 0])].sort((a, b) => a - b).map((minutes) => (
              <option key={minutes} value={minutes}>
                {minutes === 0 ? inlineUiText("一直保留") : `${minutes} ${inlineUiText("分钟")}`}
              </option>
            ))}
          </select>
        </label>
        <button
          type="button"
          className="rounded border px-3 py-1.5 disabled:opacity-50"
          disabled={!dirty || saving}
          onClick={save}
        >
          {inlineUiText("保存本地模型设置")}
        </button>
        {message && <span role="status">{message}</span>}
      </div>
    </div>
  );
}
