"use client";

import { useState } from "react";
import { useTranslations } from "next-intl";
import { toast } from "sonner";
import { ClipboardCopy, ChevronDown, ChevronRight } from "lucide-react";
import { useEp7 } from "@/lib/use-ep7";
import { Badge, Empty, Gate, PageHeader, Section, Stat, TABLE_CLASS, type Tone } from "@/components/ep7-ui";
import { answerText, checkupColor, CHECKUP_DOT_CLASS, frequencyKey, sortCheckupItems, statusKey, type CheckupColor, type CheckupItem, type CheckupRule, type CheckupView } from "@/lib/human-checkup";
import { formatDateTime } from "@/lib/ui-text";
import { cn } from "@/lib/utils";

const COLOR_TONE: Record<CheckupColor, Tone> = { green: "ok", orange: "warn", red: "bad" };
const CATEGORY_TONE: Record<string, Tone> = { uncertain: "warn", user_only: "info", high_impact: "warn", incident: "bad", calibration: "ok", delayed: "info", consistency: "ok" };

function copyText(text: string, ok: string, failed: string) {
  try {
    void navigator.clipboard.writeText(text).then(() => toast.success(ok), () => toast.error(failed));
  } catch {
    toast.error(failed);
  }
}

function CopyButton({ text, label, testId, primary }: { text: string; label: string; testId?: string; primary?: boolean }) {
  const t = useTranslations("humanCheckup");
  return <button type="button" data-testid={testId} onClick={() => copyText(text, t("copied"), t("copyFailed"))}
    className={cn("inline-flex shrink-0 items-center gap-1.5 rounded-lg border px-3 py-1.5 text-xs font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
      primary ? "border-primary bg-primary text-primary-foreground hover:opacity-90" : "border-border bg-card hover:bg-accent")}>
    <ClipboardCopy className="h-3.5 w-3.5" />{label}
  </button>;
}

function Questions({ item, showAnswers }: { item: CheckupItem; showAnswers?: boolean }) {
  const t = useTranslations("humanCheckup");
  return <ol className="space-y-3">{item.questions.map((question, index) => <li key={question.qid} className="text-sm">
    <div className="text-xs font-medium text-muted-foreground">{t("questionNo", { n: index + 1 })} · {t(`type.${question.type}`)}</div>
    <div className="mt-1 whitespace-pre-wrap leading-relaxed">{question.text ?? "—"}</div>
    <ul className="mt-1 space-y-0.5 text-xs text-muted-foreground">{question.options.map((option) => <li key={option.key}>{option.key}. {option.text ?? "—"}</li>)}</ul>
    {showAnswers && <div className="mt-1.5 text-xs"><span className="font-medium">{t("answerLabel")}：</span>{answerText(question, item.answers?.[question.qid]) ?? "—"}
      {item.answers?.[question.qid]?.note && <span className="text-muted-foreground"> · {t("noteLabel")}：{item.answers[question.qid].note}</span>}</div>}
  </li>)}</ol>;
}

export function CheckupItemRow({ item }: { item: CheckupItem }) {
  const t = useTranslations("humanCheckup");
  const [open, setOpen] = useState(false);
  return <li className="rounded-lg border border-border/70 p-3" data-testid="checkup-item">
    <div className="flex flex-wrap items-start justify-between gap-3">
      <div className="min-w-0 flex-1">
        <div className="flex flex-wrap items-center gap-1.5">
          <Badge tone={CATEGORY_TONE[item.category] ?? "info"}>{t(`category.${item.category}`)}</Badge>
          <Badge>{t(`status.${statusKey(item.status)}`)}</Badge>
          {item.priority >= 3 && <Badge tone="bad">{t("priorityHigh")}</Badge>}
          <span className="text-xs text-muted-foreground">{t("waitDays", { days: item.wait_days ?? 0 })} · {t("questions", { count: item.questions.length })}</span>
        </div>
        <div className="mt-1.5 text-sm font-medium">{item.reason}</div>
        <div className="mt-0.5 font-mono text-[11px] text-muted-foreground">{item.id}</div>
      </div>
      {item.prompt && <CopyButton text={item.prompt} label={t("copy")} testId="checkup-copy-one" />}
    </div>
    <button type="button" onClick={() => setOpen(!open)} className="mt-2 inline-flex items-center gap-1 text-xs text-muted-foreground hover:text-foreground">
      {open ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}{open ? t("hideQuestions") : t("showQuestions")}
    </button>
    {open && <div className="mt-2 border-t border-border/60 pt-2"><Questions item={item} /></div>}
  </li>;
}

export function CheckupHistoryRow({ item }: { item: CheckupItem }) {
  const t = useTranslations("humanCheckup");
  const [open, setOpen] = useState(false);
  return <>
    <tr className="cursor-pointer align-top hover:bg-accent/40" onClick={() => setOpen(!open)} data-testid="checkup-history-row">
      <td className="py-2 whitespace-nowrap text-xs">{formatDateTime(item.finished_at ?? item.completed_at ?? item.created_at)}</td>
      <td><Badge tone={item.status === "done" ? "ok" : undefined}>{t(`status.${statusKey(item.status)}`)}</Badge></td>
      <td className="text-xs">{t(`category.${item.category}`)}</td>
      <td className="text-sm">{item.reason}</td>
      <td className="text-xs text-muted-foreground">{open ? t("hideDetail") : t("showDetail")}</td>
    </tr>
    {open && <tr><td colSpan={5} className="pb-3">
      <div className="space-y-3 rounded-lg bg-muted/40 p-3" data-testid="checkup-history-detail">
        <Questions item={item} showAnswers={item.status === "done"} />
        {item.comment && <div className="text-xs"><span className="font-medium">{t("commentLabel")}：</span>{item.comment}</div>}
        {!!item.live?.length && <div className="text-xs"><span className="font-medium">{t("liveLabel")}：</span>{item.live.map((row, index) => <div key={index}>{row.question} → {row.answer}</div>)}</div>}
        {!!item.followups?.length && <div className="text-xs"><span className="font-medium">{t("followupsLabel")}：</span>{item.followups.map((row) => <div key={`${row.qid}-${row.type}`}>{row.qid} · {row.why} · {row.status}</div>)}</div>}
        {item.summary && <div className="text-xs"><span className="font-medium">{t("summaryLabel")}：</span>{item.summary}</div>}
        {item.system_note && <div className="text-xs"><span className="font-medium">{t("systemNoteLabel")}：</span>{item.system_note}</div>}
        <div className="text-[11px] text-muted-foreground">{t("createdAt")}：{formatDateTime(item.created_at)}{item.submitted_by ? ` · ${t("submittedBy")}：${item.submitted_by}` : ""} · {item.id}</div>
      </div>
    </td></tr>}
  </>;
}

export function CheckupBody({ data }: { data: CheckupView }) {
  const t = useTranslations("humanCheckup");
  if (data.enabled === false) return <Empty>{t("disabled")}</Empty>;
  const color = checkupColor(data) ?? "green";
  const items = sortCheckupItems(data.items ?? []);
  const history = data.history ?? [];
  return <div className="space-y-5">
    <div className="grid grid-cols-2 gap-3 md:grid-cols-4" data-guide="checkup-status">
      <Stat label={t("statCount")} value={data.count} tone={COLOR_TONE[color]}
        hint={<span className="inline-flex items-center gap-1.5"><span className={cn("h-2 w-2 rounded-full", CHECKUP_DOT_CLASS[color])} />{t(`color.${color}`)}</span>} />
      <Stat label={t("statOldest")} value={data.count ? t("days", { days: data.oldest_wait_days ?? 0 }) : "—"} />
      <Stat label={t("statWeek")} value={t("weekValue", { items: data.week_used ?? 0, itemCap: data.weekly_cap ?? 0, questions: data.week_questions ?? 0, questionCap: data.weekly_question_cap ?? 0 })} hint={t("weekHint")} />
      <Stat label={t("statHistory")} value={history.length} />
    </div>
    <p className="text-xs leading-relaxed text-muted-foreground">{t("colorRule")}</p>
    <Section guide="checkup-list" id="checkup-list" title={t("listTitle")} hint={t("listHint")}
      actions={data.prompt_all ? <CopyButton text={data.prompt_all} label={t("copyAll")} testId="checkup-copy-all" primary /> : undefined}>
      {!!data.claim?.left_items && <p className="mb-2 text-xs text-muted-foreground" data-testid="checkup-claim-left">{t("claimLeft", { cap: data.max_questions_per_claim ?? 10, questions: data.claim.questions, left: data.claim.left_items, leftQuestions: data.claim.left_questions })}</p>}
      {items.length ? <ul className="space-y-2">{items.map((item) => <CheckupItemRow key={item.id} item={item} />)}</ul> : <Empty>{t("empty")}</Empty>}
    </Section>
    <Section guide="checkup-history" id="checkup-history" title={t("historyTitle")} hint={t("historyHint")}>
      {history.length ? <div className="overflow-x-auto"><table className={cn(TABLE_CLASS, "min-w-[640px]")}>
        <thead><tr><th>{t("finishedAt")}</th><th>{t("statusLabel")}</th><th>{t("categoryLabel")}</th><th>{t("reasonLabel")}</th><th /></tr></thead>
        <tbody>{history.map((item) => <CheckupHistoryRow key={`${item.id}-${item.status}`} item={item} />)}</tbody>
      </table></div> : <Empty>{t("historyEmpty")}</Empty>}
    </Section>
    <Section guide="checkup-rules" id="checkup-rules" title={t("rulesTitle")} hint={t("rulesHint")}>
      {data.rules?.length ? <div className="overflow-x-auto"><table className={cn(TABLE_CLASS, "min-w-[880px]")}>
        <thead><tr><th>{t("categoryLabel")}</th><th>{t("ruleWhen")}</th><th>{t("ruleFrequency")}</th><th>{t("ruleExit")}</th><th /></tr></thead>
        <tbody>{data.rules.map((rule) => <tr key={rule.id} className="align-top" data-testid="checkup-rule">
          <td className="py-2 text-xs whitespace-nowrap">{t(`category.${rule.category}`)}</td>
          <td className="text-xs leading-relaxed">{rule.when}{rule.expire_days ? <div className="mt-0.5 text-[11px] text-muted-foreground">{t("ruleExpire", { days: rule.expire_days })}</div> : null}</td>
          <td className="text-xs whitespace-nowrap"><RuleFrequency rule={rule} enabled={data.frequency_enabled !== false} /></td>
          <td className="text-xs leading-relaxed text-muted-foreground">{rule.exit}</td>
          <td>{rule.enabled ? null : <Badge>{t("ruleOff")}</Badge>}</td>
        </tr>)}</tbody>
      </table></div> : <Empty>{t("rulesEmpty")}</Empty>}
    </Section>
  </div>;
}

function RuleFrequency({ rule, enabled }: { rule: CheckupRule; enabled: boolean }) {
  const t = useTranslations("humanCheckup");
  if (!enabled) return <span className="text-muted-foreground">{t("freqOff")}</span>;
  const freq = rule.frequency;
  const { key, pct } = frequencyKey(freq?.ratio);
  return <div data-testid="checkup-rule-frequency">
    <Badge tone={key === "all" ? undefined : "ok"}>{t(`freq.${key}`, { pct: pct ?? 0 })}</Badge>
    {freq?.can_step_down !== false && freq ? <div className="mt-0.5 text-[11px] text-muted-foreground">{t("freqStreak", { streak: freq.streak, step: freq.step })}</div> : null}
  </div>;
}

export function HumanCheckupView() {
  const t = useTranslations("humanCheckup");
  const state = useEp7<CheckupView>("checkup");
  return <div className="space-y-5">
    <PageHeader kicker="Human checkup" title={t("title")} intro={t("intro")} onReload={() => void state.reload()} loading={state.loading} />
    <Gate state={state}>{(data) => <CheckupBody data={data} />}</Gate>
  </div>;
}
