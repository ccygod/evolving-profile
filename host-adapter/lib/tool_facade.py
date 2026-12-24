"""EP 7.0 T3 四入口：ep_find（找）、ep_read（读原文）、ep_status（看现状）、ep_write（写）。

内部不走 MCP 往返：调用方（MCP 适配器、命令行、评测）传入 ``backend``——旧工具名 -> 实现函数，
函数收旧工具的参数字典、返回解析后的结果字典（不是 MCP content 包）。所以旧工具能做到的查询，
新入口都能用对应参数做到：本模块只负责"选哪几个旧实现、怎么拼参数、怎么把结果归一成统一结构"。

统一返回（四个入口一样）：
  outcome   hit 命中 / partial 部分（有结果但都低置信，或计划内某一路失败）/ none 无
  items[]   n 本次序号、id 稳定编号（可直接交给 ep_read）、kind 类型、via 来自哪个旧实现、
            confidence 置信度、source_tier 来源等级、time、lifecycle 生命周期标注、title、preview
  coverage  查了哪几类、各返回多少、是否截断、是否查全、哪一路失败
  next      下一步建议：翻页游标或该读哪个 id
  check_id  原样带回
"""
from __future__ import annotations

import base64
import datetime as _dt
import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as _FutureTimeout
from typing import Any, Callable

from lib import ep_time, tool_router
from .quiet_failures import note as _note_quiet

SCHEMA = "ep.facade.v1"
ENTRY_NAMES = ("ep_find", "ep_read", "ep_status", "ep_write")
DEFAULT_PREVIEW_CHARS = 1200  # 与召回 annotate 档的逐条预览上限一致，避免二次截断
MAX_IDS = 20
Backend = dict[str, Callable[[dict], dict]]
_CONF_RANK = {"high": 0, "medium": 1, None: 2, "low": 3}
_UUID = re.compile(r"^[0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12}$")

# ---------------------------------------------------------------- 第二轮开关（机制登记 facade_channel_hygiene）
# 取代链与时点（默认开）：各通道默认不返回已被取代的记录；问"之前是多少/什么时候改的"或显式 include_superseded
# 时旧值单独放进 history[] 并指向取代它的记录；带 as_of 时不能按时点检索的通道按时间后过滤；纪要类标"概括性来源"。
LIFECYCLE_ENV = "EVOLVING_PROFILE_FACADE_LIFECYCLE"
# 跨通道去重与宿主紧凑行（默认开）：同一来源经不同通道只留一条；发给宿主时公共字段提到包头、文档 id 换短别名。
COMPACT_ENV = "EVOLVING_PROFILE_FACADE_COMPACT"
# 通道时限（秒，0=不限）：主通道（计划里第一类）默认不限，其余通道默认 4 秒，超时的通道标 timeout、整体 partial。
TIMEOUT_ENV = "EVOLVING_PROFILE_FACADE_CHANNEL_TIMEOUTS"
DEFAULT_TIMEOUTS = {"primary": 0.0, "aux": 4.0}
AUX_PREVIEW_CHARS = 600  # 紧凑模式下非主通道（纪要、过程、偏好、知识库）的预览上限，按问题挑关键句
# 能按时点原生检索的通道（as_of 直接传给 API）；其余通道带 as_of 时按条目时间后过滤
_NATIVE_AS_OF = frozenset({"user_recall", "user_research", "read_research"})
# 问历史值的说法：这类查询才连被取代的旧值一起取回（放进 history[]，不与现行值并列）
_HISTORY_INTENT = re.compile(
    r"之前(?:是|为|定的|用的|的值)|以前(?:是|为|用的)|原来(?:是|为|定的|用的)|原先|改(?:之前|以前)|"
    r"什么时候(?:改|换|调|变)|何时(?:改|换|调|变)|变更(?:过程|记录|历史)|变化过程|演变|历史(?:值|版本|变化)|"
    r"旧值|旧版|曾经(?:是|定|用)|最初|起初|一开始(?:是|定)")
SUMMARY_NOTE = "概括性来源（会话纪要/工作台账），可能过时，本身不带取代信息；具体数值、日期以一手记录为准"
LITERAL_NOTE = "原文字面片段，没有取代信息；是否仍有效看同一事实的一手记录"


def _switch(env_name: str, env=None) -> bool:
    value = str((os.environ if env is None else env).get(env_name, "1")).strip().casefold()
    return value not in {"0", "false", "off", "no"}


def channel_timeouts(env=None) -> dict:
    """"primary=0,aux=4" 或 JSON {"primary":0,"aux":4,"process":3}（按类覆盖）。"""
    raw = str((os.environ if env is None else env).get(TIMEOUT_ENV) or "").strip()
    out = dict(DEFAULT_TIMEOUTS)
    if not raw:
        return out
    try:
        pairs = json.loads(raw).items() if raw.startswith("{") else (p.split("=", 1) for p in raw.split(",") if "=" in p)
        for key, value in pairs:
            out[str(key).strip()] = max(0.0, float(value))
    except (ValueError, TypeError, AttributeError):
        return dict(DEFAULT_TIMEOUTS)
    return out


def history_intent(query: str) -> bool:
    return bool(_HISTORY_INTENT.search(str(query or "")))


def _parse_when(value):
    """ISO 时间/日期 -> 带时区的时间；只有日期按北京时间当天结束算。"""
    text = str(value or "").strip()
    if not text or not re.match(r"\d{4}-\d{2}-\d{2}", text):
        return None
    if len(text) == 10:
        text += "T23:59:59+08:00"
    try:
        when = _dt.datetime.fromisoformat(text.replace("Z", "+00:00").replace(" ", "T", 1))
    except ValueError:
        try:
            when = _dt.datetime.fromisoformat(text[:10] + "T23:59:59+08:00")
        except ValueError:
            return None
    return when if when.tzinfo else when.replace(tzinfo=_dt.timezone(_dt.timedelta(hours=8)))


class FacadeArgumentError(ValueError):
    """调用契约错误：错误信息带一个正确示例；适配器按 -32602 / caller_contract 返回。"""

    def __init__(self, field: str, expected: str, example: str = ""):
        self.field, self.expected, self.example = field, expected, example
        super().__init__(f"{field} must be {expected}" + (f"; e.g. {example}" if example else ""))


# ---------------------------------------------------------------- 参数校验与归一

def _text(value, field, *, allow_empty=True) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise FacadeArgumentError(field, "a string")
    if not allow_empty and not value.strip():
        raise FacadeArgumentError(field, "a non-empty string")
    return value


def _int(value, field, lo, hi, default=None):
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        if isinstance(value, str) and value.strip().isdigit():
            value = int(value.strip())
        else:
            raise FacadeArgumentError(field, f"an integer {lo}..{hi}")
    if not lo <= value <= hi:
        raise FacadeArgumentError(field, f"an integer {lo}..{hi}")
    return value


def _bool(value, field):
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in {"true", "false"}:
        return value.strip().lower() == "true"
    raise FacadeArgumentError(field, "a boolean")


def _time_range(value):
    """{"start":"2026-11-01","end":"2026-11-30"} 或 "2026-11-01..2026-11-30"。"""
    if value in (None, "", {}):
        return None
    if isinstance(value, str):
        parts = [p.strip() for p in re.split(r"\.\.|~|～|/|至|到", value) if p.strip()]
        if len(parts) != 2:
            raise FacadeArgumentError("time_range", 'an object {"start","end"} or "START..END"', '"2026-11-01..2026-11-30"')
        value = {"start": parts[0], "end": parts[1]}
    if not isinstance(value, dict) or not (value.get("start") or value.get("end")):
        raise FacadeArgumentError("time_range", 'an object {"start","end"}', '{"start":"2026-11-01","end":"2026-11-30"}')
    return {"start": str(value.get("start") or value.get("end")), "end": str(value.get("end") or value.get("start"))}


def coerce_task(task, query: str = "") -> dict:
    """偏好入口的 task：字符串按 objective 收下（T1 里 22 次失败就是 task 传成了字符串）。"""
    if task is None or task == "":
        text = str(query or "").strip()
        return {"objective": text, "current_user_message": text} if text else {}
    if isinstance(task, str):
        return {"objective": task, "current_user_message": task}
    if not isinstance(task, dict):
        raise FacadeArgumentError("task", 'an object or a string', '{"objective":"当前任务"}')
    return dict(task)


def _options(args) -> dict:
    value = args.get("options")
    if value is None:
        return {}
    if not isinstance(value, dict) or any(not isinstance(v, dict) for v in value.values()):
        raise FacadeArgumentError("options", "an object keyed by kind, each an object of legacy parameters",
                                  '{"fact":{"budget":"mid"},"kb":{"mounts":["main"]}}')
    return value


def _check_args(args, allowed: set[str], entry: str) -> dict:
    if args is None:
        return {}
    if not isinstance(args, dict):
        raise FacadeArgumentError("arguments", "an object")
    unknown = sorted(set(args) - allowed)
    if unknown:
        raise FacadeArgumentError(", ".join(unknown), f"not a parameter of {entry} (accepted: {', '.join(sorted(allowed))})")
    return args


FIND_PARAMS = {"query", "kinds", "scope", "exhaustive", "time_range", "as_of", "include_superseded", "limit",
               "cursor", "terms", "mode", "task", "facets", "options", "preview_chars", "check_id"}
READ_PARAMS = {"id", "ids", "section", "cursor", "options", "check_id"}
STATUS_PARAMS = {"topic", "query", "task", "runtime_event", "options", "check_id"}
WRITE_PARAMS = {"target", "kind", "payload", "check_id"}


# ---------------------------------------------------------------- 结果归一

def _conf(row: dict) -> str | None:
    if row.get("confidence") in ("high", "medium", "low"):
        return row["confidence"]
    level = row.get("relevance_level")
    if level:
        return {"strong": "high", "high": "high", "medium": "medium"}.get(str(level), "low")
    return None


def _preview(text, limit: int) -> str:
    text = str(text or "")
    return text if len(text) <= limit else text[:limit] + "…"


def _lifecycle_of(row: dict):
    if row.get("lifecycle"):
        return row["lifecycle"]
    notes = []
    if row.get("superseded_by"):
        notes.append("superseded")
    for key in ("state", "status", "drift_status", "verification_state"):
        value = row.get(key)
        if value and value not in ("valid", "current", "ok", "observed", "found"):
            notes.append(f"{key}={value}")
    return notes or None


def _item(kind: str, via: str, rid, *, preview_chars: int, text="", title=None, confidence=None,
          source_tier=None, time=None, lifecycle=None, type_=None, extra: dict | None = None) -> dict:
    out = {"id": str(rid) if rid is not None else None, "kind": kind, "via": via}
    for key, value in (("type", type_), ("title", title), ("confidence", confidence), ("source_tier", source_tier),
                       ("time", time), ("lifecycle", lifecycle)):
        if value not in (None, "", [], {}):
            out[key] = value
    if text:
        out["preview"] = _preview(text, preview_chars)
    if extra:
        out.update({k: v for k, v in extra.items() if v not in (None, "", [], {})})
    return out


def _meta(row: dict) -> dict:
    return row.get("metadata") if isinstance(row.get("metadata"), dict) else {}


_COMPACT_ROW_DAY = re.compile(r"^#\d+ (\d{4}-\d{2}-\d{2}) ")


def _compact_row_day(text) -> str | None:
    """盘点对账的紧凑行（"#编号 日期 首句"）不单列时间字段，日期从正文开头取回。"""
    match = _COMPACT_ROW_DAY.match(str(text or ""))
    return match.group(1) if match else None


def _memory_items(value: dict, via: str, pc: int) -> list[dict]:
    rows = []
    for m in value.get("memories") or []:
        if not isinstance(m, dict) or not m.get("id"):
            continue
        if m["id"] == "entity-rollup":  # 盘点对账的实体名清单：整段给（已按字符预算截过），不是可回读的单条记忆
            rows.append(_item("fact", via, m["id"], preview_chars=max(pc, len(str(m.get("text") or ""))),
                              text=m.get("text"), confidence="low", extra={"role": "navigation_only"}))
            continue
        rows.append(_item("fact", via, m["id"], preview_chars=pc, text=m.get("text"), confidence=_conf(m),
                          source_tier=m.get("source_authority"), type_=m.get("type") or m.get("fact_type"),
                          time=m.get("mentioned_at") or m.get("time") or m.get("occurred_start") or _compact_row_day(m.get("text")),
                          lifecycle=_lifecycle_of(m),
                          extra={"document_id": m.get("document_id"), "chunk_id": m.get("chunk_id"),
                                 "source_memory_ids": m.get("source_memory_ids"),
                                 "superseded_by": m.get("superseded_by") or _meta(m).get("ep_superseded_by"),
                                 "superseded_at": _meta(m).get("ep_superseded_at") if (m.get("superseded_by") or _meta(m).get("ep_superseded_by")) else None}))
    for nav in value.get("source_navigation") or []:
        if isinstance(nav, dict) and nav.get("memory_id"):
            rows.append(_item("fact", via, nav["memory_id"], preview_chars=pc, text=nav.get("title") or nav.get("subject"),
                              confidence="low", extra={"role": "locator", "document_id": nav.get("document_id")}))
    return rows


def normalize(tool: str, value: dict, *, preview_chars: int = DEFAULT_PREVIEW_CHARS) -> list[dict]:
    """把一个旧工具的结果拆成统一的 items。"""
    pc = preview_chars
    if not isinstance(value, dict):
        return []
    if tool in ("user_recall", "user_research", "read_research"):
        return _memory_items(value, tool, pc)
    if tool == "find_sources":
        out = []
        for s in value.get("items") or value.get("spans") or []:
            if not isinstance(s, dict):
                continue
            rid = s.get("anchor_memory_id") or ("chunk:" + str(s.get("chunk_id")) if s.get("chunk_id") else None)
            out.append(_item("fact", tool, rid, preview_chars=pc, text=s.get("text"),
                             extra={"role": "literal_span", "document_id": s.get("document_id"),
                                    "span": [s.get("span_start"), s.get("span_end")], "format_role": s.get("format_role")}))
        return out
    if tool == "ep_exhaustive_search":
        out = []
        for m in (value.get("memory_units") or {}).get("items") or []:
            out.append(_item("fact", tool, m.get("id"), preview_chars=pc, text=m.get("text"), type_=m.get("fact_type"),
                             time=m.get("occurred_at") or m.get("mentioned_at"),
                             extra={"document_id": m.get("document_id"), "role": "memory_unit"}))
        for w in (value.get("work_ledger") or {}).get("items") or []:
            sid = w.get("session_id")
            out.append(_item("scenario", tool, "session:" + str(sid) if sid else None, preview_chars=pc,
                             text=w.get("summary_preview") or w.get("user_request"), title=w.get("user_request"),
                             time=w.get("started_at"), lifecycle=_lifecycle_of(w),
                             extra={"role": "work_ledger", "project_key": w.get("project_key"), "host": w.get("host")}))
        for s in (value.get("summaries") or {}).get("items") or []:
            sessions = s.get("sessions") or []
            rid = ("session:" + str(sessions[0])) if len(sessions) == 1 else s.get("key") or s.get("path")
            out.append(_item("scenario", tool, rid, preview_chars=pc, text=s.get("text") or s.get("summary"),
                             title=s.get("key"), time=s.get("period_start"),
                             extra={"role": "summary", "level": s.get("level"), "sessions": sessions[:20]}))
        for a in (value.get("artifacts") or {}).get("items") or []:
            out.append(_item("fact", tool, "file:" + str(a.get("file_path") or a.get("file_name")), preview_chars=pc,
                             text=a.get("snippet"), title=a.get("file_name"), time=a.get("mentioned_at"),
                             extra={"role": "artifact", "project_key": a.get("project_key")}))
        return out
    if tool in ("user_preference", "read_preference"):
        guidance = value.get("guidance_view") if isinstance(value.get("guidance_view"), dict) else value
        out, seen = [], set()
        for key in ("included", "stable_profile", "model_sections", "guidance_items", "entries"):
            for row in guidance.get(key) or []:
                if not isinstance(row, dict):
                    continue
                uid = row.get("id") or row.get("unit_id") or row.get("section_id")
                if not uid or uid in seen:
                    continue
                seen.add(uid)
                out.append(_item("preference", tool, "pref:" + str(uid), preview_chars=pc,
                                 text=row.get("text") or row.get("content") or row.get("statement"),
                                 title=row.get("model_title") or row.get("primary_category"),
                                 time=row.get("updated_at") or row.get("published_at"), lifecycle=_lifecycle_of(row),
                                 extra={"applies_when": row.get("applies_when"), "exceptions": row.get("exceptions"),
                                        "revision": row.get("revision"), "role": key}))
        for row in guidance.get("deferred") or []:
            if isinstance(row, dict) and row.get("id") and row["id"] not in seen:
                out.append(_item("preference", tool, "pref:" + str(row["id"]), preview_chars=pc, text=row.get("text"),
                                 confidence="low", extra={"role": "deferred"}))
        return out
    if tool in ("agent_recall", "agent_research"):
        rows = [_item("process", tool, r.get("process_memory_id"), preview_chars=pc, text=r.get("text") or r.get("summary"),
                      confidence=_conf(r), type_=r.get("kind"), source_tier=r.get("maturity"),
                      time=r.get("updated_at") or r.get("created_at"), lifecycle=_lifecycle_of(r),
                      extra={"task_archetype": r.get("task_archetype")})
                for r in value.get("records") or [] if isinstance(r, dict) and r.get("process_memory_id")]
        # include_untrusted=true 时旧实现另附的非可信分区命中：低置信、标 trust，排在可信记录之后
        rows += [_item("process", tool, r.get("process_memory_id"), preview_chars=pc, text=r.get("text") or r.get("summary"),
                       confidence="low", type_=r.get("kind"), source_tier="untrusted",
                       time=r.get("updated_at") or r.get("created_at"),
                       extra={"trust": "untrusted", "untrusted_reason": r.get("untrusted_reason")})
                 for r in value.get("untrusted_records") or [] if isinstance(r, dict) and r.get("process_memory_id")]
        return rows
    if tool == "search_scenario_summary":
        return [_item("scenario", tool, r.get("scenario_id") or r.get("context_id"), preview_chars=pc,
                      text=r.get("summary") or r.get("abstract") or r.get("navigation_title"),
                      title=r.get("navigation_title") or r.get("title"), confidence=_conf(r),
                      time=r.get("updated_at") or r.get("last_seen_at"), lifecycle=_lifecycle_of(r),
                      extra={"role": r.get("navigation_role")})
                for r in value.get("items") or [] if isinstance(r, dict)]
    if tool == "kb_search":
        out = []
        low = bool((value.get("confidence") or {}).get("low"))
        for r in value.get("items") or []:
            if not isinstance(r, dict):
                continue
            rid = r.get("kb_id") or f"kb:{r.get('mount')}:{r.get('path')}"
            out.append(_item("kb", tool, rid, preview_chars=pc, text=r.get("snippet") or r.get("text"), title=r.get("title"),
                             confidence="low" if low else None, type_=r.get("type"), source_tier=r.get("status"),
                             time=r.get("updated") or r.get("mtime"), lifecycle=_lifecycle_of(r),
                             extra={"mount": r.get("mount"), "path": r.get("path"), "commit": r.get("commit"),
                                    "also_in": r.get("also_in")}))
        return out
    if tool in ("catalog_search", "catalog_list"):
        return [_item("catalog", tool, "topic:" + str(r.get("topic_id") or r.get("id") or r.get("scenario_id") or r.get("context_id")),
                      preview_chars=pc, text=r.get("abstract") or r.get("overview"), title=r.get("title") or r.get("navigation_title"),
                      time=r.get("refreshed_at"), extra={"role": "navigation_only"})
                for r in value.get("items") or [] if isinstance(r, dict)]
    if tool == "personal_record_search":
        return [_item("record", tool, "record:" + str(r.get("record_id")), preview_chars=pc,
                      text=f"{r.get('field')}: {r.get('value')}", type_=r.get("record_type"), time=r.get("observed_at"),
                      source_tier=r.get("verification_state"), lifecycle=_lifecycle_of(r))
                for r in value.get("records") or [] if isinstance(r, dict)]
    if tool == "rag_search":
        return [_item("rag", tool, r.get("id"), preview_chars=pc, text=r.get("text"), title=r.get("path"),
                      confidence=_conf(r)) for r in value.get("items") or [] if isinstance(r, dict)]
    return []


def returned_count(value, tool: str) -> int:
    """活动日志用：旧实现里 returned_count 恒为 0 的几个工具补一个真实计数。"""
    if not isinstance(value, dict):
        return 0
    if tool in ENTRY_NAMES:
        return len(value.get("items") or [])
    if tool == "ep_exhaustive_search":
        return sum(int((value.get(k) or {}).get("returned") or 0) for k in ("work_ledger", "memory_units", "summaries", "artifacts"))
    if tool == "kb_read":
        return 1 if value.get("text") or value.get("content") or value.get("body") else 0
    if tool in ("kb_propose", "kb_note"):
        return 1 if value.get("ok") is not False and not value.get("error") else 0
    if tool in ("kb_search", "catalog_list", "catalog_search", "rag_search"):
        return len(value.get("items") or [])
    if tool == "personal_record_search":
        return len(value.get("records") or [])
    if tool == "refresh_runtime_guidance":
        return len(normalize("user_preference", value))
    return 0


def summarize_arguments(args) -> dict:
    """活动日志用的参数摘要：只记参数名、类型、长度与条数，不记原文。"""
    if not isinstance(args, dict):
        return {"_type": type(args).__name__}
    out = {}
    for key, value in args.items():
        row = {"type": type(value).__name__}
        if isinstance(value, (str, list, dict, tuple)):
            row["len"] = len(value)
        if isinstance(value, bool) or (isinstance(value, (int, float)) and key in {"limit", "offset", "max_results", "max_chars", "days"}):
            row["value"] = value  # 开关与分页数值不含用户内容，便于判断参数是否越界
        out[str(key)[:40]] = row
    return out


# ---------------------------------------------------------------- 执行

def _call(backend: Backend, tool: str, args: dict) -> tuple[dict | None, str | None]:
    fn = backend.get(tool)
    if fn is None:
        return None, f"backend_unavailable:{tool}"
    try:
        value = fn(args)
    except Exception as error:  # noqa: BLE001 — 单路失败只记进 coverage，不拖垮整个入口
        return None, f"{type(error).__name__}: {str(error)[:300]}"
    if not isinstance(value, dict):
        return None, f"unexpected_result:{tool}"
    if value.pop("_is_error", False):
        return value, "tool_error: " + str(value.get("error") or value.get("errors") or value.get("status") or "")[:200]
    if value.get("disabled_module") or value.get("status") in {"disabled", "disabled_by_runtime_settings"}:
        return value, "module_disabled"
    return value, None


def _timed_call(backend: Backend, tool: str, args: dict):
    started = time.perf_counter()
    value, error = _call(backend, tool, args)
    return value, error, int((time.perf_counter() - started) * 1000)


def _fire(mechanism_id, changed=None, **kw):
    """触发计数（见 mechanism_fires）；拿不到模块就什么都不做。"""
    try:
        from lib.mechanism_fires import fire
        fire(mechanism_id, changed, **kw)
    except Exception as quiet_exc:  # noqa: BLE001
        _note_quiet("tool_facade._fire", quiet_exc)


def _run_parallel(backend: Backend, calls: list[dict], *, limits: list[float] | None = None) -> list[dict]:
    """并行跑各通道；limits[i] 是第 i 路的时限（秒，0/None=不限，从开始计）。

    超时的通道记 error=timeout、timed_out=True，不等它（线程在后台跑完即丢弃），整体不被慢通道拖住。"""
    if not calls:
        return []
    limits = limits or [0.0] * len(calls)
    if len(calls) == 1 and not limits[0]:
        value, error, ms = _timed_call(backend, calls[0]["tool"], calls[0]["args"])
        return [{**calls[0], "value": value, "error": error, "ms": ms}]
    started = time.perf_counter()
    pool = ThreadPoolExecutor(max_workers=min(6, len(calls)))
    try:
        futures = [pool.submit(_timed_call, backend, c["tool"], c["args"]) for c in calls]
        out = []
        for call, future, limit in zip(calls, futures, limits):
            try:
                if limit:
                    value, error, ms = future.result(timeout=max(0.0, started + limit - time.perf_counter()))
                else:
                    value, error, ms = future.result()
                out.append({**call, "value": value, "error": error, "ms": ms})
            except _FutureTimeout:
                out.append({**call, "value": None, "error": "timeout", "timed_out": True,
                            "ms": int((time.perf_counter() - started) * 1000), "limit_s": limit})
        if any(limits):
            _fire("facade_channel_timeouts", any(r.get("timed_out") for r in out))
        return out
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def _encode_cursor(pages: list[dict]) -> str | None:
    if not pages:
        return None
    raw = json.dumps({"v": 1, "pages": pages}, ensure_ascii=False, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_cursor(cursor: str) -> list[dict]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        value = json.loads(raw)
        pages = value["pages"]
        assert isinstance(pages, list) and all(isinstance(p, dict) and isinstance(p.get("tool"), str) and isinstance(p.get("args"), dict) for p in pages)
        return pages
    except Exception:  # noqa: BLE001
        raise FacadeArgumentError("cursor", "a cursor returned by an earlier ep_find (next[].cursor)") from None


def _continuations(call: dict, value: dict) -> tuple[list[dict], list[dict]]:
    """(该页之后的游标页, 建议直接 ep_read 的项)。"""
    tool, args = call["tool"], call["args"]
    pages, reads = [], []
    if tool in ("user_recall", "user_research", "read_research") and value.get("research_id") and value.get("next_offset") is not None:
        reads.append({"action": "ep_read", "id": "research:" + str(value["research_id"]), "cursor": value["next_offset"],
                      "why": "事实候选还有下一页"})
        pages.append({"tool": "read_research", "kind": "fact",
                      "args": {"research_id": value["research_id"], "offset": value["next_offset"], **({"check_id": args["check_id"]} if args.get("check_id") else {})}})
    page_with = (value.get("coverage") or {}).get("page_with") if value.get("inventory_reconcile") else None
    if tool == "user_research" and isinstance(page_with, dict) and page_with.get("offset") is not None:
        # 盘点对账（lib/inventory_reconcile）默认页没放完的枚举行：按它给的关键词与偏移续读全量枚举
        pages.append({"tool": "ep_exhaustive_search", "kind": "fact",
                      "args": {k: page_with[k] for k in ("keywords", "sections", "offset", "limit") if page_with.get(k) is not None}})
    if tool == "find_sources" and value.get("next_cursor"):
        pages.append({"tool": tool, "kind": "fact", "args": {**args, "cursor": value["next_cursor"]}})
    if tool in ("agent_recall", "agent_research") and value.get("next_offset") is not None:
        pages.append({"tool": tool, "kind": "process", "args": {**args, "offset": value["next_offset"],
                                                                 "workspace_id": value.get("workspace_id") or args.get("workspace_id")}})
    if tool == "ep_exhaustive_search":
        nxt = [int((value.get(k) or {}).get("next_offset")) for k in ("work_ledger", "memory_units", "summaries", "artifacts")
               if isinstance((value.get(k) or {}).get("next_offset"), int)]
        if nxt:
            pages.append({"tool": tool, "kind": "fact", "args": {**args, "offset": min(nxt)}})
    return pages, reads


def _total(tool: str, value: dict):
    for key in ("discovered_reference_count", "total_count", "candidate_count", "total_matched"):
        if isinstance(value.get(key), int):
            return value[key]
    if tool == "ep_exhaustive_search":
        return sum(int((value.get(k) or {}).get("total_matched") or 0) for k in ("work_ledger", "memory_units", "summaries", "artifacts"))
    return None


def _is_superseded(row: dict) -> bool:
    if row.get("superseded_by"):
        return True
    notes = row.get("lifecycle") or []
    return any(isinstance(n, str) and (n == "superseded" or "已被取代的旧值" in n) for n in notes)


def _source_class(row: dict) -> str | None:
    if row.get("kind") == "scenario" or row.get("role") in ("summary", "work_ledger"):
        return "summary"
    if row.get("role") == "literal_span":
        return "literal_span"
    return None


def apply_lifecycle(items: list[dict], runs: list[dict], ctx: dict, backend: Backend | None = None) -> tuple[list[dict], list[dict], dict]:
    """各通道统一遵守取代链与时点：返回 (现行条目, 历史条目, 统计)。

    - 已被取代的记录默认不返回（user_recall/research 由 API 默认隐藏；盘点通道的记忆单元在这里按库里的取代链补查）；
      要历史时（问"之前是多少/什么时候改的"或显式 include_superseded）移进 history[]，标明被谁取代，不与现行值并列；
    - 带 as_of 时，不能按时点原生检索的通道按条目时间后过滤（晚于 as_of 的去掉，没有时间的保留并计数）；
    - 纪要、台账标 source_class=summary（概括性来源，可能过时），字面原文片段标 literal_span。"""
    stats = {"hidden_superseded": 0, "after_as_of": 0, "untimed_kept": 0, "lifecycle_unchecked": 0}
    want_history = bool(ctx.get("want_history"))
    cutoff = _parse_when(ctx.get("as_of")) if ctx.get("as_of") else None
    native = {id(r) for r in runs if r["tool"] in _NATIVE_AS_OF and ctx.get("as_of")}
    # 盘点通道（SQL 扫描）不经 API 的取代过滤：按 id 补查取代链
    unit_ids = [r["id"] for r in items if r.get("role") == "memory_unit" and r.get("id") and _UUID.match(str(r["id"]))]
    if unit_ids:
        lookup = (backend or {}).get("memory_lifecycle")
        found = None
        if lookup:
            try:
                found = lookup({"ids": unit_ids[:500]}) or {}
            except Exception as quiet_exc:  # noqa: BLE001 — 补查失败不拖垮入口，条目标"未核取代"
                _note_quiet("tool_facade.apply_lifecycle", quiet_exc)
                found = None
        for row in items:
            if row.get("role") != "memory_unit":
                continue
            info = (found or {}).get(str(row.get("id"))) if found is not None else None
            if found is None:
                row["lifecycle_unchecked"] = True
                stats["lifecycle_unchecked"] += 1
            elif info and info.get("superseded_by"):
                row["superseded_by"] = info["superseded_by"]
                if info.get("superseded_at"):
                    row["superseded_at"] = info["superseded_at"]
    current, history = [], []
    for row in items:
        run_native = id(row.pop("_run", None)) in native if "_run" in row else False
        if cutoff is not None and not run_native:
            when = _parse_when(row.get("time"))
            if when is None:
                stats["untimed_kept"] += 1
            elif when > cutoff:
                stats["after_as_of"] += 1
                continue
        cls = _source_class(row)
        if cls:
            row["source_class"] = cls
        if _is_superseded(row):
            if want_history:
                note = "已被取代的旧值" + (f"（{ep_time.day_of(row['superseded_at'])} 起）" if row.get("superseded_at") else "")
                if row.get("superseded_by"):
                    note += f"，现行值见 {row['superseded_by']}"
                row["status"] = "superseded"
                row["note"] = note
                history.append(row)
            else:
                stats["hidden_superseded"] += 1
            continue
        current.append(row)
    return current, history, {k: v for k, v in stats.items() if v}


def _rank(row: dict) -> tuple:
    conf = _CONF_RANK["low"] if row.get("fallback") and row.get("confidence") is None else _CONF_RANK.get(row.get("confidence"), 2)
    # 概括性来源（纪要）不与一手记录争位：同等置信排在一手记录之后
    return (conf + (0.5 if row.get("source_class") == "summary" else 0), 1 if row.get("fallback") else 0)


def dedupe_across_channels(items: list[dict]) -> tuple[list[dict], int]:
    """同一来源经不同通道返回只留一条：保留排位最高（置信最高）那条的标注，其余通道记进 also_via。

    字面片段按 (id, span) 区分；正文逐字相同但编号不同的也合并（只读复用 recall_delivery.dedupe_verbatim 的判定）。"""
    best: dict = {}
    order = []
    for row in items:
        key = (row.get("id"), json.dumps(row.get("span"))) if row.get("role") == "literal_span" and not _UUID.match(str(row.get("id") or "")) else (row.get("id"), None)
        if key not in best:
            best[key] = row
            order.append(key)
            continue
        keep, other = (best[key], row) if _rank(best[key]) <= _rank(row) else (row, best[key])
        merged = [v for v in dict.fromkeys([*(keep.get("also_via") or []), other.get("via"), *(other.get("also_via") or [])])
                  if v and v != keep.get("via")]
        if merged:
            keep["also_via"] = merged
        for field in ("document_id", "chunk_id", "time", "superseded_by"):
            if keep.get(field) in (None, "") and other.get(field) not in (None, ""):
                keep[field] = other[field]
        best[key] = keep
    rows = [best[k] for k in order]
    dropped = len(items) - len(rows)
    try:
        from lib.recall_delivery import dedupe_verbatim
        # 只看够长的正文（短句如"是"容易误合）；用序号当 id，避免不同通道的编号恰好相同
        probe = [{"id": str(i), "text": r.get("preview") if len(str(r.get("preview") or "")) >= 40 else None}
                 for i, r in enumerate(rows)]
        _, gone = dedupe_verbatim(probe)
        if gone:
            gone_idx = {int(g) for g in gone}
            rows = [r for i, r in enumerate(rows) if i not in gone_idx]
            dropped = len(items) - len(rows)
    except Exception as quiet_exc:  # noqa: BLE001
        _note_quiet("tool_facade.dedupe_across_channels", quiet_exc)
    return rows, dropped


def _channel_log(runs: list[dict]) -> list[dict]:
    """活动日志子记录用：每路通道一条（名字、耗时、条数、是否超时；参数只记名字/类型/长度）。"""
    out = []
    if runs:
        _fire("facade_channel_log", False)  # 只留档
    for run in runs:
        out.append({"channel_tool": run["tool"], "channel_kind": run.get("kind"), "latency_ms": run.get("ms"),
                    "returned_count": run.get("returned", 0), "timed_out": bool(run.get("timed_out")),
                    "error": (run.get("error") or None) if run.get("error") != "timeout" else None,
                    "fallback": bool(run.get("fallback")), "argument_summary": summarize_arguments(run.get("args") or {})})
    return out


def _provider_partial(value: dict) -> bool:
    chain = value.get("evidence_chain") if isinstance(value.get("evidence_chain"), dict) else {}
    return value.get("query_completion") == "partial" or chain.get("status") in ("partial", "provider_failure")


def _primary_empty(runs: list[dict], planned_kinds) -> dict | None:
    """规划里的主类别（planned_kinds[0]）的非回退通道全部正常返回、却一条也没有。超时与报错另有标记，不算在这里。"""
    kind = (planned_kinds or [None])[0]
    if not kind:
        return None
    primary = [r for r in runs if r.get("kind") == kind and not r.get("fallback")]
    if not primary or any(r.get("error") or r.get("timed_out") for r in primary):
        return None
    if any(r.get("returned") for r in primary):
        return None
    return {"kind": kind, "via": [r["tool"] for r in primary]}


def _assemble(entry: str, runs: list[dict], *, preview_chars: int, check_id, extra: dict | None = None,
              planned_kinds: list[str] | None = None, exhaustive=None, verbose=False, ctx: dict | None = None,
              backend: Backend | None = None) -> dict:
    ctx = ctx or {}
    items, by_source, pages, reads = [], [], [], []
    seen = set()
    failed, timed_out, degraded = [], [], []
    for run in runs:
        value, error = run.get("value"), run.get("error")
        rows = normalize(run["tool"], value or {}, preview_chars=preview_chars) if value else []
        run["returned"] = len(rows)
        for row in rows:
            key = (row.get("id"), row.get("via"), json.dumps(row.get("span")))
            if row.get("id") is None or key in seen:
                continue
            seen.add(key)
            if run.get("fallback"):
                row["fallback"] = True
            if ctx.get("lifecycle"):
                row["_run"] = run
            items.append(row)
        more, read_hints = _continuations(run, value or {}) if value else ([], [])
        pages += more
        reads += read_hints
        entry_row = {"kind": run.get("kind"), "via": run["tool"], "returned": len(rows),
                     "total": _total(run["tool"], value or {}) if value else None, "truncated": bool(more)}
        if run.get("ms") is not None:
            entry_row["ms"] = run["ms"]
        if isinstance((value or {}).get("signals"), dict):
            entry_row["signals"] = value["signals"]  # API 召回信号（开关关时上游不给，这里也没有）
        if (value or {}).get("inventory_reconcile") and isinstance(value.get("coverage"), dict):
            inv = value["coverage"]  # 盘点对账的覆盖：总数、本页放了多少、哪路没查完；同一实现见 lib/inventory_reconcile
            entry_row["inventory"] = {k: inv[k] for k in ("mode", "total_matched", "returned", "not_returned", "next_offset",
                                                          "channels_incomplete", "superseded_hidden", "note")
                                      if inv.get(k) not in (None, [], {})}
        if run.get("fallback"):
            entry_row["fallback"] = True
        if not error and not run.get("timed_out") and _provider_partial(value or {}):
            # 旧工具自己标了"上游部分分面失败"（query_completion=partial）：这一路的结果不全
            entry_row.update(status="partial", reason="provider_failure_partial")
            degraded.append(run["tool"])
        if run.get("timed_out"):
            entry_row.update(error="timeout", timed_out=True, status="partial")
            timed_out.append(run["tool"])
        elif error:
            entry_row["error"] = error
            if error != "module_disabled":
                failed.append(run["tool"])
        by_source.append(entry_row)
    history, lifecycle_stats, deduped = [], {}, 0
    if ctx.get("lifecycle"):
        items, history, lifecycle_stats = apply_lifecycle(items, runs, ctx, backend)
    for row in items:
        row.pop("_run", None)
    # 主路径在前；回退并查来的条目没有置信度时按低置信排（它们是"主路径没把握"时补的）；纪要不与一手记录争位
    items.sort(key=_rank)
    if ctx.get("dedupe"):
        items, deduped = dedupe_across_channels(items)
        if items:
            _fire("facade_channel_hygiene", bool(deduped or history or any(lifecycle_stats.get(k) for k in ("hidden_superseded", "after_as_of"))))
    for n, row in enumerate(items, 1):
        row["n"] = n
    queried = list(dict.fromkeys(r.get("kind") for r in runs if r.get("kind")))
    sure = any(r.get("confidence") in ("high", "medium") or (r.get("confidence") is None and r.get("role") != "deferred")
               for r in items)
    primary_empty = _primary_empty(runs, planned_kinds)
    outcome = ("none" if not items else
               "hit" if sure and not failed and not timed_out and not degraded and not primary_empty else "partial")
    cursor = _encode_cursor(pages)
    nxt = []
    if cursor:
        nxt.append({"action": entry if entry == "ep_find" else "ep_find", "cursor": cursor, "why": "还有下一页：原样带回 cursor 继续"})
    nxt += reads[:3]
    if items and entry == "ep_find":
        top = next((r for r in items if r.get("role") not in ("navigation_only", "deferred")), None)
        if top:
            nxt.append({"action": "ep_read", "id": top["id"], "why": "关键结论先回读原文；预览不是核实后的事实"})
    if timed_out:
        kinds = sorted({r.get("kind") for r in runs if r.get("timed_out") and r.get("kind")})
        nxt.append({"action": "ep_find", "kinds": kinds, "why": "这几类通道超时没查完（" + ", ".join(timed_out) + "）；需要时单独再查"})
    if failed:
        nxt.append({"action": "ep_status", "topic": "runtime", "why": "有一路失败：" + ", ".join(failed) + "；结论里写明这一路未查到，不等于没有"})
    coverage = {"kinds_planned": planned_kinds if planned_kinds is not None else queried, "kinds_queried": queried,
                "by_source": by_source, "truncated": bool(cursor), "exhaustive": exhaustive,
                "complete": not failed and not cursor and not timed_out, "failed": failed}
    if timed_out:
        coverage["timed_out"] = timed_out
        coverage["incomplete"] = [{"via": r["tool"], "kind": r.get("kind"), "reason": "timeout", "limit_s": r.get("limit_s")}
                                  for r in runs if r.get("timed_out")]
    if degraded:
        coverage["complete"] = False
        coverage["degraded"] = degraded
    if primary_empty:
        coverage["complete"] = False
        coverage["primary_empty"] = {
            **primary_empty,
            "note": ("主通道（" + primary_empty["kind"] + "）没返回任何条目" +
                     ("，现有条目来自辅助或回退通道，按部分结果对待" if items else "") +
                     "；主通道为空不等于库里没有，可能是上游超时或负载下少返回，需要时单独重查")}
    if lifecycle_stats:
        coverage["lifecycle"] = lifecycle_stats
    if deduped:
        coverage["deduped"] = deduped
    if ctx.get("as_of"):
        coverage["as_of"] = ctx["as_of"]
    value = {"schema": SCHEMA, "entry": entry, "outcome": outcome, "items": items,
             "coverage": coverage, "next": nxt, "check_id": check_id,
             "boundary": "预览与置信度是检索侧判断，不是事实核实；没查到不等于不存在，看 coverage 判断查了多大范围。"}
    if history:
        value["history"] = history
        value["history_note"] = "history[] 是已被取代的旧值，只作历史证据；现行值以 items[] 为准"
    if extra:
        value.update(extra)
    value["_channels"] = _channel_log(runs)
    if verbose:
        value["backend_results"] = [{"via": r["tool"], "args": r["args"], "value": r.get("value"), "error": r.get("error")} for r in runs]
    return value


# ---------------------------------------------------------------- 发给宿主的紧凑形态

_HOIST_KEYS = ("kind", "via", "source_tier")
_EMPTY_VALUES = (None, "", [], {})
FACADE_ROW_FORMAT = ("未写出的字段取 row_defaults 里的值，写成 null 表示该条没有此字段；doc 相同的条目出自同一文档（documents 给出文档 id）；"
                     "time 只保留日期；also_via 表示同一来源也经这些通道命中（已合并）；预览以“…”结尾的是摘句，全文用 ep_read(id)。")


def _hoist(rows: list[dict], keys, defaults: dict) -> None:
    """与读路径紧凑行同一规则：过半的行取同一个值才提到包头，其余缺该字段的行写 null。"""
    for key in keys:
        values = [json.dumps(r.get(key), ensure_ascii=False, sort_keys=True) for r in rows if r.get(key) not in _EMPTY_VALUES]
        if len(values) < 2:
            continue
        common, count = max(((v, values.count(v)) for v in set(values)), key=lambda t: (t[1], t[0]))
        if count < 2 or count * 2 <= len(rows):
            continue
        defaults[key] = json.loads(common)
        for row in rows:
            if row.get(key) not in _EMPTY_VALUES and json.dumps(row.get(key), ensure_ascii=False, sort_keys=True) == common:
                row.pop(key)
            elif row.get(key) in _EMPTY_VALUES:
                row[key] = None


def compact_for_host(value: dict, *, query: str = "", env=None) -> dict:
    """ep_find 结果 -> 宿主收到的形态（不改原值）。

    去掉只供审计/评测的字段（_channels、backend_results、逐条 chunk_id、source_memory_ids、序号 n）；
    非主通道的长预览按问题挑关键句（只读复用 recall_delivery.key_sentence_excerpt）；公共字段与文档 id
    提到包头（只读复用 host_projection 的 annotate 紧凑行）。开关 EVOLVING_PROFILE_FACADE_COMPACT=0 时只去内部字段。"""
    out = {k: v for k, v in value.items() if not str(k).startswith("_") and k != "backend_results"}
    if out.get("entry") != "ep_find" or not _switch(COMPACT_ENV, env):
        return out
    route = out.get("route") or {}
    primary = (route.get("kinds") or [None])[0]
    try:
        from lib.recall_delivery import key_sentence_excerpt
    except Exception as quiet_exc:  # noqa: BLE001
        _note_quiet("tool_facade.compact_for_host", quiet_exc)
        key_sentence_excerpt = None
    items = []
    for row in out.get("items") or []:
        row = dict(row)
        for key in ("chunk_id", "source_memory_ids", "n"):
            row.pop(key, None)
        if isinstance(row.get("time"), str) and len(row["time"]) > 10:
            row["time"] = ep_time.day_of(row["time"]) or row["time"][:10]
        text = row.get("preview")
        if key_sentence_excerpt and row.get("kind") != primary and isinstance(text, str) and len(text) > AUX_PREVIEW_CHARS:
            row["preview"], _ = key_sentence_excerpt(text, query, AUX_PREVIEW_CHARS, lead=row.get("confidence") != "low")
        items.append(row)
    header = {}
    try:
        from lib.host_projection import _slim_annotate_rows
        header = _slim_annotate_rows(items)
    except Exception as quiet_exc:  # noqa: BLE001
        _note_quiet("tool_facade.compact_for_host", quiet_exc)
        header = {}
    defaults = dict(header.get("row_defaults") or {})
    _hoist(items, _HOIST_KEYS, defaults)
    out["items"] = items
    if defaults:
        out["row_defaults"] = defaults
    for key in ("documents", "projects"):
        if header.get(key):
            out[key] = header[key]
    if items:
        out["row_format"] = FACADE_ROW_FORMAT
    classes = {r.get("source_class") for r in items if r.get("source_class")}
    notes = {k: v for k, v in (("summary", SUMMARY_NOTE), ("literal_span", LITERAL_NOTE)) if k in classes}
    if notes:
        out["source_classes"] = notes
    for row in out.get("history") or []:
        for key in ("chunk_id", "source_memory_ids", "n"):
            row.pop(key, None)
    out["route"] = {k: route[k] for k in ("kinds", "depth", "fallback_used", "history") if route.get(k) not in _EMPTY_VALUES}
    cov = dict(out.get("coverage") or {})
    cov["by_source"] = [{k: v for k, v in s.items() if k != "ms" and v not in (None, False)} for s in cov.get("by_source") or []]
    out["coverage"] = {k: v for k, v in cov.items() if v not in (None, [], {})}
    return out


def expand_rows(value: dict) -> list[dict]:
    """compact_for_host 的逆：把包头默认值与文档别名还原到每一行（评测与测试用）。"""
    defaults = value.get("row_defaults") or {}
    docs = value.get("documents") or {}
    projects = value.get("projects") or {}
    rows = []
    for row in value.get("items") or []:
        full = dict(row)
        for key, default in defaults.items():
            if key not in full:
                full[key] = default
            elif full[key] is None:
                full.pop(key)
        if full.get("doc") in docs:
            full["document_id"] = docs[full.pop("doc")]
        if full.get("project") in projects:
            full["project"] = projects[full["project"]]
        rows.append(full)
    return rows


def _with_check(args: dict, check_id) -> dict:
    return {**args, "check_id": check_id} if check_id else args


def plan_calls(plan: dict, a: dict) -> list[dict]:
    """路由计划 -> 旧实现调用清单。"""
    q, cid, opts, limit = a["query"], a["check_id"], a["options"], a["limit"]
    calls = []
    lifecycle = {k: a[k] for k in ("as_of", "include_superseded") if a.get(k) is not None}
    for kind in plan["kinds"]:
        o = dict(opts.get(kind) or {})
        if kind == "fact":
            for mode in plan["fact_modes"]:
                if mode == "point":
                    args = {"query": q, **lifecycle}
                    if a.get("facets"):
                        args["facets"] = a["facets"]
                    if limit:
                        args["max_results"] = limit
                    if plan.get("time_window") and plan["time_window"].get("source") == "explicit":
                        args["temporal_window"] = {"start": plan["time_window"]["start"], "end": plan["time_window"]["end"]}
                    calls.append({"kind": kind, "tool": "user_recall", "args": _with_check({**args, **o}, cid)})
                elif mode == "research":
                    args = {"query": q, **lifecycle}
                    if a.get("facets"):
                        args["facets"] = a["facets"]
                    calls.append({"kind": kind, "tool": "user_research", "args": _with_check({**args, **o}, cid)})
                elif mode == "literal":
                    terms = plan.get("literal_terms") or ([q] if q.strip() else [])
                    if terms:
                        lo = {k: v for k, v in o.items() if k in {"role", "match", "cursor"}}
                        args = {"terms": terms[:8], **({"limit": min(limit, 20)} if limit else {}), **lo}
                        calls.append({"kind": kind, "tool": "find_sources", "args": _with_check(args, cid)})
                elif mode == "inventory":
                    w = plan.get("time_window") or {}
                    args = {"start_date": (w.get("start") or "")[:10] or None, "end_date": (w.get("end") or "")[:10] or None}
                    kw = o.pop("keywords", None) or (a["terms"] or None)
                    if kw:
                        args["keywords"] = kw
                    if limit:
                        args["limit"] = min(limit, 200)
                    calls.append({"kind": kind, "tool": "ep_exhaustive_search",
                                  "args": _with_check({k: v for k, v in {**args, **o}.items() if v is not None}, cid)})
        elif kind == "preference":
            args = {"task": coerce_task(a.get("task"), q), "loaded": [], "memory_policy": "allowed"}
            calls.append({"kind": kind, "tool": "user_preference", "args": _with_check({**args, **o}, cid)})
        elif kind == "process":
            tool = "agent_research" if plan.get("process_mode") == "research" else "agent_recall"
            args = {"query": q, **({"limit": limit} if limit else {})}
            if tool == "agent_research" and a.get("facets"):
                args["facets"] = a["facets"]
            calls.append({"kind": kind, "tool": tool, "args": _with_check({**args, **o}, cid)})
        elif kind == "scenario":
            args = {"query": q, **({"limit": min(limit, 20)} if limit else {})}
            calls.append({"kind": kind, "tool": "search_scenario_summary", "args": _with_check({**args, **o}, cid)})
        elif kind == "kb":
            args = {"query": q, **({"limit": limit} if limit else {})}
            calls.append({"kind": kind, "tool": "kb_search", "args": _with_check({**args, **o}, cid)})
        elif kind == "catalog":
            if q.strip():
                calls.append({"kind": kind, "tool": "catalog_search", "args": {"query": q, **({"limit": limit} if limit else {}), **o}})
            else:
                calls.append({"kind": kind, "tool": "catalog_list", "args": {**({"limit": limit} if limit else {}), **o}})
        elif kind == "record":
            calls.append({"kind": kind, "tool": "personal_record_search", "args": _with_check({"query": q, **({"limit": limit} if limit else {}), **o}, cid)})
        elif kind == "rag":
            calls.append({"kind": kind, "tool": "rag_search", "args": _with_check({"query": q, **({"limit": limit} if limit else {}), **o}, cid)})
    return calls


def _parse_find(args) -> dict:
    args = _check_args(args, FIND_PARAMS, "ep_find")
    a = {"query": _text(args.get("query"), "query"), "check_id": _text(args.get("check_id"), "check_id").strip() or None,
         "limit": _int(args.get("limit"), "limit", 1, 50), "options": _options(args),
         "exhaustive": _bool(args.get("exhaustive"), "exhaustive"),
         "include_superseded": _bool(args.get("include_superseded"), "include_superseded"),
         "as_of": _text(args.get("as_of"), "as_of").strip() or None,
         "time_range": _time_range(args.get("time_range")), "cursor": _text(args.get("cursor"), "cursor").strip() or None,
         "preview_chars": _int(args.get("preview_chars"), "preview_chars", 80, 4000, DEFAULT_PREVIEW_CHARS),
         "task": args.get("task"), "mode": args.get("mode")}
    terms = args.get("terms")
    if terms is not None:
        if isinstance(terms, str):
            terms = [terms]
        if not isinstance(terms, list) or not terms or not all(isinstance(t, str) and t.strip() for t in terms):
            raise FacadeArgumentError("terms", "a non-empty array of literal phrases", '["原话片段","别名"]')
    a["terms"] = [t.strip() for t in terms] if terms else None
    facets = args.get("facets")
    if facets is not None and (not isinstance(facets, list) or not all(isinstance(f, (str, dict)) for f in facets)):
        raise FacadeArgumentError("facets", "an array of strings")
    a["facets"] = facets or None
    try:
        a["kinds"] = tool_router.normalize_kinds(args.get("kinds"))
    except ValueError as error:
        raise FacadeArgumentError("kinds", "an array of " + "/".join(tool_router.ALL_KINDS), '["fact","scenario"]') from error
    scope = args.get("scope")
    if scope is not None and not isinstance(scope, (str, dict)):
        raise FacadeArgumentError("scope", "a kind name or an object of filters", '{"project":"…","context_type":"session"}')
    a["scope"] = scope
    if a["mode"] is not None and a["mode"] not in tool_router.FACT_MODES:
        raise FacadeArgumentError("mode", "one of " + "/".join(tool_router.FACT_MODES))
    if a["task"] is not None:
        coerce_task(a["task"])
    if not a["query"].strip() and not a["terms"] and not a["cursor"] and a["kinds"] not in (["catalog"],) and a["mode"] != "inventory" and not a["time_range"]:
        raise FacadeArgumentError("query", "a non-empty question (or terms / cursor)", '{"query":"上次定的预算口径是什么"}')
    return a


def _apply_scope_filters(a: dict) -> None:
    """scope 为对象时，把筛选条件分给认得它的旧实现。"""
    scope = a.get("scope")
    if not isinstance(scope, dict):
        return
    opts = a["options"]
    for key in ("project", "host", "fact_types", "entity_category", "group_by", "time_mode"):
        if scope.get(key) is not None:
            opts.setdefault("fact", {})
            if a.get("mode") == "inventory" or a.get("exhaustive"):
                opts["fact"].setdefault(key, scope[key])
    if scope.get("mounts") is not None:
        opts.setdefault("kb", {}).setdefault("mounts", scope["mounts"])
    if scope.get("context_type") is not None:
        opts.setdefault("scenario", {}).setdefault("context_type", scope["context_type"])


def _limits(calls: list[dict], primary_kind: str | None, timeouts: dict) -> list[float]:
    out = []
    for call in calls:
        kind = call.get("kind")
        if kind in timeouts:
            out.append(float(timeouts[kind]))
        elif kind == primary_kind and not call.get("fallback"):
            out.append(float(timeouts.get("primary", 0.0)))
        else:
            out.append(float(timeouts.get("aux", 0.0)))
    return out


def ep_find(args, backend: Backend, *, verbose: bool = False, signals: dict | None = None, env=None) -> dict:
    a = _parse_find(args)
    lifecycle_on, compact_on = _switch(LIFECYCLE_ENV, env), _switch(COMPACT_ENV, env)
    want_history = lifecycle_on and (a["include_superseded"] is True
                                     or (a["include_superseded"] is None and history_intent(a["query"])))
    ctx = {"lifecycle": lifecycle_on, "dedupe": compact_on, "as_of": a["as_of"], "want_history": want_history}
    timeouts = channel_timeouts(env)
    if a["cursor"]:
        pages = _decode_cursor(a["cursor"])
        calls = [{"kind": p.get("kind"), "tool": p["tool"], "args": p["args"]} for p in pages]
        runs = _run_parallel(backend, calls, limits=_limits(calls, calls[0].get("kind") if calls else None, timeouts))
        return _assemble("ep_find", runs, preview_chars=a["preview_chars"], check_id=a["check_id"], verbose=verbose,
                         extra={"resumed": True}, ctx=ctx, backend=backend)
    _apply_scope_filters(a)
    plan = tool_router.route(a["query"], kinds=a["kinds"], mode=a["mode"], exhaustive=a["exhaustive"],
                             time_range=a["time_range"], terms=a["terms"],
                             scope=a["scope"] if isinstance(a["scope"], str) else None, signals=signals, env=env)
    call_args = dict(a)
    if want_history and a["include_superseded"] is None:
        call_args["include_superseded"] = True  # 问历史值：事实通道连旧值一起取回，下面移进 history[]
    calls = plan_calls(plan, call_args)
    primary = plan["kinds"][0] if plan.get("kinds") else None
    runs = _run_parallel(backend, calls, limits=_limits(calls, primary, timeouts))
    sure = any(_conf_ok(r) for r in runs)
    fallback_runs = []
    if not sure and (plan.get("fallback_kinds") or plan.get("fallback_literal_terms")):
        extra_plan = {**plan, "kinds": list(plan.get("fallback_kinds") or []), "fact_modes": []}
        calls = plan_calls(extra_plan, call_args)
        if plan.get("fallback_literal_terms"):
            calls.append({"kind": "fact", "tool": "find_sources",
                          "args": _with_check({"terms": plan["fallback_literal_terms"]}, a["check_id"])})
        calls = [{**c, "fallback": True} for c in calls]
        fallback_runs = _run_parallel(backend, calls, limits=_limits(calls, primary, timeouts))
    compact_plan = {k: plan[k] for k in ("router", "router_mode", "kinds", "depth", "fact_modes", "process_mode",
                                          "time_window", "fallback_kinds", "reasons", "blocked", "explicit", "uncertain", "hook_route")}
    compact_plan["fallback_used"] = bool(fallback_runs)
    if want_history:
        compact_plan["history"] = True
    return _assemble("ep_find", runs + fallback_runs, preview_chars=a["preview_chars"], check_id=a["check_id"],
                     planned_kinds=plan["kinds"], exhaustive=plan["depth"] == "exhaustive", verbose=verbose,
                     extra={"route": compact_plan}, ctx=ctx, backend=backend)


def _conf_ok(run: dict) -> bool:
    """主路径是否"有东西"：有一条非定位、非延后的候选就算有（含低置信）。

    最初按"没有 high/medium 才回退"实现；实测召回相关度标注把绝大多数候选（含命中目标的）标成 low，
    dev 抽样每题都触发回退、耗时从 3 秒涨到 25 秒，所以回退只在主路径零返回时触发（与 T1"先调 A 得空"的口径一致）。"""
    return any(row.get("role") not in ("deferred", "locator", "navigation_only")
               for row in normalize(run["tool"], run.get("value") or {}))


# ---------------------------------------------------------------- ep_read

def _cursor_int(value, field="cursor"):
    if value in (None, ""):
        return None
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    raise FacadeArgumentError(field, "a non-negative integer offset (next_offset / next_cursor from the previous read)")


def resolve_read(rid: str, section=None, cursor=None, options: dict | None = None, *, research_exists=None) -> dict:
    """id -> 旧实现调用。按前缀分流；裸 UUID 先看是不是研究编号，再按记忆读原文。"""
    rid = str(rid).strip()
    o = dict(options or {})
    off = _cursor_int(cursor)
    low = rid.lower()
    if low.startswith("research:"):
        return {"kind": "fact", "tool": "read_research", "args": {"research_id": rid.split(":", 1)[1], "offset": off or 0, **o}}
    if low.startswith("chunk:"):
        return {"kind": "fact", "tool": "chunk_read", "args": {"chunk_id": rid.split(":", 1)[1], "offset": off or 0, **o}}
    if low in ("pref:all", "preference:all", "preferences", "preference"):
        return {"kind": "preference", "tool": "read_preference", "args": {}}
    if low.startswith(("pref:", "preference:")):
        args = {"id": rid.split(":", 1)[1], **o}
        if section:
            args["revision"] = str(section)
        return {"kind": "preference", "tool": "read_preference_unit", "args": args}
    if low.startswith("topic:") or low.startswith("kp-") or low.startswith("domain:"):
        tid = rid.split(":", 1)[1] if low.startswith("topic:") else rid
        return {"kind": "catalog", "tool": "catalog_read", "args": {"topic_id": tid, **({"offset": off} if off else {}), **o}}
    if low.startswith("kb:"):
        _, mount, path = (rid.split(":", 2) + ["", ""])[:3]
        return {"kind": "kb", "tool": "kb_read", "args": {"mount": mount or None, "path": path or None, **({"section": section} if section else {}), **o}}
    if low.startswith("kb-"):
        return {"kind": "kb", "tool": "kb_read", "args": {"kb_id": rid, **({"section": section} if section else {}), **o}}
    if low.startswith(("session:", "project:")):
        kind = low.split(":", 1)[0]
        args = {"scenario_type": kind, "scenario_id": rid, **({"offset": off} if off else {})}
        if section:
            s = str(section)
            if s.startswith("episode:"):
                args["episode_id"] = s.split(":", 1)[1]
            elif s.startswith("coverage:"):
                args["coverage_view"] = s.split(":", 1)[1]
            else:
                args["tier"] = s
        return {"kind": "scenario", "tool": "read_scenario_summary", "args": {**args, **o}}
    if low.startswith("pm_"):
        return {"kind": "process", "tool": "read_agent_process_memory", "args": {"process_memory_id": rid, **o}}
    if low.startswith("record:"):
        return {"kind": "record", "tool": "personal_record_read", "args": {"record_id": rid.split(":", 1)[1]}}
    if low.startswith("file:") or low.startswith("rag:"):
        return {"kind": "fact" if low.startswith("file:") else "rag", "tool": "_inline_only", "args": {"id": rid}}
    if _UUID.match(rid):
        if research_exists and research_exists(rid):
            return {"kind": "fact", "tool": "read_research", "args": {"research_id": rid, "offset": off or 0, **o}}
        args = {"memory_id": rid, **({"offset": off} if off else {})}
        if section in ("document", "chunk"):
            args["scope"] = section
        return {"kind": "fact", "tool": "read_source", "args": {**args, **o}}
    if "/" in rid or rid.endswith(".md"):
        return {"kind": "kb", "tool": "kb_read", "args": {"path": rid, **({"section": section} if section else {}), **o}}
    # 其余（偏好单元编号形如 "<来源>:<哈希>"）先当偏好单元读，读不到再当目录主题
    args = {"id": rid, **({"revision": str(section)} if section else {}), **o}
    return {"kind": "preference", "tool": "read_preference_unit", "args": args, "fallback": {"kind": "catalog", "tool": "catalog_read", "args": {"topic_id": rid}}}


def _read_item(call: dict, value: dict | None, error, rid: str) -> list[dict]:
    """读原文的结果：一条（来源、单元、文档、纪要、过程记录）或一页（研究分页）。"""
    tool = call["tool"]
    if tool == "read_research" and value:
        rows = normalize("read_research", value, preview_chars=4000)
        return rows
    item = {"id": rid, "kind": call["kind"], "via": tool}
    if error:
        item.update(status="error", error=error)
        return [item]
    value = value or {}
    status = value.get("status") or value.get("source_status")
    text, nxt = None, None
    if tool == "read_source":
        src = value.get("source") or {}
        text, nxt = src.get("text"), src.get("next_offset")
        mem = value.get("memory") or {}
        item.update(type=mem.get("type") or mem.get("fact_type"), time=mem.get("mentioned_at"),
                    lifecycle=_lifecycle_of(mem), document_id=mem.get("document_id"), chunk_id=mem.get("chunk_id"),
                    summary=mem.get("text"))
        status = status or ("found" if text else value.get("source_status") or "no_source_text")
    elif tool == "chunk_read":
        text, nxt = value.get("text"), value.get("next_offset")
        status = value.get("status") or ("found" if text else "not_found")
    elif tool == "read_preference_unit":
        unit = value.get("unit") or {}
        text = unit.get("text") or unit.get("content")
        item.update(revision=unit.get("revision"), time=unit.get("updated_at") or unit.get("published_at"), lifecycle=_lifecycle_of(unit), content={k: unit.get(k) for k in
                    ("applies_when", "exceptions", "effect_on_action", "sources", "state") if unit.get(k) is not None})
    elif tool == "read_preference":
        return normalize("read_preference", value, preview_chars=4000) or [{**item, "status": value.get("status") or "empty"}]
    elif tool == "kb_read":
        text = value.get("text") or value.get("content") or value.get("body")
        item.update(title=value.get("title"), lifecycle=_lifecycle_of(value), source_tier=value.get("status"),
                    commit=value.get("commit"), kb_id=value.get("kb_id"))
        status = "found" if text else value.get("status") or "not_found"
    elif tool == "read_agent_process_memory":
        record = value.get("record") or {}
        text = record.get("text")
        raw = value.get("raw_source") or {}
        item.update(lifecycle=_lifecycle_of(record), raw_source_status=value.get("raw_source_status"),
                    raw_source=raw.get("text") if isinstance(raw, dict) else None)
    elif tool == "catalog_read":
        topic = value.get("topic") or {}
        text = topic.get("overview") or topic.get("abstract") or topic.get("description")
        item.update(title=topic.get("title") or topic.get("name"), content={k: v for k, v in topic.items() if k not in ("overview",)})
    elif tool == "read_scenario_summary":
        item["content"] = {k: v for k, v in value.items() if k not in ("adapter_version", "observability_binding")}
        text = value.get("summary") or value.get("text")
        nxt = value.get("next_offset")
    elif tool == "personal_record_read":
        rec = value.get("record") or {}
        text = f"{rec.get('field')}: {rec.get('value')}" if rec else None
        item.update(content=rec or None)
        status = "found" if rec else "not_found"
    item["status"] = status or ("found" if text or item.get("content") else "empty")
    if text:
        item["text"] = text
    if nxt is not None:
        item["next_cursor"] = nxt
    return [{k: v for k, v in item.items() if v not in (None, "", [], {})}]


def ep_read(args, backend: Backend, *, verbose: bool = False, research_exists=None) -> dict:
    args = _check_args(args, READ_PARAMS, "ep_read")
    check_id = _text(args.get("check_id"), "check_id").strip() or None
    ids = args.get("ids")
    if args.get("id") is not None:
        ids = [args["id"]] + list(ids or [])
    if isinstance(ids, str):
        ids = [ids]
    if not isinstance(ids, list) or not ids or not all(isinstance(i, str) and i.strip() for i in ids):
        raise FacadeArgumentError("id", "a non-empty id string (or ids: array of id strings) taken from ep_find items[].id",
                                  '{"id":"research:<uuid>","cursor":8}')
    if len(ids) > MAX_IDS:
        raise FacadeArgumentError("ids", f"at most {MAX_IDS} ids per call")
    section = args.get("section")
    if section is not None and not isinstance(section, str):
        raise FacadeArgumentError("section", "a string")
    options = args.get("options") or {}
    if not isinstance(options, dict):
        raise FacadeArgumentError("options", "an object of legacy parameters")
    cursor = args.get("cursor")
    items, runs, by_source, failed = [], [], [], []
    for rid in dict.fromkeys(i.strip() for i in ids):
        call = resolve_read(rid, section, cursor if len(ids) == 1 else None, options, research_exists=research_exists)
        if call["tool"] == "_inline_only":
            items.append({"id": rid, "kind": call["kind"], "via": "ep_find", "status": "inline_only",
                          "note": "这类条目没有单独的原文读取：ep_find 返回的预览就是全部内容；需要原文请用它的 document_id/路径再查"})
            continue
        if check_id and call["tool"] in ("read_research", "read_source", "read_preference_unit", "read_scenario_summary",
                                         "read_agent_process_memory", "kb_read"):
            call["args"] = {**call["args"], "check_id": check_id}
        value, error, ms = _timed_call(backend, call["tool"], call["args"])
        call["ms"] = ms
        if call.get("fallback") and (error or (value or {}).get("status") == "not_found"):
            alt = call["fallback"]
            value2, error2 = _call(backend, alt["tool"], alt["args"])
            if value2 and value2.get("status") != "not_found" and not error2:
                call, value, error = alt, value2, None
        runs.append({**call, "value": value, "error": error})
        rows = _read_item(call, value, error, rid)
        runs[-1]["returned"] = len(rows)
        items += rows
        by_source.append({"kind": call["kind"], "via": call["tool"], "returned": len(rows), "id": rid,
                          **({"error": error} if error else {})})
        if error:
            failed.append(rid)
    found = [r for r in items if r.get("status") not in ("error", "not_found", "empty", "inline_only", "withdrawn")]
    outcome = "none" if not found else "hit" if not failed and len(found) >= len([r for r in items if r.get("via") != "ep_find"]) else "partial"
    nxt = []
    for row in items:
        if row.get("next_cursor") is not None:
            nxt.append({"action": "ep_read", "id": row["id"], "cursor": row["next_cursor"], "why": "原文还有下一段"})
    for run in runs:
        if run["tool"] == "read_research" and (run.get("value") or {}).get("next_offset") is not None:
            nxt.append({"action": "ep_read", "id": "research:" + str(run["args"]["research_id"]),
                        "cursor": run["value"]["next_offset"], "why": "研究结果还有下一页"})
    for n, row in enumerate(items, 1):
        row["n"] = n
    value = {"schema": SCHEMA, "entry": "ep_read", "outcome": outcome, "items": items,
             "coverage": {"ids_requested": len(ids), "by_source": by_source, "failed": failed,
                          "truncated": bool(nxt), "complete": not failed and not nxt},
             "next": nxt, "check_id": check_id,
             "boundary": "原文是来源陈述，不等于已核实事实；withdrawn/validity_unknown 的来源不再给正文。",
             "_channels": _channel_log(runs)}
    if verbose:
        value["backend_results"] = [{"via": r["tool"], "args": r["args"], "value": r.get("value"), "error": r.get("error")} for r in runs]
    return value


# ---------------------------------------------------------------- ep_status / ep_write

STATUS_TOPICS = ("overview", "coverage", "catalog", "instructions", "contract", "receipt", "runtime", "kb", "kb_reflect",
                 "kb_ledger", "route", "scenario_gate")


def ep_status(args, backend: Backend, *, verbose: bool = False, surface: dict | None = None, contract_text: str = "") -> dict:
    args = _check_args(args, STATUS_PARAMS, "ep_status")
    check_id = _text(args.get("check_id"), "check_id").strip() or None
    topic = _text(args.get("topic"), "topic").strip().lower() or "overview"
    topic = {"health": "overview", "guide": "instructions", "manual": "instructions", "说明书": "instructions",
             "reflect": "kb_reflect", "ledger": "kb_ledger", "recovery": "runtime"}.get(topic, topic)
    if topic not in STATUS_TOPICS:
        raise FacadeArgumentError("topic", "one of " + "/".join(STATUS_TOPICS))
    options = args.get("options") or {}
    if not isinstance(options, dict):
        raise FacadeArgumentError("options", "an object")
    calls: list[dict] = []
    extra: dict[str, Any] = {"topic": topic}
    if topic in ("overview", "coverage"):
        calls = [{"kind": "catalog", "tool": "catalog_list", "args": {"limit": 1}},
                 {"kind": "kb", "tool": "kb_status", "args": _with_check({}, check_id)}]
        extra["surface"] = surface
        extra["kinds"] = {"main": list(tool_router.MAIN_KINDS), "aux": list(tool_router.AUX_KINDS)}
    elif topic == "catalog":
        calls = [{"kind": "catalog", "tool": "catalog_list", "args": {"limit": int(options.get("limit") or 30)}}]
    elif topic == "instructions":
        calls = [{"kind": "status", "tool": "read_memory_instructions", "args": {}}]
    elif topic == "contract":
        extra["contract"] = contract_text
    elif topic == "receipt":
        if not check_id:
            raise FacadeArgumentError("check_id", "the current Prompt check_id (receipt is per Prompt)")
        calls = [{"kind": "status", "tool": "route_receipt", "args": {"check_id": check_id}}]
    elif topic == "runtime":
        event = args.get("runtime_event")
        if isinstance(event, str):
            event = {"failure": event}
        if not isinstance(event, dict) or not str(event.get("failure") or "").strip():
            raise FacadeArgumentError("runtime_event", 'an object with a non-empty "failure"', '{"failure":"ep_find timeout","tool":"ep_find"}')
        task = coerce_task(args.get("task"), args.get("query") or event.get("failure"))
        task.setdefault("objective", str(event.get("failure")))
        calls = [{"kind": "status", "tool": "refresh_runtime_guidance",
                  "args": _with_check({"task": task, "runtime_event": event}, check_id)}]
    elif topic == "kb":
        calls = [{"kind": "kb", "tool": "kb_status", "args": _with_check({}, check_id)}]
    elif topic == "kb_reflect":
        calls = [{"kind": "kb", "tool": "kb_reflect", "args": _with_check({k: v for k, v in options.items() if k == "days"}, check_id)}]
    elif topic == "kb_ledger":
        action = options.get("action") or "read"
        if action not in ("read", "stale_refs", "examples"):
            raise FacadeArgumentError("options.action", "read, stale_refs or examples here; labels, cases and add_example are writes: use ep_write target=kb_ledger")
        calls = [{"kind": "kb", "tool": "kb_ledger", "args": _with_check({**options, "action": action}, check_id)}]
    elif topic == "route":
        query = _text(args.get("query"), "query", allow_empty=False)
        extra["route"] = tool_router.route(query)
        calls = [{"kind": "status", "tool": "memory_check", "args": {"full_prompt": query, **({"check_id": check_id} if check_id else {})}}]
    elif topic == "scenario_gate":
        calls = [{"kind": "status", "tool": "scenario_gate", "args": _with_check(dict(options), check_id)}]
    runs = _run_parallel(backend, calls)
    for run in runs:
        run["returned"] = 1 if run.get("value") and not run.get("error") else 0
    sections, failed = {}, []
    for run in runs:
        if run.get("error") and run["error"] != "module_disabled":
            failed.append(run["tool"])
        sections[run["tool"]] = run.get("value") if run.get("value") is not None else {"error": run.get("error")}
    items = []
    for run in runs:
        if run["tool"] in ("catalog_list", "refresh_runtime_guidance") and run.get("value"):
            items += normalize("catalog_list" if run["tool"] == "catalog_list" else "user_preference", run["value"])
    for n, row in enumerate(items, 1):
        row["n"] = n
    has = bool(sections) or bool(extra.get("contract")) or bool(extra.get("route"))
    outcome = "none" if not has else "partial" if failed else "hit"
    value = {"schema": SCHEMA, "entry": "ep_status", "outcome": outcome, "items": items, "sections": sections,
             "coverage": {"topic": topic, "sources": [r["tool"] for r in runs], "failed": failed, "complete": not failed},
             "next": [{"action": "ep_status", "topic": "runtime", "why": "有一路失败，按运行恢复补查"}] if failed else [],
             "check_id": check_id, **extra, "_channels": _channel_log(runs)}
    if not verbose and topic in ("overview", "coverage"):
        cat = sections.get("catalog_list") or {}
        value["sections"] = {"catalog": cat.get("coverage_totals"), "kb": _kb_status_brief(sections.get("kb_status"))}
        value["items"] = []
    return value


def _kb_status_brief(value):
    if not isinstance(value, dict):
        return value
    keep = ("ok", "status", "mounts", "docs", "doc_count", "index", "last_indexed", "rules", "pending", "error")
    return {k: value[k] for k in keep if k in value} or {"keys": sorted(value)[:20]}


WRITE_TARGETS = {"kb_propose": "kb_propose", "kb": "kb_propose", "proposal": "kb_propose", "propose": "kb_propose",
                 "kb_note": "kb_note", "note": "kb_note", "signal": "kb_note",
                 "kb_ledger": "kb_ledger", "ledger": "kb_ledger"}
# 第二轮：Codex 原先单列的 13 个写入/记录类工具并入 ep_write（按 kind 分流），旧名照常可调。
# 权限照旧：调用方传 authorize(旧工具名)->bool，受治理宿主原先调不到的，经 ep_write 也调不到。
PROCESS_WRITE_TARGETS = {
    "process_draft": "record_agent_process_draft",
    "process_promote": "promote_agent_process_memory",
    "trajectory": "record_agent_trajectory",
    "process_context": "prepare_agent_process_context",
    "process_workspace": "write_agent_process_workspace",
    "process_revalidate": "revalidate_agent_process_memory",
    "process_evaluate": "evaluate_agent_process_memory",
    "process_rollout": "manage_agent_process_rollout",
    "capability_observation": "record_agent_capability_observation",
    "evidence_decision": "record_evidence_decision",
    "task_state": "update_task_state",
    "operation_risk": "review_operation_risk",
    "thread_audit": "audit_thread_history",
}
for _kind, _tool in list(PROCESS_WRITE_TARGETS.items()):
    WRITE_TARGETS[_kind] = _tool
    WRITE_TARGETS[_tool] = _tool
KB_WRITE_TOOLS = ("kb_propose", "kb_note", "kb_ledger")


class FacadePermissionError(PermissionError):
    """ep_write 转调的旧工具不在该宿主的授权集里：适配器按 tool_not_authorized 返回。"""

    def __init__(self, tool: str):
        self.tool = tool
        super().__init__("tool_not_authorized")


def ep_write(args, backend: Backend, *, verbose: bool = False, authorize=None) -> dict:
    args = _check_args(args, WRITE_PARAMS, "ep_write")
    check_id = _text(args.get("check_id"), "check_id").strip() or None
    raw = _text(args.get("target"), "target").strip() or _text(args.get("kind"), "kind").strip()
    target = WRITE_TARGETS.get(raw.lower())
    if not target:
        raise FacadeArgumentError("target", "kb_propose / kb_note / kb_ledger, or a process kind: " + "/".join(PROCESS_WRITE_TARGETS),
                                  '{"target":"kb_note","payload":{"text":"…","kind":"gap"}}')
    if authorize is not None and not authorize(target):
        raise FacadePermissionError(target)
    payload = args.get("payload")
    if not isinstance(payload, dict) or (not payload and target in KB_WRITE_TOOLS):
        raise FacadeArgumentError("payload", f"a non-empty object of {target} parameters (same as the legacy tool)")
    # 过程类写入的 payload 原样转交（与旧工具参数完全相同，check_id 要就放进 payload）
    call_args = _with_check(dict(payload), check_id) if target in KB_WRITE_TOOLS else dict(payload)
    value, error, ms = _timed_call(backend, target, call_args)
    ok = bool(value) and not error and value.get("ok") is not False and not value.get("error")
    item_id = (value or {}).get("kb_id") or (value or {}).get("note_id") or (value or {}).get("path") \
        or (value or {}).get("process_memory_id") or ((value or {}).get("record") or {}).get("process_memory_id") or target
    item = {"id": str(item_id), "kind": "kb" if target in KB_WRITE_TOOLS else "process", "via": target,
            "status": "written" if ok else "rejected"}
    out = {"schema": SCHEMA, "entry": "ep_write", "outcome": "hit" if ok else "none", "items": [item],
           "coverage": {"target": target, "failed": [] if ok else [target], "complete": ok},
           "next": [] if ok else [{"action": "ep_write", "why": "按 result 里的拒绝原因改参数再提交；约束与旧工具完全一致"}],
           "check_id": check_id, "result": value if value is not None else {"error": error},
           "_channels": _channel_log([{"tool": target, "kind": item["kind"], "args": call_args, "ms": ms,
                                       "returned": 1 if ok else 0, "error": error}])}
    return out


def dispatch(name: str, args, backend: Backend, *, verbose: bool = False, surface: dict | None = None,
             contract_text: str = "", research_exists=None, signals=None, authorize=None) -> dict:
    if name == "ep_find":
        return ep_find(args, backend, verbose=verbose, signals=signals)
    if name == "ep_read":
        return ep_read(args, backend, verbose=verbose, research_exists=research_exists)
    if name == "ep_status":
        return ep_status(args, backend, verbose=verbose, surface=surface, contract_text=contract_text)
    if name == "ep_write":
        return ep_write(args, backend, verbose=verbose, authorize=authorize)
    raise ValueError("unknown tool")

