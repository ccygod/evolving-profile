"use client";

import { useEffect, useState } from "react";
import { useProductVersion } from "@/lib/product-version";
import { useKbPending } from "@/lib/use-kb-pending";
import { useHumanCheckup } from "@/lib/use-human-checkup";
import { checkupColor, CHECKUP_DOT_CLASS } from "@/lib/human-checkup";
import { useLocale, useTranslations } from "next-intl";
import { useBank } from "@/lib/bank-context";
import { bankRoute } from "@/lib/bank-url";
import {
  Search,
  Database,
  FileText,
  ChevronLeft,
  ChevronRight,
  Settings,
  GitBranch,
  Bot,
  ShieldCheck,
  BookOpen,
  FlaskConical,
  Scale,
  ToggleRight,
  BarChart3,
  ClipboardCheck,
} from "lucide-react";
import { cn } from "@/lib/utils";
import Link from "next/link";

import { inlineUiText } from "@/lib/inline-i18n";
type NavItem = "recall" | "data" | "documents" | "agent-memory" | "flow" | "quality" | "knowledge" | "profile" | "eval" | "evolution" | "switches" | "tool-usage" | "checkup";

interface SidebarProps {
  currentTab: NavItem;
  onTabChange: (tab: NavItem) => void;
}

export function Sidebar({ currentTab, onTabChange }: SidebarProps) {
  // 知识库待审提案：侧栏角标，每 60 秒自动刷新。
  const kbPending = useKbPending().data?.count ?? 0;
  // 人工体检待测条数与颜色：侧栏角标，每 60 秒自动刷新。
  const checkup = useHumanCheckup().data;
  const checkupCount = checkup?.count ?? 0;
  const checkupDot = checkupColor(checkup);
  const tCheckup = useTranslations("humanCheckup");
  const t = useTranslations("bank.sidebar");
  const tBank = useTranslations("bank");
  const locale = useLocale();
  const { currentBank } = useBank();
  const [isCollapsed, setIsCollapsed] = useState(false);
  const productVersion = useProductVersion();
  // 窄屏（< 1024px）默认收起侧栏，给正文留出宽度；用户手动展开后不再自动收起。
  useEffect(() => {
    if (typeof window !== "undefined" && window.innerWidth < 1024) setIsCollapsed(true);
  }, []);

  if (!currentBank) {
    return null;
  }

  const isZh = locale.startsWith("zh");
  const navGroups: Array<{
    title: string;
    items: Array<{ id: NavItem; label: string; icon: typeof Database }>;
  }> = [
    {
      title: isZh ? inlineUiText("记忆平面") : "Memory Planes",
      items: [
        { id: "data", label: t("memories"), icon: Database },
        { id: "agent-memory", label: t("agentMemory"), icon: Bot },
      ],
    },
    {
      // 知识平面与记忆平面并列：人工维护、Git 版本化的知识内容，不是观测工具。
      // 质量引擎已并入「链路」页的子标签。
      title: isZh ? inlineUiText("知识平面") : "Knowledge Plane",
      items: [
        { id: "knowledge", label: isZh ? inlineUiText("知识库") : "Knowledge Base", icon: BookOpen },
      ],
    },
    {
      title: isZh ? inlineUiText("检索与来源") : "Retrieval & Sources",
      items: [
        { id: "recall", label: t("recall"), icon: Search },
        { id: "documents", label: t("documents"), icon: FileText },
      ],
    },
    {
      title: isZh ? inlineUiText("可观测与治理") : "Observability & Ops",
      items: [
        { id: "checkup", label: tCheckup("navLabel"), icon: ClipboardCheck },
        { id: "flow", label: isZh ? inlineUiText("链路") : "Flow", icon: GitBranch },
        { id: "eval", label: isZh ? "评测" : "Evaluation", icon: FlaskConical },
        { id: "evolution", label: isZh ? "进化与约束" : "Evolution & Constraints", icon: Scale },
        { id: "switches", label: isZh ? "开关与机制" : "Switches & Mechanisms", icon: ToggleRight },
        { id: "tool-usage", label: isZh ? "工具用量" : "Tool usage", icon: BarChart3 },
        { id: "profile", label: tBank("bankConfiguration"), icon: Settings },
      ],
    },
  ];

  return (
    <aside
      className={cn(
        "bg-sidebar border-r border-sidebar-border flex flex-col transition-[width] duration-200 select-none shrink-0",
        isCollapsed ? "w-14 sm:w-16" : "w-56 sm:w-[232px]"
      )}
    >
      <nav className="flex-1 overflow-y-auto px-2.5 py-4 space-y-5">
        {navGroups.map((group) => (
          <div key={group.title}>
            {!isCollapsed && (
              <div className="px-2.5 pb-1.5 text-[11px] font-semibold uppercase tracking-wider text-muted-foreground/75">
                {group.title}
              </div>
            )}
            <ul className="space-y-0.5">
              {group.items.map((item) => {
                const Icon = item.icon;
                const isActive = currentTab === item.id;
                const href = bankRoute(currentBank, `?view=${item.id}`);

                return (
                  <li key={item.id}>
                    <Link
                      href={href}
                      onClick={(e) => {
                        if (e.button === 0 && !e.ctrlKey && !e.metaKey) {
                          e.preventDefault();
                          onTabChange(item.id);
                        }
                      }}
                      className={cn(
                        "group relative w-full flex items-center gap-2.5 px-2.5 py-2 rounded-lg text-[13.5px] font-medium transition-all",
                        isActive
                          ? "bg-card text-foreground shadow-xs ring-1 ring-border/80 dark:bg-sky-500/12 dark:text-sky-300 dark:ring-sky-400/30"
                          : "text-sidebar-foreground hover:bg-sidebar-accent/70 hover:text-foreground",
                        isCollapsed && "justify-center px-0"
                      )}
                      title={isCollapsed ? item.label : undefined}
                      aria-label={isCollapsed ? item.label : undefined}
                      aria-current={isActive ? "page" : undefined}
                      data-guide={`nav-${item.id}`}
                    >
                      {isActive && !isCollapsed && (
                        <span className="absolute left-0 top-1.5 bottom-1.5 w-[3px] rounded-r-full bg-primary dark:bg-sky-400" />
                      )}
                      <Icon
                        className={cn(
                          "w-4 h-4 flex-shrink-0 transition-colors",
                          isActive
                            ? "text-foreground dark:text-sky-300"
                            : "text-muted-foreground group-hover:text-foreground"
                        )}
                      />
                      {!isCollapsed && <span className="truncate">{item.label}</span>}
                      {item.id === "knowledge" && kbPending > 0 && (
                        <span
                          className={cn("rounded-full bg-red-500 text-[10px] font-semibold text-white", isCollapsed ? "absolute right-1 top-1 h-2 w-2" : "ml-auto grid h-[18px] min-w-[18px] place-items-center px-1")}
                          title={isZh ? `${kbPending} 条提案待处理` : `${kbPending} pending proposals`}
                          data-testid="kb-pending-badge"
                        >{isCollapsed ? "" : kbPending}</span>
                      )}
                      {item.id === "checkup" && checkupDot && (
                        <span
                          className={cn("rounded-full text-[10px] font-semibold text-white", CHECKUP_DOT_CLASS[checkupDot],
                            isCollapsed || checkupCount === 0 ? "absolute right-1 top-1 h-2 w-2" : "ml-auto grid h-[18px] min-w-[18px] place-items-center px-1")}
                          title={tCheckup("navBadge", { count: checkupCount })}
                          data-testid="checkup-badge"
                          data-color={checkupDot}
                        >{isCollapsed || checkupCount === 0 ? "" : checkupCount}</span>
                      )}
                    </Link>
                  </li>
                );
              })}
            </ul>
          </div>
        ))}
      </nav>

      {/* Footer status + collapse */}
      <div className="p-2.5 border-t border-sidebar-border space-y-1.5">
        {!isCollapsed && (
          <div className="flex items-center justify-between rounded-lg bg-card/70 dark:bg-card/40 border border-border/60 px-2.5 py-1.5 text-[11px] text-muted-foreground">
            <span className="inline-flex items-center gap-1.5 font-medium text-foreground/85">
              <ShieldCheck className="w-3.5 h-3.5 text-emerald-500" />
              {productVersion ? `EP ${productVersion}` : "EP"}
            </span>
            <span className="font-mono text-[10px] opacity-75">local-first</span>
          </div>
        )}
        <button
          onClick={() => setIsCollapsed(!isCollapsed)}
          className={cn(
            "w-full flex items-center gap-2.5 px-2.5 py-1.5 rounded-lg text-xs font-medium text-muted-foreground hover:bg-sidebar-accent/70 hover:text-foreground transition-colors",
            isCollapsed && "justify-center px-0"
          )}
          title={isCollapsed ? t("expandSidebar") : t("collapseSidebar")}
        >
          {isCollapsed ? (
            <ChevronRight className="w-4 h-4" />
          ) : (
            <>
              <ChevronLeft className="w-4 h-4" />
              <span>{t("collapse")}</span>
            </>
          )}
        </button>
      </div>
    </aside>
  );
}
