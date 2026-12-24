"""EP Knowledge Plane (知识平面).

A read-mostly retrieval plane over human-curated Markdown folders ("mounts").
It is deliberately separate from the memory plane:

* Files on disk (Git-versioned) stay the single source of truth.
* Nothing indexed here is ever sent to fact extraction, preference fusion or
  mental models; every result carries ``plane: "knowledge"``.
* The only writes are: proposals into the primary mount's ``inbox/``, review
  moves inbox -> wiki / inbox/rejected (always as a Git commit that passes the
  mount's own pre-commit hook), and this plane's own config/state files.

All public entry points go through :func:`dispatch` so the Console route and the
MCP tools share one code path and one audit log.
"""
from __future__ import annotations

import datetime as _dt

try:
    from .quiet_failures import note as _note_quiet
except ImportError:  # some command-line tools import this directory's modules without the package
    from quiet_failures import note as _note_quiet  # type: ignore
try:
    from . import ep_time as _ep_time
except ImportError:  # 被当作顶层模块直接加载时
    import importlib.util as _ilu
    import os
    _spec = _ilu.spec_from_file_location("ep_time", os.path.join(os.path.dirname(os.path.abspath(__file__)), "ep_time.py"))
    _ep_time = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(_ep_time)
try:
    from . import eval_stats as _eval_stats
    from . import state_json as _state_json
except ImportError:  # 被当作顶层模块直接加载时
    import importlib.util as _ilu
    import os
    _spec = _ilu.spec_from_file_location("eval_stats", os.path.join(os.path.dirname(os.path.abspath(__file__)), "eval_stats.py"))
    _eval_stats = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(_eval_stats)
    _spec = _ilu.spec_from_file_location("state_json", os.path.join(os.path.dirname(os.path.abspath(__file__)), "state_json.py"))
    _state_json = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(_state_json)
try:
    from . import kb_roles as _kb_roles
except ImportError:  # 被当作顶层模块直接加载时
    import importlib.util as _ilu
    import os
    _spec = _ilu.spec_from_file_location("kb_roles", os.path.join(os.path.dirname(os.path.abspath(__file__)), "kb_roles.py"))
    _kb_roles = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(_kb_roles)
try:
    from . import kb_intake as _kb_intake
except ImportError:  # 被当作顶层模块直接加载时
    import importlib.util as _ilu
    import os
    _spec = _ilu.spec_from_file_location("kb_intake", os.path.join(os.path.dirname(os.path.abspath(__file__)), "kb_intake.py"))
    _kb_intake = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(_kb_intake)
try:
    from . import platform_lock as _platform_lock
except ImportError:  # 被当作顶层模块直接加载时
    import importlib.util as _ilu
    import os
    _spec = _ilu.spec_from_file_location("platform_lock", os.path.join(os.path.dirname(os.path.abspath(__file__)), "platform_lock.py"))
    _platform_lock = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(_platform_lock)
import contextlib
import fnmatch
import functools
import hashlib
import http.client
import tempfile
import json
import sys
import math
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

HOME = Path.home()
STATE_ROOT = Path(os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or HOME / ".evolving-profile")
KP_ROOT = STATE_ROOT / "knowledge-plane"
CONFIG_PATH = KP_ROOT / "config.json"
INDEX_PATH = KP_ROOT / "index.sqlite"
AUDIT_PATH = KP_ROOT / "audit.jsonl"
GOLDEN_PATH = KP_ROOT / "golden.json"
REGRESSION_CANDIDATES_PATH = KP_ROOT / "regression-candidates.jsonl"
CONFIG_HISTORY_PATH = KP_ROOT / "config-history.jsonl"  # 配置类提案采纳前后的快照，供撤销还原
NOTES_DIR = "inbox/notes/"  # 提案的采纳前讲解（随提案进 Git）
ARCHIVE_DIR = "meta/提案档案/"  # 采纳或拒绝后讲解归档于此，供复盘
NOTES_LOG = "meta/元认知待改进.jsonl"  # 用户纠正、说明书没覆盖、规则与实际冲突：飞轮的一手信号（进 Git）
NOTE_KINDS = {"correction": "用户纠正", "gap": "没覆盖到", "conflict": "与实际冲突", "praise": "用户认可"}  # 撤销过的生效：等人改写成黄金题，不自动入题
GOLDEN_RESULTS_PATH = KP_ROOT / "golden-results.jsonl"
REVIEW_STATE_PATH = KP_ROOT / "review-state.json"
SCHEMA = "evolving-profile.knowledge-plane.v1"
PLANE = "knowledge"

DEFAULT_SECRET_PATTERNS = [
    r"sk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}",
    r"AIza[0-9A-Za-z_-]{35}",
    r"gh[pousr]_[A-Za-z0-9]{30,}",
    r"xox[abprs]-[A-Za-z0-9-]{10,}",
    r"AKIA[0-9A-Z]{16}",
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
]

LOW_CONF_VECTOR = 0.38  # 前 5 条最高向量相似度低于此值记为低置信；见 search() 里的标定说明


DEFAULT_CONFIG: dict[str, Any] = {
    "schema": SCHEMA,
    "enabled": True,
    # 挂载点是每个安装自己的内容，默认为空：在控制台「知识库 → 挂载点」里添加，存在本机的配置里，不随代码发布。
    # 每个挂载点的字段：
    #   id / name / path / role(primary|reference) / enabled / include / exclude / readonly_dirs / health_cmd
    #   rules_docs（这个库自己的规矩）/ skill / native_search / write_mode(inbox_review|own_process)
    #   triggers（钩子点名用的词，“A+B”为组合词）/ write_note（告诉 Agent 怎么写回这个库）
    "mounts": [],
    # 口语别名覆写表：[{mount, path, aliases: [...]}]，不改原文件；用配置提案的 alias_set 维护
    "aliases": [],
    # 外部库派生状态覆写表：[{mount, path 或 glob, status, volatility, note}]，见 _overrides()
    "overrides": [],
    # 治理层开关与阈值（I1–I8、I11），默认值与说明见 lib/kb_governance.py 的 GOV_DEFAULTS；不写这一项等于全部取默认
    "governance": {},
    # 元认知文档按角色登记（说明书 guide、防退化通则 anti_regression、extra_meta_docs、evidence_docs）。
    # 不写等于按文档 frontmatter 的 kb_role 与约定自动解析，见 lib/kb_roles.py；`ep kb-roles` 查看结果。
    "roles": {},
    # 冷启动挖摩擦（mine-friction.py）：rule_hints 覆盖自动派生的条目线索，strong_terms 补充强词
    "friction": {},
    # 自动复盘（lib/kb_auto_reflect.py）：摩擦信号攒够后自动起草按条修订、交另一家模型互审、过机械闸门后直接生效，
    # 人只保留撤销。不写这一项等于全部取 DEFAULTS（默认开）；关掉写 {"enabled": false}。
    "auto_reflect": {},
    # 请求类型路由：命中 patterns（“A+B”为组合词）且不含 exclude 时，提示先读 read 里的方法论文档。
    # 例：{"id": "explain", "name": "讲解知识", "patterns": [...], "exclude": [...],
    #      "read": [{"mount": "my-kb", "path": "...", "section": "..."}], "note": "..."}
    "intents": [],
    "retrieval": {
        "backend": "ep",
        "lexical_enabled": True,
        "vector_enabled": True,
        "lexical_weight": 0.45,
        "vector_weight": 0.55,
        "fusion": "zscore",  # zscore：文档级标准化加权（默认）；rrf：旧的按名次融合
        "vector_pool": 1500,
        "top_k": 8, "auto_refresh_seconds": 60,
        "chunks_per_doc": 1,
        # 只看“最好的一块”会让长文档占便宜（块多，总有一块碰巧像）。再加两路整篇级信号，都是 0 = 关：
        # title_weight：问题里的词有多少（按稀有度加权，0–1）出现在标题和别名里；doc_vector_weight：问题与整篇平均向量的相似度（z 分数）
        "title_weight": 1.0, "doc_vector_weight": 0.3,
        # 检索边界：原始材料（raw/）归档降权，已过期文档默认不出。
        # 草稿不降权：draft 在主库里的意思是“单一来源”，不是“没写完”；外部库不标状态、按 1.0 计，
        # 只罚主库会让整理好的文章系统性排在外部库的原始报告后面。真正没入库的提案（inbox/）才降权，被拒绝的不出。
        "draft_weight": 1.0, "inbox_weight": 0.85, "archive_weight": 0.5, "archive_globs": ["raw/**"],
        "hide_statuses": ["stale", "superseded"], "hide_globs": ["inbox/rejected/**"],
        # 原始材料和由它整理出的文章（sources 里写了它的路径）同时命中时，文章排前面；文章得分低于原文的这个比例就不动。0 = 关
        "distilled_first": 0.6,
        # 几篇命中的是几乎相同的段落（同一篇讲稿收进多个合集）时只让最前的一篇占名次，其余路径写进它的 also_in。0 = 关
        "copy_overlap": 0.8,
        "min_score": 0.0,
        "low_conf_vector": LOW_CONF_VECTOR,  # 前 5 条最高向量相似度低于它就标“低置信”，只提示不拦
        "token_budget": 4000,
        "chunk_chars": 900,
        "max_file_bytes": 2_000_000,
        "embedding_model": "",
    },
    "routing": {
        "auto_in_recall": False,
        "allowed_hosts": ["claude", "codex", "antigravity", "workbuddy", "trae", "doubao", "hermes", "ep", "console"],
        "host_mounts": {},
    },
    "write": {
        "inbox_dir": "inbox/",
        "rejected_dir": "inbox/rejected/",
        "accept_dir": "wiki/",
        "prefixes": {"claude": "claude-", "codex": "codex-", "antigravity": "agy-", "workbuddy": "workbuddy-", "trae": "trae-",
                     "doubao": "doubao-", "hermes": "hermes-", "ep": "ep-", "console": "console-"},
        "require_reject_reason": True,
        "auto_commit": True,
        "auto_accept": True,  # 提案自动生效（仍经密钥检测与提交前体检；24 小时内可撤销）
        # 人工闸门：True 时，改“规则的规则”（宪章、说明书、通则、门禁脚本）和配置类提案要等人在控制台点采纳。
        # 默认关（用户决定，2026-12-16：信任 AI 的沉淀判断，不设人工闸门）。关掉后这些提案同样自动生效，
        # 仍保留：采纳前讲解、密钥与不可见字符检测、体检、生效后自动回归、可撤销。绕开提案直接改文件仍会被提交护栏拦下。
        "control_plane_gate": False,
        # 沉淀入库前的程序检查（lib/kb_intake.py）：没读说明书、没留回执、没交原文核对的，写入前拦下并一次列全缺什么
        "intake_gate": True,
        # 证据闸门：不设人工闸门之后，往元认知文档里“新增”条目要过的门槛（收窄、合并、停用不设门槛：
        # 多一条规则会稀释所有旧规则，少一条不会）。独立证据单位 = 同一宿主同一天，一天里纠正十次也只算一次；
        # 分数 = 每个单位里最重那条信号的权重之和（用户纠正 / 显式标记 2，事后改写 1，AI 自检 0.5）。
        # 过线条件：分数 ≥ add_min_score 且跨 ≥ add_min_days 天；或跨 ≥2 个宿主且分数 ≥ cross_host_min_score；
        # 或补丁标 severity=hard 且有一条锚在用户原话上的信号（硬底线，一次即改）。依据：信号归因与记忆巩固的调研（证据单位按“宿主 × 天”计，单次纠正不立新规）。
        "evidence_gate": {"enabled": True, "add_min_score": 3.0, "add_min_days": 2, "cross_host_min_score": 2.0},
        "rule_budget": 40,  # 每份元认知文档现行条目上限；到顶后新增一条必须同批合并或停用一条。0 = 不限
        "commit_prefix": "kb(review):",
        "undo_window_hours": 24,
    },
    "schedule": {
        "index_refresh": "04:30",
        "lint": "04:40",
        "inbox_alert_count": 10,
        "inbox_alert_days": 7,
        "launchd_label": "com.evolving-profile.kb-refresh",
        "launchd_log": str(HOME / "Library/Logs/kb-qmd-refresh.log"),
    },
    "privacy": {
        "secret_patterns": DEFAULT_SECRET_PATTERNS,
        "never_index": [],
        "log_query_text": True,
        "log_retention_days": 90,
    },
    "integrity": {
        "global_entries": [
            str(HOME / ".claude/CLAUDE.md"),
            str(HOME / ".codex/AGENTS.md"),
            str(HOME / ".gemini/config/GEMINI.md"),
        ],
        "global_entry_marker": "",
        "backup_dirs": [],
        "milestones": [],
    },
}


# --------------------------------------------------------------------------- utils

def _now() -> str:
    return _dt.datetime.now().astimezone().isoformat(timespec="seconds")


def _ensure_root() -> None:
    KP_ROOT.mkdir(parents=True, exist_ok=True)


def _deep_merge(base: dict, patch: dict) -> dict:
    out = dict(base)
    for key, value in (patch or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def load_config(for_update: bool = False) -> dict:
    """for_update：接着要整份写回时用。文件在但读不出来就报错，不拿默认值覆盖用户的挂载与权重。"""
    _ensure_root()
    stored = (_state_json.read_for_update if for_update else _state_json.read)(CONFIG_PATH, {})
    if isinstance(stored, dict) and stored:
        cfg = _deep_merge(DEFAULT_CONFIG, stored)
        if isinstance(stored.get("mounts"), list):
            cfg["mounts"] = stored["mounts"]
        return cfg
    return json.loads(json.dumps(DEFAULT_CONFIG))


def _save_config(cfg: dict) -> None:
    _ensure_root()
    _state_json.write(CONFIG_PATH, cfg)


def audit(kind: str, action: str, **fields: Any) -> None:
    _ensure_root()
    row = {"at": _now(), "kind": kind, "action": action, **fields}
    with AUDIT_PATH.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def _read_jsonl(path: Path, limit: int = 20000) -> list[dict]:
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines()[-limit:]:
        try:
            value = json.loads(line)
            if isinstance(value, dict):
                rows.append(value)
        except ValueError:
            continue
    return rows


# --------------------------------------------------------------------------- 写入互斥与中断恢复
# 提案、采纳、拒绝、撤销都是“读目标 → 改文件 → 提交”。多个宿主的 MCP 进程、控制台轮询和检索前的刷新会同时做这些事：
# 不互斥时，后写的整篇正文盖掉先写的修订，或者同一份提案被两边各采纳一半。
WRITE_LOCK_WAIT_S = 120.0
_write_rlock = threading.RLock()
_write_depth = 0


class WriteBusy(ValueError):
    """另一个进程正在写知识库，等了 WRITE_LOCK_WAIT_S 还没轮到。"""


@contextlib.contextmanager
def _write_lock(wait: float | None = None):
    global _write_depth
    wait = WRITE_LOCK_WAIT_S if wait is None else wait
    if not _write_rlock.acquire(timeout=max(wait, 0)):
        raise WriteBusy("kb_write_busy:另一个写入还没结束，本次没有写入，稍后原样重试")
    try:
        if _write_depth:  # 同一线程里的内层调用（提案 → 自动生效 → 采纳）
            yield
            return
        _ensure_root()
        lock = _platform_lock.file_lock(KP_ROOT / "write.lock", timeout_seconds=wait)
        try:
            lock.__enter__()
        except TimeoutError:
            raise WriteBusy("kb_write_busy:另一个写入还没结束，本次没有写入，稍后原样重试") from None
        _write_depth += 1
        try:
            _recover_interrupted()
            yield
        finally:
            _write_depth -= 1
            lock.__exit__(None, None, None)
    finally:
        _write_rlock.release()


def _exclusive(fn):
    @functools.wraps(fn)
    def inner(*args, **kwargs):
        with _write_lock():
            return fn(*args, **kwargs)
    return inner


def _write_text(path: Path, text: str) -> None:
    """整份替换：中途断电时看到的是旧文件或新文件，不会是半份。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name[:40]}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o644)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _inflight_path() -> Path:
    return KP_ROOT / "write-inflight.json"


@contextlib.contextmanager
def _undo_if_killed(root: Path, paths: list):
    """动文件之前记下它们的原文，做完（提交成功或已自行还原）后删掉。进程死在中间时，下一个写入者据此退回原样重做。"""
    files = {str(root / p): None for p in paths}
    for name in files:
        if Path(name).exists():
            files[name] = Path(name).read_text(encoding="utf-8", errors="surrogateescape")
    _write_text(_inflight_path(), json.dumps({"at": time.time(), "root": str(root), "files": files,
                                              "head": _git(str(root), "rev-parse", "HEAD").stdout.strip()}))
    try:
        yield
    except BaseException:
        _recover_interrupted()
        raise
    _inflight_path().unlink(missing_ok=True)


def _recover_interrupted() -> None:
    path = _inflight_path()
    if not path.exists():
        return
    try:
        job = json.loads(path.read_text(encoding="utf-8"))
        root, files, at = Path(job["root"]), job["files"], float(job["at"])
    except (OSError, ValueError, KeyError, TypeError):  # 记录是整份替换写的，读不出来说明还没开始动文件
        path.unlink(missing_ok=True)
        return
    rels = [os.path.relpath(name, root) for name in files if Path(name).is_relative_to(root)]
    # 提交已经落地（死在收尾阶段）：这些文件已随某个新提交进库，没有要退的
    done = bool(_git(str(root), "log", "--format=%h", f"{job.get('head')}..HEAD", "--", *rels).stdout.strip())
    restored, kept = [], []
    for name, text in ({} if done else files).items():
        target = Path(name)
        now = target.read_text(encoding="utf-8", errors="surrogateescape") if target.exists() else None
        if now == text:
            continue
        if now is not None and target.stat().st_mtime > at + 180:  # 之后又被人改过：不动它
            kept.append(name)
            continue
        if text is None:
            target.unlink()
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(f".{target.name[:40]}.{os.getpid()}.tmp")
            tmp.write_text(text, encoding="utf-8", errors="surrogateescape")
            os.replace(tmp, target)
        restored.append(name)
    if not done:
        known = [rel for rel in rels if _known_to_git(root, rel)]
        if known:
            _git(str(root), "reset", "-q", "--", *known)
    path.unlink(missing_ok=True)
    audit("write", "interrupted_write_recovered", committed=done, restored=len(restored), kept=kept)


GIT_BUSY_WAITS = (0.5, 1.5, 3.0)  # 别的程序（Obsidian 同步、用户自己）正在提交时等一会儿再试


def _git_busy(text: str) -> bool:
    return ".lock': File exists" in text or "Another git process seems to be running" in text


GIT_STALE_LOCK_S = 1800


def _clear_dead_git_lock(text: str) -> bool:
    """git 被杀或断电会留下 index.lock，此后每次提交都“正忙”，知识库从此写不进去。

    只清半小时以上、且没有 git 进程正停在这个仓库里时的锁（查不了进程就不清）。"""
    m = re.search(r"Unable to create '(.+?\.lock)': File exists", text or "")
    if not m:
        return False
    lock = Path(m.group(1))
    try:
        age = time.time() - lock.stat().st_mtime
        if age < GIT_STALE_LOCK_S:
            return False
        repo = os.path.realpath(str(lock).split("/.git/")[0])
        seen = subprocess.run(["lsof", "-a", "-c", "git", "-d", "cwd", "-Fn"], capture_output=True, text=True, timeout=10)
        if seen.stderr.strip() or any(os.path.realpath(line[1:]).startswith(repo) for line in seen.stdout.splitlines() if line.startswith("n")):
            return False
        lock.unlink()
    except (OSError, subprocess.SubprocessError):
        return False
    audit("write", "dead_git_lock_removed", path=str(lock), age_s=int(age))
    return True


# 这些命令正常不会失败，调用方大多只看输出：失败时输出是空的，看起来就像“没有历史”“没有未提交的改动”。
# rev-parse、cat-file、ls-files、config 和 show <提交>:<路径> 用失败来回答“不存在”；commit、revert 的调用方自己处理。
_GIT_MUST_WORK = {"log", "status", "add", "reset", "rev-list", "ls-tree", "show"}
_GIT_NORMAL_REFUSAL = ("does not have any commits yet", "not a git repository", "bad default revision 'HEAD'")


def _note_git_failure(args: tuple, res: subprocess.CompletedProcess) -> None:
    if res.returncode == 0 or not args or args[0] not in _GIT_MUST_WORK:
        return
    if args[0] == "show" and any(":" in a for a in args[1:] if not a.startswith("-")):
        return
    if any(text in (res.stderr or "") for text in _GIT_NORMAL_REFUSAL):
        return
    _note_quiet(f"knowledge_plane.git_{args[0]}", RuntimeError(f"exit {res.returncode}: {(res.stderr or '').strip()[:140]}"))


def _git_run(mount_path: str, *args: str, timeout: int = 30, env_extra: dict | None = None) -> subprocess.CompletedProcess:
    env = {**os.environ, "LC_ALL": "C", **(env_extra or {})}
    for wait in (*GIT_BUSY_WAITS, None):
        res = subprocess.run(["git", "-c", "core.quotePath=false", "-C", mount_path, *args],
                             capture_output=True, text=True, timeout=timeout, env=env)
        if res.returncode == 0 or not _git_busy(res.stderr):
            return res
        if wait is None:
            break
        time.sleep(wait)
    if _clear_dead_git_lock(res.stderr):
        res = subprocess.run(["git", "-c", "core.quotePath=false", "-C", mount_path, *args],
                             capture_output=True, text=True, timeout=timeout, env=env)
    return res


def _git(mount_path: str, *args: str, timeout: int = 30, env_extra: dict | None = None) -> subprocess.CompletedProcess:
    res = _git_run(mount_path, *args, timeout=timeout, env_extra=env_extra)
    _note_git_failure(args, res)
    return res


# 控制面禁区锁的人工放行变量（与主库 meta/scripts/kb_guard_rules.py 的 UNLOCK_ENV 一致）。
# 开着人工闸门（write.control_plane_gate）时，只有人在控制台点击（host == "console"）才带上；
# 闸门关着（默认）时，EP 自己的提案流水线就是受信任的写入通道，所有经它的提交都带上。
CONTROL_UNLOCK_ENV = "KB_CONTROL_UNLOCK"


def _human_gate(cfg: dict | None = None) -> bool:
    return bool(((cfg or load_config()).get("write") or {}).get("control_plane_gate", False))


def _unlock_env(host: str) -> dict | None:
    return {CONTROL_UNLOCK_ENV: "1"} if host == "console" or not _human_gate() else None


def _mount(cfg: dict, mount_id: str | None) -> dict:
    mounts = cfg.get("mounts") or []
    if mount_id:
        for m in mounts:
            if m.get("id") == mount_id:
                return m
        raise ValueError(f"unknown_mount:{mount_id}")
    for m in mounts:
        if m.get("role") == "primary":
            return m
    if mounts:
        return mounts[0]
    raise ValueError("no_mount_configured")


def _primary(cfg: dict) -> dict:
    return _mount(cfg, None)


def _match(rel: str, pattern: str) -> bool:
    if pattern.endswith("/**"):
        prefix = pattern[:-3].lstrip("*/")
        return rel.startswith(prefix + "/") or f"/{prefix}/" in f"/{rel}"
    if pattern.startswith("**/"):
        return fnmatch.fnmatch(rel, pattern) or fnmatch.fnmatch(Path(rel).name, pattern[3:])
    return fnmatch.fnmatch(rel, pattern)


def _included(rel: str, mount: dict, cfg: dict) -> tuple[bool, str]:
    parts = rel.split("/")
    if any(p.startswith(".") for p in parts):
        return False, "hidden"
    for pat in (mount.get("exclude") or []) + (cfg.get("privacy", {}).get("never_index") or []):
        if _match(rel, pat):
            return False, f"exclude:{pat}"
    includes = mount.get("include") or ["**/*.md"]
    for pat in includes:
        if _match(rel, pat) or fnmatch.fnmatch(Path(rel).name, pat.split("/")[-1]):
            return True, ""
    return False, "not_included"


def _walk(mount: dict, cfg: dict):
    root = Path(mount["path"]).expanduser()
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = os.path.relpath(dirpath, root)
        rel_dir = "" if rel_dir == "." else rel_dir
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        for name in filenames:
            rel = f"{rel_dir}/{name}" if rel_dir else name
            ok, reason = _included(rel, mount, cfg)
            yield root / rel, rel, ok, reason


FM_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n?", re.S)


def parse_frontmatter(text: str) -> tuple[dict, str]:
    m = FM_RE.match(text)
    if not m:
        return {}, text
    data: dict[str, Any] = {}
    key = None
    for raw in m.group(1).splitlines():
        line = raw.split(" #", 1)[0].rstrip() if not raw.strip().startswith("- ") else raw.rstrip()
        if not line.strip():
            continue
        if line.lstrip().startswith("- ") and key:
            if data.get(key) is None:  # "sources:" 后面换行接列表项
                data[key] = []
            if isinstance(data[key], list):
                data[key].append(line.strip()[2:].strip().strip("'\""))
            continue
        if ":" in line and not line.startswith(" "):
            key, value = line.split(":", 1)
            key = key.strip()
            value = value.strip()
            if value in ("", "[]"):
                data[key] = [] if value == "[]" else None
            else:
                data[key] = value.strip("'\"")
    for k, v in list(data.items()):
        if v is None:
            data[k] = []
    return data, text[m.end():]


LINK_RE = re.compile(r"\[\[([^\]|#\\]+)")
CODE_RE = re.compile(r"```.*?```|~~~.*?~~~|`[^`\n]*`", re.S)


def _strip_code(text: str) -> str:
    """Links and kb_ids written as examples inside code are not real references (same rule as kb_lint)."""
    return CODE_RE.sub(" ", text)
KBID_RE = re.compile(r"\bkb-[0-9a-z]+(?:-[0-9a-z]+)+\b")
_STOP = {"the", "and", "for", "with", "that", "this", "from", "are", "was", "的", "了", "是"}


def terms(text: str) -> list[str]:
    raw = re.findall(r"[a-zA-Z][a-zA-Z0-9_.-]{1,}|[0-9]+(?:\.[0-9]+)?|[㐀-鿿]+", (text or "").casefold())
    out: list[str] = []
    for tok in raw:
        if tok in _STOP:
            continue
        if re.fullmatch(r"[㐀-鿿]+", tok):
            if len(tok) == 1:
                out.append(tok)
            else:
                out.extend(tok[i:i + 2] for i in range(len(tok) - 1))
        else:
            out.append(tok)
    return out


def _chunks(body: str, size: int) -> list[tuple[str, str]]:
    sections: list[tuple[str, list[str]]] = [("", [])]
    for line in body.splitlines():
        if re.match(r"^#{1,4}\s+", line):
            sections.append((line.lstrip("#").strip(), [line]))
        else:
            sections[-1][1].append(line)
    out: list[tuple[str, str]] = []
    for heading, lines in sections:
        text = "\n".join(lines).strip()
        if not text:
            continue
        while len(text) > size:
            cut = text.rfind("\n", 0, size)
            cut = cut if cut > size // 3 else size
            out.append((heading, text[:cut].strip()))
            text = text[cut:].strip()
        if text:
            out.append((heading, text))
    return out


LINKS_ONLY_HEADINGS = {"关系", "相关", "相关文章"}


def _index_chunks(body: str, size: int) -> list[tuple[str, str]]:
    """进检索的分块。“关系”一节全是别的文章名：进了检索，搜 A 时提到 A 的 B 会排到 A 前面，所以不收（原文、链接图照旧）。"""
    parts = _chunks(body, size)
    return [p for p in parts if p[0].strip() not in LINKS_ONLY_HEADINGS] or parts


def _est_tokens(text: str) -> int:
    cjk = len(re.findall(r"[㐀-鿿]", text))
    return int(cjk * 0.7 + (len(text) - cjk) / 4) + 1


def _flags_immutable(path: Path) -> bool:
    try:
        return bool(os.stat(path).st_flags & stat.UF_IMMUTABLE)
    except (OSError, AttributeError):
        return False


# --------------------------------------------------------------------------- index

def _db() -> sqlite3.Connection:
    _ensure_root()
    conn = sqlite3.connect(INDEX_PATH, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS docs(
          id INTEGER PRIMARY KEY, mount TEXT, rel TEXT, kb_id TEXT, title TEXT, type TEXT, status TEXT,
          sources TEXT, tags TEXT, mtime REAL, sha TEXT, size INTEGER, outlinks TEXT, kbrefs TEXT,
          has_fm INTEGER, indexed_at TEXT, UNIQUE(mount, rel));
        CREATE TABLE IF NOT EXISTS chunks(
          id INTEGER PRIMARY KEY, doc_id INTEGER, ord INTEGER, heading TEXT, text TEXT, ntok INTEGER, nterms INTEGER, vec BLOB);
        CREATE TABLE IF NOT EXISTS postings(term TEXT, chunk_id INTEGER, tf INTEGER);
        CREATE INDEX IF NOT EXISTS postings_term ON postings(term);
        CREATE INDEX IF NOT EXISTS chunks_doc ON chunks(doc_id);
        CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
        """
    )
    if "aliases" not in {r[1] for r in conn.execute("PRAGMA table_info(docs)")}:
        conn.execute("ALTER TABLE docs ADD COLUMN aliases TEXT DEFAULT ''")
    if "volatility" not in {r[1] for r in conn.execute("PRAGMA table_info(docs)")}:
        conn.execute("ALTER TABLE docs ADD COLUMN volatility TEXT DEFAULT ''")
    return conn


DOC_STATUSES = ("draft", "active", "stale", "superseded")
DOC_VOLATILITY = ("high", "medium", "low", "timeless")


def _fm_derive(mount: dict, fm: dict, kind: str) -> str:
    """外部库不按本库的字段写 frontmatter：按挂载点的 fm_map 从它自己的字段里派生状态 / 易变性，不改原文件。

    fm_map 形如 {"volatility": {"field": "时效性", "rules": [["易过期", "high"], ["稳定", "low"]]}}：
    取该字段的值，按顺序找第一条“包含这段文字”的规则。派生值永远排在文档自己写的标准字段和人工覆写之后。
    """
    spec = (mount.get("fm_map") or {}).get(kind) or {}
    raw = str(fm.get(str(spec.get("field") or "")) or "")
    if not raw:
        return ""
    allowed = DOC_STATUSES if kind == "status" else DOC_VOLATILITY
    for rule in spec.get("rules") or []:
        if isinstance(rule, (list, tuple)) and len(rule) == 2 and str(rule[0]) in raw and rule[1] in allowed:
            return str(rule[1])
    return ""


def _override_for(cfg: dict, mount_id: str, rel: str) -> dict:
    """人工覆写表（EP 配置里的 overrides）：精确路径优先，其次按书写顺序取第一条匹配的通配。"""
    rows = [o for o in cfg.get("overrides") or [] if isinstance(o, dict) and o.get("mount") == mount_id and o.get("path")]
    exact = next((o for o in rows if o["path"] == rel), None)
    return exact or next((o for o in rows if any(ch in o["path"] for ch in "*?") and _match(rel, o["path"])), {})


# 合并账本会把提案标题自动记成目标文档的别名。标题若是“这次改了什么”而不是“这篇讲什么”，
# 记进去只会让一批文档共享同样的噪音词（如“补上报告原文”），互相抢名次，所以登记时就不收（kb_governance._alias_add）。
CHANGE_NOTE_RE = re.compile(r"补上|补充|补一|注明|写明|更正|改成|改为|改写|挂入口|修订[:：]|归档在|按条修订|复查|修复|删掉|删去|互链|收窄|去重|补现场|补按|补两|补三|[:：]补")


def _fire(mechanism_id: str) -> None:
    """机制触发计数（lib/mechanism_fires）；是否改变结果由知识库自己的 audit 账本回答，这里只记触发。"""
    if not mechanism_id:
        return
    try:
        from lib.mechanism_fires import fire
        fire(mechanism_id)
    except Exception as quiet_exc:  # noqa: BLE001
        _note_quiet("knowledge_plane._fire", quiet_exc)


def is_change_note(title: str) -> bool:
    return bool(CHANGE_NOTE_RE.search(str(title or "")))


def _alias_map(cfg: dict) -> dict:
    """口语别名覆写表：{(mount, path): [别名…]}。存在 EP 配置里，不改原文件（外部库保持只读）。"""
    out: dict = {}
    for a in cfg.get("aliases") or []:
        if isinstance(a, dict) and a.get("mount") and a.get("path"):
            out[(a["mount"], a["path"])] = [str(x).strip() for x in (a.get("aliases") or []) if str(x).strip()]
    return out


def _meta_get(conn, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def _meta_set(conn, key: str, value: str) -> None:
    conn.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


def _embedding_model_path(cfg: dict) -> str:
    configured = (cfg.get("retrieval") or {}).get("embedding_model") or ""
    if configured:
        return configured
    try:
        settings = json.loads((STATE_ROOT / "config/runtime-settings.json").read_text(encoding="utf-8"))
        model = (settings.get("retrieval_models") or {}).get("embedding") or {}
        return str(model.get("local_path") or model.get("model") or "")
    except Exception as quiet_exc:
        _note_quiet("knowledge_plane._embedding_model_path", quiet_exc, expected=(FileNotFoundError,))
        return ""


_MODEL_CACHE: dict[str, Any] = {}
# 每个宿主会话各有一个 MCP 进程；查一次知识库就把约 330 MB 的向量模型留在进程里，直到会话结束。
# 闲置一段时间后释放，下次再查重新加载（权重已在系统文件缓存里，通常不到 1 秒）。0 = 不释放。
_MODEL_LOCK = threading.RLock()
_MODEL_IDLE_SECONDS = float(os.environ.get("EVOLVING_PROFILE_KB_MODEL_IDLE_SECONDS") or 60)
_MODEL_TIMER: threading.Timer | None = None


def _release_models() -> None:
    with _MODEL_LOCK:  # 编码期间持锁，所以不会释放正在用的模型
        while _MODEL_CACHE:
            _, model = _MODEL_CACHE.popitem()
            close = getattr(model, "close", None)
            if callable(close):
                close()
            del model
    import gc
    gc.collect()


def _arm_model_release() -> None:
    global _MODEL_TIMER
    if _MODEL_IDLE_SECONDS <= 0:
        return
    with _MODEL_LOCK:
        if _MODEL_TIMER is not None:
            _MODEL_TIMER.cancel()
        _MODEL_TIMER = threading.Timer(_MODEL_IDLE_SECONDS, _release_models)
        _MODEL_TIMER.daemon = True
        _MODEL_TIMER.start()


def _encode_by_api(texts: list[str], path: str, kind: str) -> list[list[float]] | None:
    """检索服务已常驻同一个 EmbeddingGemma：请它代算，本进程（每个会话一个 MCP）不必再各装一份约 0.4GB。
    提示格式与 1500 字截断两边相同，结果逐位一致；服务没开、模型不同或出错时返回 None，退回本进程加载。"""
    import urllib.request
    base = os.environ.get("EP_KB_ENCODER_URL", "http://127.0.0.1:12088").rstrip("/")
    if not base or Path(path).name != "embeddinggemma-300M-Q8_0.gguf":
        return None
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    out: list[list[float]] = []
    try:
        for start in range(0, len(texts), 32):
            body = json.dumps({"model": "semantic_v2", "kind": "query" if kind == "query" else "document",
                               "texts": texts[start:start + 32]}).encode("utf-8")
            req = urllib.request.Request(base + "/internal/encode", data=body, headers={"Content-Type": "application/json"})
            with opener.open(req, timeout=15 if kind == "query" else 60) as res:  # 服务可能正在装载模型：等它，好过自己再装一份
                out.extend(json.loads(res.read())["vectors"])
    except Exception as quiet_exc:
        _note_quiet("knowledge_plane._encode_by_api", quiet_exc)
        return None
    return out if len(out) == len(texts) else None


def _encode_gguf(texts: list[str], path: str, kind: str) -> Any:
    """GGUF 向量模型（如 EmbeddingGemma）：用 llama.cpp 本地推理，完全离线。
    EmbeddingGemma 要求固定提示格式：查询用 “task: search result | query: …”，文档用 “title: none | text: …”。"""
    import numpy as np  # type: ignore
    path = str(Path(path).expanduser())
    if path not in _MODEL_CACHE:
        shared = _encode_by_api(texts, path, kind)
        if shared is not None:
            return np.asarray(shared, dtype="float32")
        from llama_cpp import Llama  # type: ignore
        _MODEL_CACHE[path] = Llama(model_path=path, embedding=True, n_ctx=2048, n_batch=2048, n_ubatch=2048,
                                   n_gpu_layers=-1, verbose=False)
    llm = _MODEL_CACHE[path]
    gemma = "gemma" in Path(path).name.lower()
    if gemma:
        batch = [("task: search result | query: " if kind == "query" else "title: none | text: ") + t[:1500] for t in texts]
    else:
        batch = [("query: " if kind == "query" else "passage: ") + t[:1500] for t in texts]
    vecs = np.asarray([llm.embed(t, normalize=True) for t in batch], dtype="float32")
    return vecs


def _encode(texts: list[str], cfg: dict, kind: str) -> Any:
    with _MODEL_LOCK:
        try:
            return _encode_loaded(texts, cfg, kind)
        finally:
            _arm_model_release()


def _encode_loaded(texts: list[str], cfg: dict, kind: str) -> Any:
    name = _embedding_model_path(cfg)
    if not name:
        raise RuntimeError("embedding_not_configured")
    if str(name).lower().endswith(".gguf"):
        return _encode_gguf(texts, name, kind)
    prefix = "query: " if kind == "query" else "passage: "
    batch = [prefix + t[:1500] for t in texts]
    onnx_path = Path(name) / "onnx/model.onnx"
    if onnx_path.exists():
        # Local snapshot ships ONNX weights only: run it directly, fully offline.
        import numpy as np  # type: ignore
        if name not in _MODEL_CACHE:
            os.environ.setdefault("ORT_DISABLE_TELEMETRY", "1")  # read at load; it ships a usage uploader
            import onnxruntime as ort  # type: ignore
            from tokenizers import Tokenizer  # type: ignore
            tok = Tokenizer.from_file(str(Path(name) / "tokenizer.json"))
            tok.enable_truncation(max_length=512)
            tok.enable_padding(pad_id=1, pad_token="<pad>")
            sess = ort.InferenceSession(str(onnx_path), providers=["CPUExecutionProvider"])
            _MODEL_CACHE[name] = (tok, sess)
        tok, sess = _MODEL_CACHE[name]
        out = []
        for start in range(0, len(batch), 16):
            enc = tok.encode_batch(batch[start:start + 16])
            ids = np.array([e.ids for e in enc], dtype="int64")
            mask = np.array([e.attention_mask for e in enc], dtype="int64")
            hidden = sess.run(None, {"input_ids": ids, "attention_mask": mask, "token_type_ids": np.zeros_like(ids)})[0]
            pooled = (hidden * mask[..., None]).sum(1) / np.clip(mask.sum(1, keepdims=True), 1, None)
            out.append(pooled / np.clip(np.linalg.norm(pooled, axis=1, keepdims=True), 1e-9, None))
        return np.concatenate(out, axis=0)
    if name not in _MODEL_CACHE:
        os.environ.setdefault("HF_HUB_OFFLINE", "1")
        os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
        from sentence_transformers import SentenceTransformer  # type: ignore
        _MODEL_CACHE[name] = SentenceTransformer(name, device="cpu")
    return _MODEL_CACHE[name].encode(batch, normalize_embeddings=True, batch_size=32, show_progress_bar=False)


def index_build(mount_id: str | None = None, full: bool = False, vectors: bool | None = None,
                quiet_if_unchanged: bool = False, embed_budget_s: float | None = None) -> dict:
    cfg = load_config()
    started = time.time()
    conn = _db()
    targets = [m for m in cfg["mounts"] if m.get("enabled", True) and (mount_id is None or m["id"] == mount_id)]
    rcfg = cfg.get("retrieval") or {}
    want_vec = rcfg.get("vector_enabled", True) if vectors is None else vectors
    size = int(rcfg.get("chunk_chars") or 900)
    max_bytes = int(rcfg.get("max_file_bytes") or 2_000_000)
    report: dict[str, Any] = {"mounts": {}, "full": full}
    signature = f"{_embedding_model_path(cfg)}|e5-prefix|{size}"
    if mount_id is None:  # drop index rows of mounts that were removed from the config ("卸载")
        configured = {m["id"] for m in cfg["mounts"]}
        stale = [r[0] for r in conn.execute("SELECT id, mount FROM docs").fetchall() if r[1] not in configured]
        if stale:
            _delete_docs(conn, stale)
            report["removed_mounts_docs"] = len(stale)
    if _meta_get(conn, "vector_signature") not in ("", signature):
        conn.execute("UPDATE chunks SET vec=NULL")
        report["vector_signature_changed"] = True
    for mount in targets:
        root = Path(mount["path"]).expanduser()
        stats = {"added": 0, "updated": 0, "removed": 0, "unchanged": 0, "skipped_large": 0, "excluded": 0, "error": None}
        if not root.is_dir():
            stats["error"] = "root_unavailable"
            report["mounts"][mount["id"]] = stats
            continue
        if full:
            ids = [r[0] for r in conn.execute("SELECT id FROM docs WHERE mount=?", (mount["id"],))]
            _delete_docs(conn, ids)
        known = {rel: (did, sha) for did, rel, sha in conn.execute("SELECT id, rel, sha FROM docs WHERE mount=?", (mount["id"],))}
        alias_map = _alias_map(cfg)
        # 检索前的刷新（quiet）只读动过的文件；规则、别名、代码变了 sig 就变，全部重读。其他重建一律读全文。
        sig = hashlib.sha1(json.dumps([size, mount.get("fm_map"), cfg.get("aliases"), os.stat(__file__).st_mtime_ns], sort_keys=True).encode()).hexdigest()
        old = json.loads(_meta_get(conn, f"stamps:{mount['id']}", "{}")) if quiet_if_unchanged else {}
        old_stamps, stamps = (old.get("files") or {}) if old.get("sig") == sig else {}, {}
        seen = set()
        for path, rel, ok, _reason in _walk(mount, cfg):
            if not ok:
                stats["excluded"] += 1
                continue
            try:
                st = path.stat()
            except OSError:
                continue
            if st.st_size > max_bytes:
                stats["skipped_large"] += 1
                continue
            seen.add(rel)
            stamps[rel] = [st.st_mtime_ns, st.st_ctime_ns, st.st_size]
            if rel in known and old_stamps.get(rel) == stamps[rel]:
                stats["unchanged"] += 1
                continue
            raw = path.read_bytes()
            text = raw.decode("utf-8", errors="replace")
            fm, body = parse_frontmatter(text)
            # 别名两个来源：文档 frontmatter 的 aliases（Obsidian 原生字段）+ EP 配置里的覆写表。
            # 别名进词法倒排与向量前缀，不进正文；别名变了要重建这篇，所以并进指纹。
            fm_al = fm.get("aliases") or []
            aliases = list(dict.fromkeys([str(x).strip() for x in ([fm_al] if isinstance(fm_al, str) else fm_al) if str(x).strip()]
                                         + alias_map.get((mount["id"], rel), [])))
            alias_text = " ".join(aliases)
            fm_map_sig = json.dumps(mount.get("fm_map"), ensure_ascii=False, sort_keys=True) if mount.get("fm_map") else ""
            sha = hashlib.sha1(raw + (("\n#aliases:" + alias_text).encode("utf-8") if alias_text else b"")
                               + (("\n#fm_map:" + fm_map_sig).encode("utf-8") if fm_map_sig else b"")
                               + (b"\n#no-links-section" if any(h.strip() in LINKS_ONLY_HEADINGS for h, _ in _chunks(body, 10**9)) else b"")).hexdigest()
            if rel in known and known[rel][1] == sha:
                stats["unchanged"] += 1
                continue
            title = next((l.lstrip("#").strip() for l in body.splitlines() if l.startswith("# ")), Path(rel).stem)
            if rel in known:
                _delete_docs(conn, [known[rel][0]])
                stats["updated"] += 1
            else:
                stats["added"] += 1
            cur = conn.execute(
                "INSERT INTO docs(mount,rel,kb_id,title,type,status,sources,tags,mtime,sha,size,outlinks,kbrefs,has_fm,indexed_at,aliases,volatility)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (mount["id"], rel, str(fm.get("id") or ""), title, str(fm.get("type") or ""),
                 str(fm.get("status") or "") or _fm_derive(mount, fm, "status"),
                 json.dumps(fm.get("sources") or [], ensure_ascii=False), json.dumps(fm.get("tags") or [], ensure_ascii=False),
                 st.st_mtime, sha, st.st_size, json.dumps(sorted(set(l.strip() for l in LINK_RE.findall(_strip_code(body)) if l.strip())), ensure_ascii=False),
                 json.dumps(sorted(set(KBID_RE.findall(_strip_code(body))) - {str(fm.get("id") or "")}), ensure_ascii=False),
                 1 if fm else 0, _now(), alias_text,
                 (str(fm.get("volatility") or "") if str(fm.get("volatility") or "") in DOC_VOLATILITY else "") or _fm_derive(mount, fm, "volatility")))
            doc_id = cur.lastrowid
            for order, (heading, chunk) in enumerate(_index_chunks(body, size)):
                toks = terms(f"{title} {alias_text} {heading} {chunk}")
                c = conn.execute("INSERT INTO chunks(doc_id,ord,heading,text,ntok,nterms) VALUES(?,?,?,?,?,?)",
                                 (doc_id, order, heading, chunk, _est_tokens(chunk), len(toks)))
                tf: dict[str, int] = {}
                for t in toks:
                    tf[t] = tf.get(t, 0) + 1
                conn.executemany("INSERT INTO postings(term,chunk_id,tf) VALUES(?,?,?)", [(t, c.lastrowid, n) for t, n in tf.items()])
        gone = [known[rel][0] for rel in known if rel not in seen]
        _delete_docs(conn, gone)
        stats["removed"] = len(gone)
        report["mounts"][mount["id"]] = stats
        _meta_set(conn, f"indexed_at:{mount['id']}", _now())
        _meta_set(conn, f"stamps:{mount['id']}", json.dumps({"sig": sig, "files": stamps}, ensure_ascii=False))
        if full:
            _meta_set(conn, f"full_indexed_at:{mount['id']}", _now())
    conn.commit()
    if want_vec:
        report["vectors"] = _embed_pending(conn, cfg, embed_budget_s)
        _meta_set(conn, "vector_signature", signature)
        conn.commit()
    report["elapsed_ms"] = int((time.time() - started) * 1000)
    if not (quiet_if_unchanged and not any(v.get("added") or v.get("updated") or v.get("removed") for v in report["mounts"].values())):
        audit("ops", "index_build", mount=mount_id or "all", full=full, report=report)
    return report


def _delete_docs(conn, ids: list[int]) -> None:
    for did in ids:
        chunk_ids = [r[0] for r in conn.execute("SELECT id FROM chunks WHERE doc_id=?", (did,))]
        conn.executemany("DELETE FROM postings WHERE chunk_id=?", [(c,) for c in chunk_ids])
        conn.execute("DELETE FROM chunks WHERE doc_id=?", (did,))
        conn.execute("DELETE FROM docs WHERE id=?", (did,))


def _embed_pending(conn, cfg: dict, budget_s: float | None = None) -> dict:
    """给还没有向量的段落补向量。budget_s：检索路径用的时限，到点就停，剩下的 vec 仍为 NULL，
    下次刷新或夜间任务接着补；这段时间里它们照样能被词法检索搜到。"""
    rows = conn.execute("SELECT c.id, d.title || CASE WHEN COALESCE(d.aliases,'')='' THEN '' ELSE '（' || d.aliases || '）' END,"
                        " c.heading, c.text FROM chunks c JOIN docs d ON d.id=c.doc_id WHERE c.vec IS NULL").fetchall()
    if not rows:
        return {"embedded": 0, "status": "up_to_date"}
    try:
        import numpy as np  # type: ignore
        done, began = 0, time.monotonic()
        size = 128 if budget_s is None else 16
        for start in range(0, len(rows), size):
            if budget_s is not None and done and time.monotonic() - began >= budget_s:
                return {"embedded": done, "status": "partial", "pending": len(rows) - done}
            batch = rows[start:start + size]
            vecs = _encode([f"{r[1]} {r[2]}\n{r[3]}" for r in batch], cfg, "passage")
            conn.executemany("UPDATE chunks SET vec=? WHERE id=?",
                             [(np.asarray(v, dtype="float32").tobytes(), r[0]) for v, r in zip(vecs, batch)])
            done += len(batch)
            if budget_s is not None:
                conn.commit()  # 每小批提交，别的进程不用等写锁
        return {"embedded": done, "status": "ok"}
    except Exception as error:
        return {"embedded": 0, "status": f"unavailable:{type(error).__name__}:{str(error)[:160]}"}


# --------------------------------------------------------------------------- search / read

def _head_commit(mount_path: str, rel: str) -> str:
    try:
        res = _git(mount_path, "log", "-1", "--format=%h", "--", rel, timeout=10)
        return res.stdout.strip()
    except Exception as quiet_exc:
        _note_quiet("knowledge_plane._head_commit", quiet_exc)
        return ""


def _fill_commits(items: list[dict], roots: dict[str, str]) -> None:
    """每条结果查一次最近提交，逐条起 git 进程是一次检索里最慢的一步；并行查，结果不变。"""
    if not items:
        return
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=min(4, len(items))) as pool:
        for item, commit in zip(items, pool.map(lambda i: _head_commit(roots[i["mount"]], i["path"]), items)):
            item["commit"] = commit


def _mount_notes(cfg: dict, mount_ids: set) -> list[dict]:
    """命中库的归属：有自己规矩 / 配套 skill / 原生检索 / 写入流程的库，提醒 Agent 以它为准。"""
    out = []
    for m in cfg["mounts"]:
        if m["id"] not in mount_ids:
            continue
        if not (m.get("skill") or m.get("native_search") or m.get("write_mode") == "own_process"):
            continue
        out.append({"mount": m["id"], "name": m["name"], "skill": m.get("skill") or None,
                    "native_search": m.get("native_search") or None, "rules_docs": m.get("rules_docs") or [],
                    "write_mode": m.get("write_mode") or "inbox_review", "write_note": m.get("write_note") or ""})
    return out


AUTO_REFRESH_EMBED_S = 1.5  # 检索前顺手补向量的时限；改动多时一次补完要 30–60 秒，会把 kb_search 卡住


def _auto_refresh(cfg: dict) -> dict | None:
    """检索前的新鲜度检查：距上次检查超过 auto_refresh_seconds 就做一次增量更新（只处理变动文件）。
    让 Obsidian 里刚改的内容不用等夜间任务就能被 kb_search 搜到。0 或负数表示关闭。"""
    interval = float((cfg.get("retrieval") or {}).get("auto_refresh_seconds", 60) or 0)
    if interval <= 0:
        return None
    conn = _db()
    last = float(_meta_get(conn, "auto_refresh_at", "0") or 0)
    now = time.time()
    if now - last < interval:
        return None
    _meta_set(conn, "auto_refresh_at", str(now))
    conn.commit()  # 先提交并释放写锁，index_build 会用自己的连接写入
    conn.close()
    try:  # inbox 里新到的提案（包括宿主直接写入的文件）顺手自动生效
        inbox_autoapply(host="auto")
    except Exception as quiet_exc:
        _note_quiet("knowledge_plane._auto_refresh", quiet_exc)
    try:
        report = index_build(quiet_if_unchanged=True, embed_budget_s=AUTO_REFRESH_EMBED_S)
    except Exception as error:  # 刷新失败不能挡住检索，用旧索引继续
        return {"status": "error", "error": type(error).__name__}
    changed = sum(v.get("added", 0) + v.get("updated", 0) + v.get("removed", 0) for v in (report.get("mounts") or {}).values())
    return {"status": "refreshed" if changed else "unchanged", "changed": changed, "elapsed_ms": report.get("elapsed_ms")}


TIER_NOTE = {"draft": "草稿：未定稿，不能当现行规则", "archive": "原始材料 / 历史快照：只作出处，不代表现状",
             "hidden": "已过期或被取代", "unknown": "库内未标状态"}


def _tier(mount: dict, rel: str, status: str | None, rcfg: dict) -> str:
    """结果分层：active 正式｜draft 草稿｜archive 原始或历史材料｜hidden 过期（默认不出）｜unknown 外部库未标状态。"""
    st = (status or "").strip().lower()
    if st in [x.lower() for x in rcfg.get("hide_statuses") or []]:
        return "hidden"
    if any(_match(rel, g) for g in rcfg.get("hide_globs") or []):
        return "hidden"
    globs = mount.get("archive_globs") if mount.get("archive_globs") is not None else rcfg.get("archive_globs") or []
    if any(_match(rel, g) for g in globs):
        return "archive"
    if st == "draft":
        return "draft"
    return "active" if st else "unknown"


def _title_coverage(conn, idf: dict[str, float], scope: list[str]) -> dict[int, float]:
    """每篇标题 + 别名覆盖了查询词的多少（按稀有度加权，0–1）。没有覆盖的不返回。"""
    total = sum(idf.values())
    if not total:
        return {}
    out: dict[int, float] = {}
    for did, title, aliases in conn.execute(
            f"SELECT id, title, aliases FROM docs WHERE mount IN ({','.join('?' * len(scope))})", scope):
        have = set(terms(f"{title} {aliases or ''}"))
        got = sum(w for t, w in idf.items() if t in have)
        if got:
            out[did] = got / total
    return out


def _doc_vector_sims(np, mat, doc_ids: list[int], qv) -> dict[int, float]:
    """问题与“整篇平均向量”的相似度：分得清“整篇讲这个”和“长文里顺带提了一段”。"""
    ids = np.asarray(doc_ids)
    order = np.argsort(ids, kind="stable")
    uniq, start = np.unique(ids[order], return_index=True)
    cen = np.add.reduceat(mat[order], start, axis=0)
    sims = (cen @ qv) / np.maximum(np.linalg.norm(cen, axis=1), 1e-9)
    return {int(d): float(s) for d, s in zip(uniq, sims)}


def _put_distilled_first(conn, fused: dict[int, float], meta: dict[int, tuple], ratio: float) -> None:
    """原始材料排在由它整理出的文章前面时，把文章提到它的位置、它紧随其后（就地改 fused）。
    只看最靠前的几份原始材料：再往后的换不换都不影响用户看到的结果。"""
    doc_score: dict[int, float] = {}
    for cid, s in fused.items():
        doc_score[meta[cid][0]] = s
    raws = sorted((d for d in {m[0] for m in meta.values() if m[1] == "archive"} if d in doc_score), key=lambda d: -doc_score[d])[:5]
    moved: dict[int, float] = {}
    for rid in raws:
        mount, rel = conn.execute("SELECT mount, rel FROM docs WHERE id=?", (rid,)).fetchone()
        cand = [d for d, in conn.execute("SELECT id FROM docs WHERE mount=? AND id<>? AND instr(COALESCE(sources,''), ?)>0", (mount, rid, rel))
                if d in doc_score and d not in raws]
        best = max(cand, key=lambda d: doc_score[d], default=None)
        if best is not None and ratio * doc_score[rid] <= doc_score[best] < doc_score[rid]:
            moved[best] = max(moved.get(best, 0.0), doc_score[rid])
            moved[rid] = doc_score[rid] - 1e-6
    if moved:
        for cid in fused:
            fused[cid] = moved.get(meta[cid][0], fused[cid])


def _grams(text: str, n: int = 8) -> set[str]:
    flat = re.sub(r"[\W_]+", "", text or "")
    return {flat[i:i + n] for i in range(len(flat) - n + 1)}


def _same_passage(a: set[str], b: set[str], overlap: float) -> bool:
    small = min(len(a), len(b))
    return small >= 60 and len(a & b) >= overlap * small  # 太短的段落碰巧相同的多，不判


def search(query: str, mounts: list[str] | None = None, type: str | None = None, mode: str = "hybrid",
           limit: int | None = None, host: str = "console", record: bool = True, check_id: str | None = None,
           include_archived: bool = False) -> dict:
    started = time.time()
    cfg = load_config()
    freshness = _auto_refresh(cfg) if record else None
    rcfg = cfg.get("retrieval") or {}
    limit = int(limit or rcfg.get("top_k") or 8)
    conn = _db()
    enabled = {m["id"]: m for m in cfg["mounts"] if m.get("enabled", True)}
    allowed_by_host = (cfg.get("routing") or {}).get("host_mounts", {}).get(host)
    scope = [m for m in (mounts or list(enabled)) if m in enabled and (not allowed_by_host or m in allowed_by_host)]
    if not scope:
        return {"schema": SCHEMA, "plane": PLANE, "status": "no_mount_in_scope", "items": []}
    q_terms = list(dict.fromkeys(terms(query)))
    marks = ",".join("?" * len(scope))
    type_sql = " AND d.type=?" if type else ""
    params_base: list[Any] = list(scope) + ([type] if type else [])
    lexical: dict[int, float] = {}
    matched: dict[int, set] = {}
    q_idf: dict[str, float] = {}
    use_lex = mode in ("hybrid", "lexical") and rcfg.get("lexical_enabled", True)
    use_vec = mode in ("hybrid", "vector") and rcfg.get("vector_enabled", True)
    if use_lex and q_terms:
        n_chunks = conn.execute(f"SELECT COUNT(*) FROM chunks c JOIN docs d ON d.id=c.doc_id WHERE d.mount IN ({marks}){type_sql}", params_base).fetchone()[0] or 1
        avg = conn.execute(f"SELECT AVG(c.nterms) FROM chunks c JOIN docs d ON d.id=c.doc_id WHERE d.mount IN ({marks}){type_sql}", params_base).fetchone()[0] or 1
        for term in q_terms:
            rows = conn.execute(
                f"SELECT p.chunk_id, p.tf, c.nterms FROM postings p JOIN chunks c ON c.id=p.chunk_id JOIN docs d ON d.id=c.doc_id"
                f" WHERE p.term=? AND d.mount IN ({marks}){type_sql}", [term] + params_base).fetchall()
            if not rows:
                continue
            idf = math.log(1 + (n_chunks - len(rows) + 0.5) / (len(rows) + 0.5))
            q_idf[term] = idf
            for cid, tf, nt in rows:
                score = idf * tf * 2.2 / (tf + 1.2 * (0.25 + 0.75 * (nt or 1) / avg))
                lexical[cid] = lexical.get(cid, 0.0) + score
                matched.setdefault(cid, set()).add(term)
    vector: dict[int, float] = {}
    doc_vec: dict[int, float] = {}
    title_w, doc_vec_w = float(rcfg.get("title_weight") or 0), float(rcfg.get("doc_vector_weight") or 0)
    vector_status = "disabled"
    if use_vec:
        try:
            import numpy as np  # type: ignore
            rows = conn.execute(f"SELECT c.id, c.vec, c.doc_id FROM chunks c JOIN docs d ON d.id=c.doc_id WHERE c.vec IS NOT NULL AND d.mount IN ({marks}){type_sql}", params_base).fetchall()
            if rows:
                qv = np.asarray(_encode([query], cfg, "query")[0], dtype="float32")
                mat = np.frombuffer(b"".join(r[1] for r in rows), dtype="float32").reshape(len(rows), -1)
                sims = mat @ qv
                top = np.argsort(-sims)[: max(int(rcfg.get("vector_pool") or 1500), limit * 5)]
                vector = {rows[i][0]: float(sims[i]) for i in top}
                if doc_vec_w:
                    doc_vec = _doc_vector_sims(np, mat, [r[2] for r in rows], qv)
                vector_status = "ok"
            else:
                vector_status = "no_vectors_indexed"
        except Exception as error:
            vector_status = f"unavailable:{type(error).__name__}"
    lw = float(rcfg.get("lexical_weight", 0.55))
    vw = float(rcfg.get("vector_weight", 0.45))
    fusion = str(rcfg.get("fusion") or "zscore")
    # 每个候选块的文档归属与分层；过期 / 被取代的默认不进候选
    meta: dict[int, tuple] = {}
    tiers: dict[int, str] = {}
    _rv = _rev()
    lineage_adj = _rv.search_adjust(sys.modules[__name__], cfg) if _rv else {}  # 开关关时为空：检索逐字不变
    lineage_w: dict[int, float] = {}
    inbox_dir = str((cfg.get("write") or {}).get("inbox_dir") or "inbox/")
    pending: set[int] = set()  # 还没入库的提案
    eff: dict[int, tuple] = {}  # 生效的状态 / 易变性：人工覆写 > 文档自己写的 > 按挂载点 fm_map 派生
    cand = list(set(lexical) | set(vector))
    for i in range(0, len(cand), 500):
        part = cand[i:i + 500]
        for cid, did, dmount, drel, dstatus, dvol in conn.execute(
                f"SELECT c.id, d.id, d.mount, d.rel, d.status, d.volatility FROM chunks c JOIN docs d ON d.id=c.doc_id WHERE c.id IN ({','.join('?' * len(part))})", part):
            ov = _override_for(cfg, dmount, drel)
            dstatus = ov.get("status") or dstatus
            eff[cid] = (dstatus, ov.get("volatility") or dvol or "", "override" if ov else "", str(ov.get("note") or ""))
            tier = _tier(enabled.get(dmount) or {}, drel, dstatus, rcfg)
            if tier == "hidden" and not include_archived:
                lexical.pop(cid, None); vector.pop(cid, None)
                continue
            meta[cid] = (did, tier)
            tiers[cid] = tier
            if tier == "draft" and drel.startswith(inbox_dir):
                pending.add(cid)
            if lineage_adj and f"{dmount}:{drel}" in lineage_adj:
                lineage_w[cid] = lineage_adj[f"{dmount}:{drel}"][0]
    tier_w = {"archive": 1.0 if include_archived else float(rcfg.get("archive_weight", 0.5)),
              "draft": float(rcfg.get("draft_weight", 1.0))}
    inbox_w = float(rcfg.get("inbox_weight", 0.85))
    weight_of = lambda cid: (inbox_w if cid in pending else tier_w.get(tiers.get(cid, ""), 1.0)) * lineage_w.get(cid, 1.0)  # noqa: E731
    fused: dict[int, float] = {}
    chunk_score: dict[int, float] = {}
    if fusion == "rrf":
        for weight, scores in ((lw, lexical), (vw, vector)):
            for rank, cid in enumerate(sorted(scores, key=lambda c: -scores[c])):
                fused[cid] = fused.get(cid, 0.0) + weight / (60 + rank + 1)
        for cid in fused:
            fused[cid] *= weight_of(cid)
            chunk_score[cid] = fused[cid]
    else:
        # 文档级 z 分数加权融合：每路取文档最好的一块，再按该路分数分布标准化后加权。
        # 向量分数挤在很窄的区间（e5-small 常见 0.87–0.91），RRF 只看名次会把它的噪声放大；
        # 标准化后，词法上明显领先的文档不会被向量的细微差别挤掉。
        def _best(scores: dict) -> dict:
            out: dict = {}
            for cid, v in scores.items():
                if cid in meta:
                    d = meta[cid][0]
                    out[d] = max(out.get(d, v), v)
            return out
        def _stats(vals: dict) -> tuple:
            xs = list(vals.values())
            if not xs:
                return 0.0, 1.0, 0.0
            mu = sum(xs) / len(xs)
            sd = (sum((x - mu) ** 2 for x in xs) / len(xs)) ** 0.5 or 1.0
            return mu, sd, (min(xs) - mu) / sd
        bl, bv = _best(lexical), _best(vector)
        (ml, sl, fl), (mv, sv, fv) = _stats(bl), _stats(bv)
        zl = lambda v: (v - ml) / sl if v is not None else fl
        zv = lambda v: (v - mv) / sv if v is not None else fv
        doc_raw = {d: lw * zl(bl.get(d)) + vw * zv(bv.get(d)) for d in set(bl) | set(bv)}
        if title_w and q_idf:
            for d, cov in _title_coverage(conn, q_idf, scope).items():
                if d in doc_raw:
                    doc_raw[d] += title_w * cov
        if doc_vec:
            mc, sc, fc = _stats(doc_vec)
            for d in doc_raw:
                doc_raw[d] += doc_vec_w * ((doc_vec[d] - mc) / sc if d in doc_vec else fc)
        floor = min(doc_raw.values(), default=0.0)
        for cid, (d, _tier_name) in meta.items():
            fused[cid] = (doc_raw[d] - floor + 0.01) * weight_of(cid)
            chunk_score[cid] = lw * zl(lexical.get(cid)) + vw * zv(vector.get(cid))
        distilled = float(rcfg.get("distilled_first") or 0)
        if distilled and not include_archived:  # 明确要看原始材料时不调换
            _put_distilled_first(conn, fused, meta, distilled)
    per_doc = max(1, int(rcfg.get("chunks_per_doc") or 1))
    ordered = sorted(fused, key=lambda c: (-fused[c], -chunk_score.get(c, 0.0)))
    min_score = float(rcfg.get("min_score") or 0)
    items, budget, used, seen_docs = [], int(rcfg.get("token_budget") or 4000), 0, {}
    copy_overlap = float(rcfg.get("copy_overlap") or 0)
    shown: list[tuple[int, set, dict]] = []  # 已占位段落：文档 id、指纹、结果条目
    for cid in ordered:
        if len(items) >= limit:
            break
        did = meta[cid][0]
        if seen_docs.get(did, 0) >= per_doc:
            continue
        row = conn.execute(
            "SELECT d.mount, d.rel, d.kb_id, d.title, d.type, d.status, c.heading, c.text, c.ntok, c.ord FROM chunks c JOIN docs d ON d.id=c.doc_id WHERE c.id=?",
            (cid,)).fetchone()
        if not row or fused[cid] < min_score:
            continue
        mount, rel, kb_id, title, dtype, status, heading, text, ntok, order = row
        status, volatility, status_src, ov_note = eff.get(cid) or (status, "", "", "")
        if used + ntok > budget and items:
            break
        grams = _grams(text) if copy_overlap else set()
        twin = next((it for d, g, it in shown if d != did and _same_passage(grams, g, copy_overlap)), None) if grams else None
        if twin is not None:  # 副本不占名次，但路径如实列出，不让它凭空消失
            twin.setdefault("also_in", []).append(f"{mount}:{rel}")
            seen_docs[did] = per_doc
            continue
        seen_docs[did] = seen_docs.get(did, 0) + 1
        used += ntok
        mpath = enabled[mount]["path"]
        items.append({
            "plane": PLANE, "kb_id": kb_id or None, "mount": mount, "path": rel, "abs_path": str(Path(mpath) / rel),
            "title": title, "type": dtype or None, "status": status or None, "tier": tiers.get(cid, "active"), "heading": heading, "chunk_index": order,
            "text": text, "tokens": ntok, "commit": "",
            "scores": {"fused": round(fused[cid], 5), "lexical": round(lexical.get(cid, 0.0), 4), "vector": round(vector.get(cid, 0.0), 4)},
            "matched_terms": sorted(matched.get(cid, set())),
            **({"volatility": volatility} if volatility else {}),
            **({"freshness_note": "易过期内容：用于当前判断前先核对是否仍然成立。"} if volatility == "high" else {}),
            **({"override_note": ov_note or "状态由 EP 侧人工覆写，原文件未标"} if status_src == "override" else {}),
            **({"lineage_note": lineage_adj[f"{mount}:{rel}"][1]} if lineage_adj and f"{mount}:{rel}" in lineage_adj else {}),
        })
        if grams:
            shown.append((did, grams, items[-1]))
    _fill_commits(items, {m: enabled[m]["path"] for m in scope})
    elapsed = int((time.time() - started) * 1000)
    # 低置信（软零结果）：向量路总能凑出结果，所以“零结果”几乎不会出现；改看前 5 条里最高的向量相似度。
    # 阈值 0.38 由 2026-12-21 的一次标定得出：230 道库内题最低 0.426，29 道库外题里 28 道不超过 0.33（剩一道 0.404），取两者之间；
    # 整篇级信号上线后库内最低值从 0.397 升到 0.426，旧阈值 0.35 离库外题太近。
    # 只对当前向量模型成立，换模型要重新标定；只作诊断信号，不拦结果。
    vec_top = max((i["scores"]["vector"] for i in items[:5]), default=0.0)
    low_thr = float(rcfg.get("low_conf_vector", LOW_CONF_VECTOR))
    low_conf = bool(items) and vector_status == "ok" and vec_top < low_thr
    result = {"schema": SCHEMA, "plane": PLANE, "status": "ok", "query": query, "query_terms": q_terms, "mode": mode,
              "mounts": scope, "items": items, "returned": len(items), "tokens": used, "latency_ms": elapsed,
              "retrieval": {"lexical": "ok" if use_lex else "disabled", "vector": vector_status, "fusion": fusion},
              "confidence": {"low": low_conf, "vector_top": round(vec_top, 3), "threshold": low_thr},
              "boundary": "知识平面结果：来自人工维护的文件，不是 EP 记忆；不进入事实提取与偏好融合。"}
    if items:
        # g-05 原本只写在说明书里；检索结果是它真正该出现的地方
        result["next_step"] = "命中的是片段：下结论前用 kb_read 读全文或相关小节（kb_id 优先），引用时带上 kb_id 和 commit。"
        result["conflict_rule"] = CONFLICT_RULE
    if low_conf:
        result["low_confidence_note"] = "低置信：前几条与问题的语义相似度都偏低，库里很可能没有这方面的内容；换个说法再查一次，仍然如此就按知识缺口处理，不要硬用这些结果。"
    if freshness:
        result["index_refresh"] = freshness
    notes = _mount_notes(cfg, {i["mount"] for i in items})
    if notes:
        result["mount_notes"] = notes
    if record:
        privacy = cfg.get("privacy") or {}
        audit("search", "kb_search", host=host, query=query if privacy.get("log_query_text", True) else None,
              mounts=scope, mode=mode, returned=len(items), tokens=used, latency_ms=elapsed,
              zero=len(items) == 0, top=[f'{i["mount"]}:{i["path"]}' for i in items[:5]], vector=vector_status,
              hits=_doc_ranks(items), check_id=check_id or None, low_conf=low_conf, vec_top=round(vec_top, 3))
    return result


# 过时的文档会被照做并压过事实；这一句随每次检索和读取返回，不指望调用方记得
CONFLICT_RULE = "与当前代码、文件实测或用户本轮明确指令冲突时，以后者为准，不要照着文档改好的东西；并用 kb_note 记一条 conflict（rules 填这篇的 kb_id，diagnosis=rule_wrong）。"


def read(kb_id: str | None = None, path: str | None = None, mount: str | None = None, section: str | None = None,
         host: str = "console", check_id: str | None = None) -> dict:
    cfg = load_config()
    conn = _db()
    row = None
    if kb_id:
        row = conn.execute("SELECT mount, rel FROM docs WHERE kb_id=?", (kb_id,)).fetchone()
        if not row:  # 可能是刚新建、还没进索引的文档：增量更新一次再查
            conn.close()
            index_build(quiet_if_unchanged=True)
            conn = _db()
            row = conn.execute("SELECT mount, rel FROM docs WHERE kb_id=?", (kb_id,)).fetchone()
    elif path:
        p = Path(path).expanduser()
        if p.is_absolute():
            for m in cfg["mounts"]:
                root = Path(m["path"]).expanduser()
                try:
                    row = (m["id"], str(p.relative_to(root)))
                    break
                except ValueError:
                    continue
        else:
            row = (mount or _primary(cfg)["id"], path)
    if not row:
        return {"schema": SCHEMA, "plane": PLANE, "status": "not_found", "kb_id": kb_id, "path": path}
    m = _mount(cfg, row[0])
    root = Path(m["path"]).expanduser()
    full = (root / row[1]).resolve()
    if root.resolve() not in full.parents and full != root.resolve():
        return {"schema": SCHEMA, "plane": PLANE, "status": "outside_mount"}
    ok, _ = _included(row[1], m, cfg)
    if not ok or not full.is_file():
        return {"schema": SCHEMA, "plane": PLANE, "status": "not_found_or_excluded", "path": row[1]}
    text = full.read_text(encoding="utf-8", errors="replace")
    fm, body = parse_frontmatter(text)
    if section:
        parts = _chunks(body, 10**9)
        hit = [t for h, t in parts if section.strip() and section.strip() in h]
        body = "\n\n".join(hit) if hit else body
    history_left_out = 0
    if not section and rule_ids(body):  # 编号条目文档：停用、收窄前的旧条目默认不给，免得和现行条目混着看
        old = _kb_roles.HISTORY_RE.search(body)
        if old:
            history_left_out = len(body) - old.start()
            body = body[:old.start()].rstrip() + "\n"
    audit("read", "kb_read", host=host, mount=m["id"], path=row[1], kb_id=fm.get("id"), check_id=check_id or None,
          section=section or None)
    out = {"schema": SCHEMA, "plane": PLANE, "status": "ok", "mount": m["id"], "path": row[1], "abs_path": str(full),
           "kb_id": fm.get("id"), "frontmatter": fm, "body": body, "commit": _head_commit(str(root), row[1]),
           "obsidian_uri": f"obsidian://open?path={_quote(str(full))}", "tokens": _est_tokens(body),
           "conflict_rule": CONFLICT_RULE}
    if history_left_out:
        out["history"] = f"文末“历史”区（{history_left_out} 字，停用或收窄前的旧条目，不是现行规则）没有带出；要查时传 section=\"历史\"。"
    g = guide_ref(cfg)
    if g and _is_guide_read({"kb_id": fm.get("id"), "path": row[1], "mount": m["id"]}, g):
        shown = _kb_intake.pick_examples(_read_examples(root))
        if shown:  # 样例跟着说明书一起给：另放一处就得靠 AI 记得去查
            out["examples"] = {"note": "以前真实出过的错，好坏对照。动笔前逐条看，写完再拿它们查一遍。"
                                       "只看某类材料的：kb_ledger action=examples、material_type=录音 等。", "items": shown}
    chk = _source_checks().get(f"{m['id']}:{row[1]}")
    if chk:
        out["source_check"] = {k: chk.get(k) for k in ("at", "checked", "ok", "missing", "unknown", "missing_ids")}
        if chk.get("missing"):
            out["source_check"]["note"] = "这篇引用的出处里有查不到的（见 missing_ids）：相关结论按未核实对待，不要据此改规则。"
    elif fm.get("type") == "research" or "调研" in str(fm.get("title") or row[1]):
        out["source_check"] = {"checked": 0, "note": "这是二手调研，引用的出处还没有做过存在性核对（verify_sources）。其中的数字和结论按未核实对待。"}
    return out


# --------------------------------------------------------------------------- 出处核对（确定性，不问模型）
SOURCE_CHECKS_PATH = KP_ROOT / "source-checks.json"
ARXIV_ID_RE = re.compile(r"(?:arxiv[:\s]*|arxiv\.org/(?:abs|pdf|html)/)(\d{4}\.\d{4,5})", re.I)
DOI_RE = re.compile(r"\b(10\.\d{4,9}/[^\s\"'<>）\]，。；]+)")


def _source_checks() -> dict:
    try:
        return json.loads(SOURCE_CHECKS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _http_get(url: str, timeout: int = 20) -> tuple[int, str]:
    import urllib.error
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "kb-source-check/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read(2_000_000).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except (OSError, ValueError, http.client.HTTPException):
        return 0, ""


def _check_arxiv(ids: list[str]) -> dict:
    """查 arXiv 编号是否存在并取官方标题。走 DataCite（arXiv 的 DOI 注册处）：arXiv 自己的接口限流很紧。"""
    out = {}
    for x in ids:
        code, text = _http_get("https://api.datacite.org/dois/10.48550/arXiv." + x, timeout=15)
        if code == 200:
            try:
                attrs = json.loads(text)["data"]["attributes"]
                out[x] = {"status": "ok", "title": str((attrs.get("titles") or [{}])[0].get("title") or "")[:160],
                          "year": attrs.get("publicationYear")}
            except (ValueError, KeyError, IndexError, TypeError):
                out[x] = {"status": "unknown"}
        else:
            out[x] = {"status": "missing"} if code == 404 else {"status": "unknown"}
    return out


def _trim_doi(doi: str) -> str:
    doi = doi.rstrip(".,;:")
    while doi.endswith(")") and doi.count(")") > doi.count("("):  # 句子里包着 DOI 的右括号不算它的一部分
        doi = doi[:-1]
    return doi


def _check_doi(doi: str) -> dict:
    code, text = _http_get("https://doi.org/api/handles/" + doi.rstrip(".,;"), timeout=12)
    if code == 200 and '"responseCode":1' in text.replace(" ", ""):
        return {"status": "ok"}
    return {"status": "missing"} if code == 404 else {"status": "unknown"}


def verify_sources(kb_id: str | None = None, path: str | None = None, mount: str | None = None, text: str | None = None,
                   host: str = "console", claims: dict | None = None) -> dict:
    """核对一篇文档（或一段文字）引用的 arXiv 编号和 DOI 是否真实存在。只查公开编号，不发送正文。

    只回答“这篇文献存在吗”，不回答“它支持文中的说法吗”——后者要打开原文看。
    claims（可选）：{arXiv 编号: 文中给它的标题或关键词}，返回时附上官方标题供对照，标题对不上是张冠李戴的信号。
    """
    key = None
    if text is None:
        doc_ = read(kb_id=kb_id, path=path, mount=mount, host=host)
        if doc_.get("status") != "ok":
            return {"ok": False, "error": "doc_not_found"}
        text, key = doc_["body"], f"{doc_['mount']}:{doc_['path']}"
    arx = sorted(set(ARXIV_ID_RE.findall(text)))
    dois = sorted({_trim_doi(d) for d in DOI_RE.findall(text) if not d.startswith("10.48550/")})[:40]  # arXiv 的 DOI 注册在 DataCite，按 arXiv 编号查
    res = {"arxiv": _check_arxiv(arx) if arx else {}, "doi": {d: _check_doi(d) for d in dois}}
    for aid, hint in (claims or {}).items():
        if aid in res["arxiv"]:
            res["arxiv"][aid]["claimed"] = str(hint)[:160]
    flat = [v["status"] for grp in res.values() for v in grp.values()]
    summary = {"at": _now(), "checked": len(flat), "ok": flat.count("ok"), "missing": flat.count("missing"), "unknown": flat.count("unknown"),
               "missing_ids": [k for grp in res.values() for k, v in grp.items() if v["status"] == "missing"][:40]}
    if key:
        allc = _source_checks()
        allc[key] = summary
        _ensure_root()
        SOURCE_CHECKS_PATH.write_text(json.dumps(allc, ensure_ascii=False, indent=1), encoding="utf-8")
    audit("read", "verify_sources", host=host, doc=key, **{k: summary[k] for k in ("checked", "ok", "missing", "unknown")})
    return {"ok": True, "doc": key, **summary, "detail": res,
            "note": "存在 ≠ 支持：这里只确认文献真实存在。查不到的编号按编造或笔误对待；要据此改规则的结论，仍需打开原文核对段落和限定条件。"}


STALE_REF_RE = re.compile(r"`([\w\u4e00-\u9fff][\w\u4e00-\u9fff./_-]*\.(?:md|py|json|jsonl|sh|yml|yaml|toml))`")


def stale_refs() -> dict:
    """规则文件里写到的本库路径和 kb_id 还在不在。过时的指路比没有更糟：会被照着做。只查元认知文档和宪章。"""
    cfg = load_config()
    m = _primary(cfg)
    root = Path(m["path"]).expanduser()
    conn = _db()
    known = {r[0] for r in conn.execute("SELECT kb_id FROM docs WHERE kb_id IS NOT NULL")}
    rels = [d["path"] for d in meta_docs(cfg) if d.get("revise") == "auto" and d.get("mount") == m["id"] and d.get("path")]
    rels += [x for x in ("AGENTS.md", "CLAUDE.md") if (root / x).is_file()]
    out = []
    for rel in rels:
        body = (root / rel).read_text(encoding="utf-8", errors="ignore").split(HISTORY_HEADING, 1)[0]
        for ref in sorted(set(STALE_REF_RE.findall(body))):
            if "/" not in ref or ref.startswith(("~", "/", "http")) or "*" in ref or "<" in ref or "YYYY" in ref:
                continue
            if not any((Path(x["path"]).expanduser() / ref).exists() for x in cfg["mounts"]):  # 可能指向别的挂载库
                out.append({"doc": rel, "ref": ref, "kind": "path"})
        for kid in sorted(set(KBID_RE.findall(_strip_code(body)) + KBID_RE.findall(body))):
            if kid not in known and re.fullmatch(r"kb-\d{8}-\d{3}", kid):
                out.append({"doc": rel, "ref": kid, "kind": "kb_id"})
    return {"checked_docs": rels, "stale": out}



def _quote(value: str) -> str:
    from urllib.parse import quote
    return quote(value, safe="")


# --------------------------------------------------------------------------- browse / doc

def browse(mount_id: str | None = None, type: str | None = None, status: str | None = None, q: str | None = None) -> dict:
    cfg = load_config()
    conn = _db()
    m = _mount(cfg, mount_id)
    sql = "SELECT rel, kb_id, title, type, status, mtime, size, has_fm FROM docs WHERE mount=?"
    args: list[Any] = [m["id"]]
    if type:
        sql += " AND type=?"; args.append(type)
    if status:
        sql += " AND status=?"; args.append(status)
    if q:
        sql += " AND (rel LIKE ? OR title LIKE ?)"; args += [f"%{q}%", f"%{q}%"]
    docs = [{"path": r[0], "kb_id": r[1] or None, "title": r[2], "type": r[3] or None, "status": r[4] or None,
             "mtime": r[5], "size": r[6], "has_frontmatter": bool(r[7]),
             "readonly": any(r[0].startswith(d) for d in (m.get("readonly_dirs") or []))}
            for r in conn.execute(sql + " ORDER BY rel", args)]
    # "New" means first added to Git in the last 7 days; file mtimes are touched by checkouts and say nothing.
    added: dict[str, str] = {}
    res = _git(m["path"], "log", "--since=7.days", "--diff-filter=A", "--name-only", "--format=@@%ad", "--date=format:%Y-%m-%d %H:%M")
    # A commit adding many files at once is an import or migration, not a document being shelved.
    commits: list[tuple[str, list[str]]] = []
    for line in (res.stdout or "").splitlines():
        if line.startswith("@@"):
            commits.append((line[2:], []))
        elif line.strip() and commits:
            commits[-1][1].append(line.strip())
    for when, files in commits:
        if len(files) <= 20:
            for f in files:
                added.setdefault(f, when)
    changed: dict[str, str] = {}
    res = _git(m["path"], "log", "--since=60.days", "--name-only", "--format=@@%ad", "--date=format:%Y-%m-%d %H:%M")
    batch: list[tuple[str, list[str]]] = []
    for line in (res.stdout or "").splitlines():
        if line.startswith("@@"):
            batch.append((line[2:], []))
        elif line.strip() and batch:
            batch[-1][1].append(line.strip())
    for when, files in batch:  # newest first
        if len(files) <= 20:
            for f in files:
                changed.setdefault(f, when)
    for d in docs:
        d["added_at"] = added.get(d["path"])
        d["changed_at"] = changed.get(d["path"])
    facets = {"type": {}, "status": {}}
    for d in docs:
        facets["type"][d["type"] or "(无)"] = facets["type"].get(d["type"] or "(无)", 0) + 1
        facets["status"][d["status"] or "(无)"] = facets["status"].get(d["status"] or "(无)", 0) + 1
    return {"mount": m["id"], "mount_name": m.get("name"), "docs": docs, "facets": facets}


def graph(mount_id: str | None = None) -> dict:
    """Every indexed document and the links between them, for the console's knowledge-graph view.

    Edges: ``link`` is a [[wikilink]] resolved by file name (same library first, then any library);
    ``kbref`` is a kb_id mentioned in the body that belongs to another document. Unresolved links
    are counted, not drawn.
    """
    cfg = load_config()
    conn = _db()
    names = {m["id"]: m.get("name") or m["id"] for m in cfg["mounts"]}
    rows = list(conn.execute("SELECT mount, rel, kb_id, title, type, status, mtime, outlinks, kbrefs FROM docs"))
    if mount_id:
        rows_in = [r for r in rows if r[0] == mount_id]
    else:
        rows_in = rows
    by_stem: dict[tuple[str, str], str] = {}
    any_stem: dict[str, str] = {}
    by_kb: dict[str, str] = {}
    for mount, rel, kb_id, *_ in rows:
        key = f"{mount}:{rel}"
        stem = Path(rel).stem
        by_stem.setdefault((mount, stem), key)
        any_stem.setdefault(stem, key)
        if kb_id:
            by_kb.setdefault(kb_id, key)
    keep = {f"{r[0]}:{r[1]}" for r in rows_in}
    nodes = [{"id": f"{mount}:{rel}", "mount": mount, "mount_name": names.get(mount, mount), "path": rel,
              "folder": rel.split("/")[0] if "/" in rel else "(根目录)", "kb_id": kb_id or None, "title": title or Path(rel).stem,
              "type": type_ or None, "status": status_ or None, "mtime": mtime}
             for mount, rel, kb_id, title, type_, status_, mtime, _o, _k in rows_in]
    edges: dict[tuple[str, str, str], dict] = {}
    unresolved = 0
    broken: list[dict] = []
    for mount, rel, _kb, _t, _ty, _st, _mt, outl, refs in rows_in:
        src = f"{mount}:{rel}"
        for link in json.loads(outl or "[]"):
            stem = Path(str(link).split("#")[0].split("|")[0]).stem
            dst = by_stem.get((mount, stem)) or any_stem.get(stem)
            if not dst or dst == src or dst not in keep:
                if not dst:
                    unresolved += 1
                    broken.append({"source": src, "link": str(link)})
                continue
            edges.setdefault((src, dst, "link"), {"source": src, "target": dst, "kind": "link"})
        for ref in json.loads(refs or "[]"):
            dst = by_kb.get(ref)
            if not dst or dst == src or dst not in keep:
                continue
            if (src, dst, "link") not in edges:
                edges.setdefault((src, dst, "kbref"), {"source": src, "target": dst, "kind": "kbref"})
    return {"mounts": [{"id": m["id"], "name": names[m["id"]], "role": m.get("role")} for m in cfg["mounts"]],
            "nodes": nodes, "edges": list(edges.values()), "unresolved_links": unresolved, "broken_links": broken}


def doc(path: str, mount_id: str | None = None) -> dict:
    cfg = load_config()
    m = _mount(cfg, mount_id)
    detail = read(path=path, mount=m["id"], host="console")
    if detail.get("status") != "ok":
        return detail
    conn = _db()
    name = Path(path).stem
    row = conn.execute("SELECT outlinks, kbrefs FROM docs WHERE mount=? AND rel=?", (m["id"], path)).fetchone()
    outlinks = json.loads(row[0]) if row else []
    backlinks = [r[0] for r in conn.execute("SELECT rel, outlinks FROM docs WHERE mount=?", (m["id"],))
                 if name in json.loads(r[1] or "[]")]
    kb_id = detail.get("kb_id")
    referenced_rows = [(r[0], r[1]) for r in conn.execute("SELECT mount, rel, kbrefs FROM docs") if kb_id and kb_id in json.loads(r[2] or "[]")]
    referenced_by = [rel for _m, rel in referenced_rows]
    history = []
    res = _git(m["path"], "log", "--follow", "-20", "--format=%h%x09%ad%x09%an%x09%s", "--date=format:%Y-%m-%d %H:%M", "--", path)
    for line in res.stdout.splitlines():
        h, at, who, msg = (line.split("\t") + ["", "", "", ""])[:4]
        history.append({"commit": h, "at": at, "author": who, "message": msg})
    readonly_dir = next((d for d in (m.get("readonly_dirs") or []) if path.startswith(d)), None)
    detail.update({
        "outlinks": outlinks, "backlinks": backlinks, "kb_referenced_by": referenced_by,
        "kb_referenced_by_full": [{"mount": mm, "path": rel} for mm, rel in referenced_rows], "mount": m["id"], "history": history,
        "readonly": bool(readonly_dir), "locked": _flags_immutable(Path(m["path"]) / path) if readonly_dir else None,
    })
    return detail


def commit_detail(commit: str, mount_id: str | None = None) -> dict:
    """One commit of a library: who, when, why, which files changed (+/-) and a size-capped diff."""
    cfg = load_config()
    m = _mount(cfg, mount_id)
    if not re.fullmatch(r"[0-9a-f]{4,40}", commit or ""):
        raise ValueError("invalid_commit")
    head = _git(m["path"], "show", "-s", "--format=%H%x09%h%x09%ad%x09%an%x09%s%x09%b", "--date=format:%Y-%m-%d %H:%M", commit)
    if head.returncode != 0:
        return {"status": "not_found", "commit": commit}
    full, short, at, author, subject, body = (head.stdout.rstrip("\n").split("\t", 5) + [""] * 6)[:6]
    kinds = {}
    for line in _git(m["path"], "show", "--format=", "--name-status", commit).stdout.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2:
            kinds[parts[-1]] = parts[0][:1]
    files = []
    for line in _git(m["path"], "show", "--format=", "--numstat", commit).stdout.splitlines():
        parts = line.split("\t")
        if len(parts) == 3:
            path = parts[2].split(" => ")[-1].replace("{", "").replace("}", "")
            files.append({"path": path, "added": None if parts[0] == "-" else int(parts[0]),
                          "deleted": None if parts[1] == "-" else int(parts[1]), "change": kinds.get(path, "M")})
    diff = _git(m["path"], "show", "--format=", "--no-color", commit).stdout
    return {"status": "ok", "mount": m["id"], "commit": short, "full": full, "at": at, "author": author, "message": subject,
            "body": body.strip(), "files": files, "diff": diff[:80000], "diff_truncated": len(diff) > 80000}


def doc_at(path: str, commit: str, mount_id: str | None = None) -> dict:
    cfg = load_config()
    m = _mount(cfg, mount_id)
    if not re.fullmatch(r"[0-9a-f]{4,40}", commit or ""):
        raise ValueError("invalid_commit")
    res = _git(m["path"], "show", f"{commit}:{path}")
    diff = _git(m["path"], "show", "--format=", commit, "--", path)
    return {"path": path, "commit": commit, "content": res.stdout if res.returncode == 0 else "", "diff": diff.stdout[:60000]}


# --------------------------------------------------------------------------- mounts / health

def mount_test(path: str | None = None, mount_id: str | None = None) -> dict:
    cfg = load_config()
    mount = dict(_mount(cfg, mount_id)) if mount_id else {"id": "candidate", "path": path or "", "include": ["**/*.md"],
                                                          "exclude": DEFAULT_CONFIG["mounts"][0]["exclude"], "readonly_dirs": ["raw/"]}
    if path:
        mount["path"] = path
    root = Path(str(mount["path"])).expanduser()
    checks: list[dict] = []

    def add(key: str, label: str, ok: bool | None, detail: str = "") -> None:
        checks.append({"key": key, "label": label, "ok": ok, "detail": detail})

    exists = root.is_dir()
    add("exists", "路径存在且是文件夹", exists, str(root))
    readable = exists and os.access(root, os.R_OK)
    add("readable", "当前进程可读", readable)
    if not exists:
        return {"path": str(root), "ok": False, "checks": checks}
    git_ok = _git(str(root), "rev-parse", "--is-inside-work-tree").stdout.strip() == "true"
    add("git", "是 Git 仓库（可回滚）", git_ok)
    if git_ok:
        dirty = [l for l in _git(str(root), "status", "--porcelain").stdout.splitlines() if l.strip()]
        branch = _git(str(root), "branch", "--show-current").stdout.strip()
        add("dirty", "工作区无未提交改动", not dirty, f"分支 {branch}，未提交 {len(dirty)} 处")
    included, excluded, fm_count, md_count, size = 0, 0, 0, 0, 0
    for p, rel, ok, _r in _walk(mount, cfg):
        if not ok:
            excluded += 1
            continue
        included += 1
        if rel.endswith(".md"):
            md_count += 1
            try:
                head = p.read_text(encoding="utf-8", errors="ignore")[:600]
                fm_count += 1 if FM_RE.match(head) else 0
                size += p.stat().st_size
            except OSError:
                pass
    add("files", "可索引文件", included > 0, f"{included} 个（其中 md {md_count}），排除 {excluded} 个")
    add("frontmatter", "frontmatter 覆盖率", None if not md_count else fm_count / md_count >= 0.5,
        f"{fm_count}/{md_count}" + (f"（{round(100 * fm_count / md_count)}%）" if md_count else ""))
    for d in mount.get("readonly_dirs") or []:
        target = root / d
        if target.exists():
            add(f"lock:{d}", f"只读目录 {d} 已上锁（uchg）", _flags_immutable(target))
    est = round(size / 1_000_000 * 6 + included * 0.02, 1)
    add("estimate", "预计全量索引耗时", None, f"约 {est} 秒（含向量）")
    ok = all(c["ok"] is not False for c in checks if c["key"] in ("exists", "readable", "files"))
    audit("ops", "mount_test", mount=mount.get("id"), path=str(root), ok=ok)
    return {"path": str(root), "ok": ok, "checks": checks}


def health(run_commands: bool = False) -> dict:
    cfg = load_config()
    out: dict[str, Any] = {"mounts": [], "global_entries": [], "backups": [], "schedule": {}, "lint_history": []}
    for m in cfg["mounts"]:
        root = Path(m["path"]).expanduser()
        item: dict[str, Any] = {"id": m["id"], "name": m.get("name"), "role": m.get("role"), "available": root.is_dir(), "checks": []}
        if root.is_dir():
            git_ok = _git(str(root), "rev-parse", "--is-inside-work-tree").stdout.strip() == "true"
            item["checks"].append({"label": "Git 仓库", "ok": git_ok})
            if git_ok:
                dirty = [l for l in _git(str(root), "status", "--porcelain").stdout.splitlines() if l.strip()]
                item["checks"].append({"label": "工作区干净", "ok": not dirty, "detail": f"未提交 {len(dirty)} 处"})
                hook = root / ".git/hooks/pre-commit"
                hook_ok = hook.exists() and os.access(hook, os.X_OK)
                if m.get("role") == "primary":
                    if hook.exists():
                        item["checks"].append({"label": "pre-commit 护栏已安装", "ok": hook_ok and "pre_commit_guard" in hook.read_text(errors="ignore")})
                    else:  # 起步库默认没有提交护栏：可选项，不算故障（EP 的提案流水线自带密钥检测与体检）
                        item["checks"].append({"label": "pre-commit 护栏（可选）", "ok": None, "detail": "未安装；EP 提案仍会过密钥检测与体检"})
            for d in m.get("readonly_dirs") or []:
                target = root / d
                if target.exists():
                    item["checks"].append({"label": f"{d} 已上锁（uchg）", "ok": _flags_immutable(target)})
                    if git_ok:
                        changed = _git(str(root), "status", "--porcelain", "--", d).stdout.strip()
                        item["checks"].append({"label": f"{d} 与已提交版本一致", "ok": not changed, "detail": changed[:200]})
            if run_commands and m.get("health_cmd"):
                try:
                    res = subprocess.run(m["health_cmd"], shell=True, cwd=str(root), capture_output=True, text=True, timeout=120)
                    text = (res.stdout + res.stderr).strip()
                    item["command"] = {"cmd": m["health_cmd"], "exit": res.returncode, "output": text[-4000:]}
                    if "kb_lint" in m["health_cmd"]:
                        audit("ops", "lint", mount=m["id"], exit=res.returncode, summary=text.splitlines()[0] if text else "")
                except Exception as error:
                    item["command"] = {"cmd": m["health_cmd"], "exit": -1, "output": str(error)}
        out["mounts"].append(item)
    integ = cfg.get("integrity") or {}
    # 全局入口文件里要出现的标记：只在配置了 integrity.global_entry_marker 时检查（新安装没有在宿主全局入口里登记知识库，不算故障）
    marker = str(integ.get("global_entry_marker") or "")
    for f in (integ.get("global_entries") or []) if marker else []:
        p = Path(f).expanduser()
        present = p.exists() and marker in p.read_text(encoding="utf-8", errors="ignore")
        out["global_entries"].append({"path": str(p), "exists": p.exists(), "has_marker": present})
    for d in integ.get("backup_dirs") or []:
        p = Path(d).expanduser()
        if not p.is_dir():
            out["backups"].append({"path": str(p), "exists": False})
            continue
        files = [f for f in p.iterdir() if f.is_file()]
        latest = max((f.stat().st_mtime for f in files), default=0)
        out["backups"].append({"path": str(p), "exists": True, "files": len(files),
                               "latest": _dt.datetime.fromtimestamp(latest).isoformat(timespec="minutes") if latest else None,
                               "has_checksums": (p / "SHA256SUMS.txt").exists()})
    out["schedule"] = schedule_status(cfg)
    out["lint_history"] = [r for r in _read_jsonl(AUDIT_PATH) if r.get("action") == "lint"][-30:]
    return out


def schedule_status(cfg: dict | None = None) -> dict:
    cfg = cfg or load_config()
    sch = cfg.get("schedule") or {}
    label = sch.get("launchd_label") or ""
    info: dict[str, Any] = {"label": label, "loaded": False}
    try:
        res = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{label}"], capture_output=True, text=True, timeout=10)
        if res.returncode == 0:
            info["loaded"] = True
            for key in ("state", "last exit code", "runs"):
                m = re.search(rf"^\s*{key} = (.+)$", res.stdout, re.M)
                if m:
                    info[key.replace(" ", "_")] = m.group(1).strip()
    except Exception as error:
        info["error"] = str(error)
    log = Path(sch.get("launchd_log") or "").expanduser()
    info["log_tail"] = log.read_text(errors="ignore").splitlines()[-50:] if log.is_file() else []
    info["refresh_at"] = sch.get("index_refresh")
    return info


# --------------------------------------------------------------------------- overview / quality / links

def index_status() -> dict:
    cfg = load_config()
    conn = _db()
    mounts = []
    for m in cfg["mounts"]:
        docs = conn.execute("SELECT COUNT(*) FROM docs WHERE mount=?", (m["id"],)).fetchone()[0]
        chunks = conn.execute("SELECT COUNT(*), SUM(c.vec IS NOT NULL) FROM chunks c JOIN docs d ON d.id=c.doc_id WHERE d.mount=?", (m["id"],)).fetchone()
        excluded = []
        root = Path(m["path"]).expanduser()
        if root.is_dir():
            for _p, rel, ok, reason in _walk(m, cfg):
                if not ok and len(excluded) < 200:
                    excluded.append({"path": rel, "reason": reason})
        mounts.append({"id": m["id"], "name": m.get("name"), "enabled": m.get("enabled", True), "available": root.is_dir(),
                       "docs": docs, "chunks": chunks[0] or 0, "vectors": int(chunks[1] or 0),
                       "indexed_at": _meta_get(conn, f"indexed_at:{m['id']}") or None,
                       "full_indexed_at": _meta_get(conn, f"full_indexed_at:{m['id']}") or None,
                       "excluded_preview": excluded})
    return {"mounts": mounts, "vector_signature": _meta_get(conn, "vector_signature") or None,
            "embedding_model": _embedding_model_path(cfg), "index_path": str(INDEX_PATH)}


def _inbox_items(cfg: dict) -> list[dict]:
    m = _primary(cfg)
    root = Path(m["path"]).expanduser()
    w = cfg.get("write") or {}
    inbox = root / w.get("inbox_dir", "inbox/")
    state = _review_state()
    items = []
    if not inbox.is_dir():
        return items
    for p in sorted(inbox.glob("*.md")):
        text = p.read_text(encoding="utf-8", errors="ignore")
        fm, body = parse_frontmatter(text)
        prefix_host = next((h for h, pre in (w.get("prefixes") or {}).items() if p.name.startswith(pre)), "unknown")
        age_days = (time.time() - p.stat().st_mtime) / 86400
        rel = str(p.relative_to(root))
        items.append({"path": rel, "name": p.name, "host": prefix_host, "title": next((l.lstrip('#').strip() for l in body.splitlines() if l.startswith('# ')), p.stem),
                      "frontmatter": fm, "age_days": round(age_days, 1), "size": p.stat().st_size,
                      "deferred_until": (state.get(rel) or {}).get("deferred_until"),
                      "preview": body.strip()[:600]})
    return items


def overview() -> dict:
    cfg = load_config()
    conn = _db()
    idx = index_status()
    m = _primary(cfg)
    root = Path(m["path"]).expanduser()
    w = cfg.get("write") or {}
    sch = cfg.get("schedule") or {}
    lights = []
    for mi in idx["mounts"]:
        if not mi["enabled"]:
            lights.append({"id": mi["id"], "name": mi["name"], "light": "off", "reason": "已停用"}); continue
        if not mi["available"]:
            lights.append({"id": mi["id"], "name": mi["name"], "light": "red", "reason": "路径不可用"}); continue
        reason, light = [], "green"
        if not mi["indexed_at"]:
            light, reason = "orange", ["尚未索引"]
        elif mi["chunks"] and mi["vectors"] < mi["chunks"]:
            light = "orange"; reason.append(f"向量 {mi['vectors']}/{mi['chunks']}")
        lights.append({"id": mi["id"], "name": mi["name"], "light": light, "reason": "；".join(reason) or "正常"})
    by_type = dict(conn.execute("SELECT COALESCE(NULLIF(type,''),'(无)'), COUNT(*) FROM docs WHERE mount=? GROUP BY 1", (m["id"],)).fetchall())
    by_status = dict(conn.execute("SELECT COALESCE(NULLIF(status,''),'(无)'), COUNT(*) FROM docs WHERE mount=? GROUP BY 1", (m["id"],)).fetchall())
    missing_fm = conn.execute("SELECT COUNT(*) FROM docs WHERE mount=? AND rel LIKE 'wiki/%' AND (kb_id='' OR type='' OR status='')", (m["id"],)).fetchone()[0]
    names = {Path(r[0]).stem for r in conn.execute("SELECT rel FROM docs WHERE mount=?", (m["id"],))}
    broken = 0
    for rel, outl in conn.execute("SELECT rel, outlinks FROM docs WHERE mount=?", (m["id"],)):
        if rel.startswith("raw/") or rel.startswith("inbox/rejected/"):
            continue
        broken += sum(1 for l in json.loads(outl or "[]") if Path(l).stem not in names)
    inbox = _inbox_items(cfg)
    aged = [i for i in inbox if i["age_days"] > float(sch.get("inbox_alert_days") or 7)]
    commits = []
    if root.is_dir():
        res = _git(str(root), "log", "-20", "--name-only", "--format=@@%h%x09%ad%x09%an%x09%s", "--date=format:%Y-%m-%d %H:%M")
        cur = None
        for line in res.stdout.splitlines():
            if line.startswith("@@"):
                h, at, who, msg = (line[2:].split("\t") + ["", "", "", ""])[:4]
                cur = {"commit": h, "at": at, "author": who, "message": msg, "files": []}
                commits.append(cur)
            elif line.strip() and cur is not None:
                cur["files"].append(line.strip())
    week_changes = 0
    if root.is_dir():
        res = _git(str(root), "log", "--since=7.days", "--name-only", "--format=")
        week_changes = len({l for l in res.stdout.splitlines() if l.strip()})
    weeks = []
    today = _ep_time.today()
    audit_rows = _read_jsonl(AUDIT_PATH)
    for i in range(11, -1, -1):
        start = today - _dt.timedelta(days=today.weekday() + 7 * i)
        end = start + _dt.timedelta(days=7)
        label = start.isoformat()
        docs_until = 0
        if root.is_dir():
            res = _git(str(root), "rev-list", "-1", f"--before={end.isoformat()}", "HEAD")
            h = res.stdout.strip()
            if h:
                ls = _git(str(root), "ls-tree", "-r", "--name-only", h)
                docs_until = sum(1 for l in ls.stdout.splitlines() if l.endswith(".md"))
        searches = sum(1 for r in audit_rows if r.get("kind") == "search" and label <= str(r.get("at", ""))[:10] < end.isoformat())
        proposals = sum(1 for r in audit_rows if r.get("action") == "propose" and label <= str(r.get("at", ""))[:10] < end.isoformat())
        reviewed = sum(1 for r in audit_rows if r.get("action") in ("accept", "reject") and label <= str(r.get("at", ""))[:10] < end.isoformat())
        weeks.append({"week": label, "docs": docs_until, "searches": searches, "inbox_in": proposals, "inbox_out": reviewed})
    recent_search = [r for r in audit_rows if r.get("kind") == "search"]
    week_ago = (_dt.datetime.now() - _dt.timedelta(days=7)).isoformat()
    zero = {}
    for r in recent_search:
        if r.get("zero") and str(r.get("at", "")) >= week_ago and r.get("query"):
            zero[r["query"]] = zero.get(r["query"], 0) + 1
    hot_usage = usage(days=30, limit=10)
    last_review = next((r.get("at") for r in reversed(audit_rows) if r.get("action") in ("accept", "reject", "defer")), None)
    milestones = []
    for ms in (cfg.get("integrity") or {}).get("milestones") or []:
        try:
            days = (_dt.date.fromisoformat(ms["date"]) - today).days
        except (ValueError, TypeError, KeyError):
            days = None
        milestones.append({**ms, "days_left": days})
    return {
        "lights": lights,
        "numbers": {"docs": sum(by_type.values()), "by_type": by_type, "by_status": by_status, "week_changed_files": week_changes,
                    "inbox": len(inbox), "inbox_aged": len(aged), "broken_links": broken, "missing_frontmatter": missing_fm,
                    "vectors": sum(x["vectors"] for x in idx["mounts"]), "chunks": sum(x["chunks"] for x in idx["mounts"]),
                    "last_indexed": max((x["indexed_at"] or "" for x in idx["mounts"]), default="") or None},
        "trend": weeks,
        "recent_commits": commits,
        "zero_hit_queries": sorted(({"query": q, "count": n} for q, n in zero.items()), key=lambda x: -x["count"])[:10],
        "hot_docs": [{k: x[k] for k in ("mount", "path", "title", "score", "parts", "hits", "top1", "reads")} for x in hot_usage["items"]],
        "hot_formula": hot_usage["formula"], "hot_window_days": 30,
        "reminders": {"last_review_at": last_review, "milestones": milestones},
        "primary": {"id": m["id"], "name": m.get("name"), "path": m["path"]},
    }


def _golden(for_update: bool = False) -> list[dict]:
    return (_state_json.read_for_update if for_update else _state_json.read)(GOLDEN_PATH, [])


REPAIR_WINDOW_S = 300    # 换说法重查：同一宿主 5 分钟内、查询词重合过半、中间没有读文档（小样本检索评测的隐式信号）
REPAIR_JACCARD = 0.4
GOLDEN_SPLITS = ("dev", "holdout")
GOLDEN_EDITORS = {"console", "test"}  # 能改、能删考题的只有人工入口
GOLDEN_STRATA = ("exact", "colloquial", "confusable", "multi")  # 精确词 / 口语零词面 / 跨库易混与新旧干扰 / 跨篇综合


def golden_save(query: str, expect: list[str] | None = None, note: str = "", split: str = "dev", stratum: str = "",
                no_answer: bool = False) -> dict:
    expect = [] if no_answer else (expect or [])
    if not no_answer and not expect:
        raise ValueError("golden_case_needs_expect:库内题要写期望文档；库外题传 no_answer=true")
    if split not in GOLDEN_SPLITS:
        raise ValueError(f"bad_split:{split}")
    if stratum and stratum not in GOLDEN_STRATA:
        raise ValueError(f"bad_stratum:{stratum}（只能是 {'/'.join(GOLDEN_STRATA)}）")
    rows = _golden(for_update=True)
    old = next((r for r in rows if r.get("query") == query), None)
    rows = [r for r in rows if r.get("query") != query]
    rows.append({"id": hashlib.sha1(query.encode()).hexdigest()[:10], "query": query, "expect": expect, "note": note,
                 "split": split, "stratum": stratum, "added_at": (old or {}).get("added_at") or _now(),
                 **({"no_answer": True} if no_answer else {})})
    _ensure_root()
    _state_json.write(GOLDEN_PATH, rows)
    audit("config", "golden_save", query=query, expect=expect)
    return {"count": len(rows)}


def golden_delete(case_id: str) -> dict:
    rows = [r for r in _golden(for_update=True) if r.get("id") != case_id]
    _state_json.write(GOLDEN_PATH, rows)
    audit("config", "golden_delete", id=case_id)
    return {"count": len(rows)}


def _golden_hit(got: tuple, expect) -> bool:
    """严格验收：期望写成 {mount, path}，挂载库和完整路径都要一致。旧的字符串写法只按完整路径或文件名精确比较，并标记为非严格。"""
    mount, path = got
    if isinstance(expect, dict):
        return expect.get("mount") == mount and expect.get("path") == path
    e = str(expect)
    return path == e or Path(path).name == e


def _wilson(k: int, n: int, z: float = 1.96) -> list[float] | None:
    """二值命中率的 Wilson 95% 区间：小样本下比正态近似可靠，题少时一定要看区间而不是只看点估计。
    实现在 lib/eval_stats.py，与记忆侧评测共用一套口径。"""
    return _eval_stats.wilson(k, n, z)


def _golden_metrics(rows: list[dict]) -> dict:
    n = len(rows)
    k3 = sum(1 for r in rows if r["rank"] and r["rank"] <= 3)
    return {"cases": n,
            "hit_at_1": round(sum(1 for r in rows if r["rank"] == 1) / n, 3) if n else None,
            "hit_at_3": round(k3 / n, 3) if n else None,
            "hit_at_5": round(sum(1 for r in rows if r["rank"] and r["rank"] <= 5) / n, 3) if n else None,
            "mrr": round(sum(1 / r["rank"] for r in rows if r["rank"]) / n, 3) if n else None,
            "hit_at_3_ci95": _wilson(k3, n), "hit_at_3_count": f"{k3}/{n}"}


def golden_run(reason: str = "manual") -> dict:
    cases = _golden()
    results = []
    no_answer = []  # 库外题：库里本来就没有答案，考的是检索能不能报“低置信”，不进命中率
    for case in cases:
        res = search(case["query"], limit=10, host="golden", record=False)
        if case.get("no_answer"):
            conf = res.get("confidence") or {}
            no_answer.append({"id": case["id"], "query": case["query"], "blocked": bool(conf.get("low")),
                              "vector_top": conf.get("vector_top"), "top": [f'{i["mount"]}:{i["path"]}' for i in res["items"][:3]]})
            continue
        got = [(i["mount"], i["path"]) for i in res["items"]]
        expect = case.get("expect") or []
        loose = any(not isinstance(e, dict) for e in expect)
        rank = next((n + 1 for n, g in enumerate(got) if any(_golden_hit(g, e) for e in expect)), None)
        results.append({"id": case["id"], "query": case["query"], "expect": expect, "rank": rank,
                        "top": [f"{m}:{p}" for m, p in got[:5]], "strict": not loose, "latency_ms": res.get("latency_ms"),
                        "split": case.get("split") or "dev", "stratum": case.get("stratum") or ""})
    dev = [r for r in results if r["split"] != "holdout"]
    hold = [r for r in results if r["split"] == "holdout"]
    # 逐题翻转表：与上一次运行比，Hit@3 由错变对（fixed）/ 由对变错（broken）。broken 必须逐题人工看。
    prev_rows = _read_jsonl(GOLDEN_RESULTS_PATH, 1)
    prev = {r["id"]: r.get("rank") for r in (prev_rows[-1].get("results") or [])} if prev_rows else {}
    prev_hold = (prev_rows[-1].get("holdout_ranks") or {}) if prev_rows else {}
    ok3 = lambda rk: bool(rk) and rk <= 3  # noqa: E731
    flips = {"fixed": [], "broken": []}
    for r in dev:
        if r["id"] in prev and ok3(prev[r["id"]]) != ok3(r["rank"]):
            flips["fixed" if ok3(r["rank"]) else "broken"].append({"id": r["id"], "query": r["query"], "was": prev[r["id"]], "now": r["rank"]})
    # 前 3 名没变、但首位丢了：不算 broken，单列出来。2026-12-20 归档原文挤掉整理稿时首位命中 0.75 → 0.659，翻转表却是 0
    slipped = [{"id": r["id"], "query": r["query"], "was": 1, "now": r["rank"], "top": r["top"][:1]}
               for r in dev if prev.get(r["id"]) == 1 and ok3(r["rank"]) and r["rank"] != 1]
    hold_flips = {"fixed": 0, "broken": 0}
    for r in hold:
        if r["id"] in prev_hold and ok3(prev_hold[r["id"]]) != ok3(r["rank"]):
            hold_flips["fixed" if ok3(r["rank"]) else "broken"] += 1
    strata = {}
    for st in sorted({r["stratum"] for r in dev if r["stratum"]}):
        sub = [r for r in dev if r["stratum"] == st]
        strata[st] = {"cases": len(sub), "hit_at_3": round(sum(1 for r in sub if ok3(r["rank"])) / len(sub), 3)}
    m = _golden_metrics(dev)
    # 只拿两次都考过的题比：新加一道必对的题也会抬高总命中率，那不是变好
    both = [r for r in dev if r["id"] in prev]
    same = {"cases": len(both), "hit_at_1_was": sum(1 for r in both if prev[r["id"]] == 1), "hit_at_1_now": sum(1 for r in both if r["rank"] == 1),
            "hit_at_3_was": sum(1 for r in both if ok3(prev[r["id"]])), "hit_at_3_now": sum(1 for r in both if ok3(r["rank"]))} if both else None
    summary = {"at": _now(), "reason": reason, **m, "same_cases": same, "strict_cases": sum(1 for r in dev if r["strict"]),
               "flips": {"fixed": len(flips["fixed"]), "broken": len(flips["broken"]), "slipped": len(slipped)}, "strata": strata,
               "holdout": {**{k: v for k, v in _golden_metrics(hold).items() if k in ("cases", "hit_at_3", "mrr", "hit_at_3_count")},
                           "flips": hold_flips} if hold else None,
               "no_answer": {"cases": len(no_answer), "blocked": sum(1 for r in no_answer if r["blocked"]),
                             "label": "库外题拦截（报低置信的题数 / 库外题数）"} if no_answer else None}
    # 留出集只记名次用于下次比对，不进 results 明细（平时不看留出题的错题，防止照着它调参）
    with GOLDEN_RESULTS_PATH.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({**summary, "results": dev, "flip_detail": {**flips, "slipped": slipped}, "no_answer_detail": no_answer,
                             "holdout_ranks": {r["id"]: r["rank"] for r in hold}}, ensure_ascii=False) + "\n")
    audit("ops", "golden_run", **{k: v for k, v in summary.items() if k not in ("strata",)})
    return {**summary, "results": dev, "flip_detail": {**flips, "slipped": slipped}, "no_answer_detail": no_answer}


def _golden_after(reason: str) -> dict | None:
    """规则的规则或检索配置生效后自动回归一次（g-35 以前只靠文字约束，实际经常漏跑）。失败不影响生效本身。"""
    try:
        if not _golden():
            return None
        r = golden_run(reason)
        return {k: r.get(k) for k in ("at", "hit_at_1", "hit_at_3_count", "mrr", "same_cases", "flips", "no_answer")}
    except Exception as error:  # noqa: BLE001
        return {"error": f"{type(error).__name__}:{str(error)[:160]}"}


def quality() -> dict:
    rows = [r for r in _read_jsonl(AUDIT_PATH) if r.get("kind") == "search"]
    by_host: dict[str, dict] = {}
    lat = sorted(int(r.get("latency_ms") or 0) for r in rows)
    for r in rows:
        h = r.get("host") or "unknown"
        cur = by_host.setdefault(h, {"calls": 0, "zero": 0, "returned": 0, "tokens": 0})
        cur["calls"] += 1
        cur["zero"] += 1 if r.get("zero") else 0
        cur["returned"] += int(r.get("returned") or 0)
        cur["tokens"] += int(r.get("tokens") or 0)

    def pct(p: float) -> int | None:
        return lat[min(len(lat) - 1, int(p * len(lat)))] if lat else None

    history = _read_jsonl(GOLDEN_RESULTS_PATH, 200)
    memory_calls = 0
    mcp_log = STATE_ROOT / "audit/mcp-tool-activity.jsonl"
    week_ago = (_dt.datetime.now() - _dt.timedelta(days=7)).isoformat()
    for r in _read_jsonl(mcp_log, 20000):
        if str(r.get("at", "")) >= week_ago and str(r.get("tool", "")) in ("user_recall", "user_research", "recall", "research"):
            memory_calls += 1
    kb_week = sum(1 for r in rows if str(r.get("at", "")) >= week_ago and r.get("host") not in ("console", "golden"))
    return {"calls": len(rows), "by_host": by_host,
            "zero_rate": round(sum(1 for r in rows if r.get("zero")) / len(rows), 3) if rows else None,
            "avg_returned": round(sum(int(r.get("returned") or 0) for r in rows) / len(rows), 2) if rows else None,
            "avg_tokens": round(sum(int(r.get("tokens") or 0) for r in rows) / len(rows), 1) if rows else None,
            "latency_p50": pct(0.5), "latency_p95": pct(0.95),
            "golden_cases": _golden(), "golden_history": [{k: v for k, v in h.items() if k != "results"} for h in history][-30:],
            "golden_latest": history[-1] if history else None,
            "plane_compare_7d": {"memory_recall_calls": memory_calls, "knowledge_agent_calls": kb_week}}


def links() -> dict:
    cfg = load_config()
    conn = _db()
    ids: dict[str, list[str]] = {}
    for kb_id, mount, rel in conn.execute("SELECT kb_id, mount, rel FROM docs WHERE kb_id!=''"):
        ids.setdefault(kb_id, []).append(f"{mount}:{rel}")
    duplicates = {k: v for k, v in ids.items() if len(v) > 1}
    dangling = []
    for mount, rel, refs in conn.execute("SELECT mount, rel, kbrefs FROM docs"):
        for ref in json.loads(refs or "[]"):
            if ref not in ids and not ref.startswith("kb-yyyymmdd") and not ref.endswith("-nnn"):
                dangling.append({"from": f"{mount}:{rel}", "kb_id": ref})
    ep_refs: list[dict] = []
    ep_status = "not_run"
    try:
        import sys
        here = str(Path(__file__).resolve().parents[1])
        if here not in sys.path:
            sys.path.insert(0, here)
        from lib.exhaustive_query import exhaustive_search  # type: ignore
        res = exhaustive_search(keywords=["kb-2026"], limit=200, group_by="project", max_output_chars=60000)
        text = json.dumps(res, ensure_ascii=False)
        found = sorted(set(KBID_RE.findall(text)))
        ep_refs = [{"kb_id": k, "exists": k in ids, "path": (ids.get(k) or [None])[0]} for k in found]
        ep_status = "ok"
    except Exception as error:
        ep_status = f"unavailable:{type(error).__name__}:{str(error)[:120]}"
    boundary = []
    mount_paths = [Path(m["path"]).expanduser() for m in cfg["mounts"]]
    for cfg_file in (STATE_ROOT / "config").glob("*.json"):
        try:
            text = cfg_file.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for mp in mount_paths:
            if str(mp) in text and cfg_file.name != "knowledge-plane.json":
                boundary.append({"config": cfg_file.name, "mount_path": str(mp)})
    promotions = []
    m = _primary(cfg)
    res = _git(m["path"], "log", "--all", "--format=%h%x09%ad%x09%s", "--date=format:%Y-%m-%d %H:%M", "--", f"{(cfg.get('write') or {}).get('inbox_dir', 'inbox/')}ep-*")
    for line in res.stdout.splitlines():
        h, at, msg = (line.split("\t") + ["", "", ""])[:3]
        promotions.append({"commit": h, "at": at, "message": msg})
    return {"registered_ids": len(ids), "duplicates": duplicates, "dangling_refs": dangling,
            "ep_refs": ep_refs, "ep_scan_status": ep_status,
            "boundary_findings": boundary,
            "boundary_rule": "知识平面挂载路径不得出现在 EP 记忆写入/文档导入配置中；出现即说明可能被误灌进记忆提取。",
            "promotions": promotions}


# --------------------------------------------------------------------------- review / propose

def _review_state(for_update: bool = False) -> dict:
    return (_state_json.read_for_update if for_update else _state_json.read)(REVIEW_STATE_PATH, {})


def _similar(text: str, folder: Path, limit: int = 3) -> list[dict]:
    a = set(terms(text[:4000]))
    out = []
    if not a or not folder.is_dir():
        return out
    for p in folder.glob("*.md"):
        b = set(terms(p.read_text(encoding="utf-8", errors="ignore")[:4000]))
        if not b:
            continue
        score = len(a & b) / len(a | b)
        if score >= 0.25:
            out.append({"path": p.name, "similarity": round(score, 3)})
    return sorted(out, key=lambda x: -x["similarity"])[:limit]


def _merge_target(m: dict, text: str) -> str | None:
    """融合修订提案：frontmatter 里 target 指向已有文档的 kb_id，返回该文档在主库中的相对路径。"""
    fm, _ = parse_frontmatter(text)
    target = str(fm.get("target") or "").strip()
    if not target:
        return None
    rel = _target_rel(m, target)
    if not rel:
        raise ValueError(f"merge_target_not_found:{target}")
    return rel


TARGET_PATH_PREFIX = "path:"


def _target_rel(m: dict, target: str | None) -> str | None:
    """融合目标 → 主库里的相对路径。通常写 kb_id；没有 kb_id 的文件（如宪章）写成 “path:相对路径”。"""
    target = str(target or "").strip()
    if not target:
        return None
    if target.startswith(TARGET_PATH_PREFIX):
        rel = target[len(TARGET_PATH_PREFIX):].strip().lstrip("./")
        row = _db().execute("SELECT rel FROM docs WHERE mount=? AND rel=?", (m["id"], rel)).fetchone()
    else:
        row = _db().execute("SELECT rel FROM docs WHERE mount=? AND kb_id=?", (m["id"], target)).fetchone()
    return row[0] if row else None


def _merged_text(target_text: str, proposal_text: str) -> str:
    """保留目标文档的身份字段（id/type/status 等），来源取并集，正文换成提案里的修订稿。"""
    tfm, _ = parse_frontmatter(target_text)
    pfm, pbody = parse_frontmatter(proposal_text)
    if not tfm:  # 目标本来就没有 frontmatter（如宪章）：只换正文，不给它硬加一段；出处留在提交记录与提案档案里
        return pbody.lstrip("\n")
    keep = {k: v for k, v in tfm.items()}
    srcs = []
    for v in (tfm.get("sources") or []) + (pfm.get("sources") or []):
        if v and v not in srcs:
            srcs.append(v)
    keep["sources"] = srcs
    keep["updated"] = _ep_time.today().isoformat()
    lines = ["---"]
    for k, v in keep.items():
        if isinstance(v, list):
            lines.append(f"{k}:" + ("" if v else " []"))
            lines.extend(f"  - {x}" for x in v)
        else:
            lines.append(f"{k}: {v}")
    lines.append("---")
    return "\n".join(lines) + "\n\n" + pbody.lstrip("\n")


def review_list() -> dict:
    try:
        inbox_autoapply(host="auto")
    except Exception as quiet_exc:
        _note_quiet("knowledge_plane.review_list", quiet_exc)
    cfg = load_config()
    m = _primary(cfg)
    root = Path(m["path"]).expanduser()
    w = cfg.get("write") or {}
    items = _inbox_items(cfg)
    for it in items:
        text = (root / it["path"]).read_text(encoding="utf-8", errors="ignore")
        st = _review_state().get(it["path"]) or {}
        it["blocked_reason"] = st.get("auto_error")
        it["held"] = bool(st.get("held"))
        it["similar_rejected"] = _similar(text, root / w.get("rejected_dir", "inbox/rejected/"))
        it["similar_wiki"] = _similar(text, root / w.get("accept_dir", "wiki/"))
        if (it.get("frontmatter") or {}).get("kind") == "config":
            it["mode"] = "config"
            it["blocked_reason"] = None
            it["detail"] = _proposal_detail(root, m, it, text)
            continue
        try:
            merge_rel = _merge_target(m, text)
        except ValueError as error:
            merge_rel, it["merge_error"] = None, str(error)
        if merge_rel:
            it["mode"] = "merge"
            it["merge_into"] = it["accept_target"] = merge_rel
            it["target_exists"] = False
            merged = _merged_text((root / merge_rel).read_text(encoding="utf-8", errors="ignore"), text)
            import difflib
            it["diff"] = "".join(difflib.unified_diff((root / merge_rel).read_text(encoding="utf-8", errors="ignore").splitlines(True),
                                                      merged.splitlines(True), f"a/{merge_rel}", f"b/{merge_rel}"))[:20000]
            it["detail"] = _proposal_detail(root, m, it, text)
            continue
        it["mode"] = "new"
        target = Path(w.get("accept_dir", "wiki/")) / _accept_name(it["name"], w)
        it["accept_target"] = str(target)
        it["target_exists"] = (root / target).exists()
        if it["target_exists"]:
            diff = subprocess.run(["diff", "-u", str(root / target), str(root / it["path"])], capture_output=True, text=True)
            it["diff"] = diff.stdout[:20000]
        it["detail"] = _proposal_detail(root, m, it, text)
    rejected = []
    rdir = root / w.get("rejected_dir", "inbox/rejected/")
    if rdir.is_dir():
        for p in sorted(rdir.glob("*.md"), key=lambda x: -x.stat().st_mtime):
            txt = p.read_text(encoding="utf-8", errors="ignore")
            reason = re.search(r"拒绝原因[^：:]*[：:]\s*(.+)", txt)
            rejected.append({"path": str(p.relative_to(root)), "name": p.name, "reason": reason.group(1).strip() if reason else None,
                             "mtime": p.stat().st_mtime})
    conn = _db()
    stale = []
    today = _ep_time.today().isoformat()
    for rel in [r[0] for r in conn.execute("SELECT rel FROM docs WHERE mount=? AND rel LIKE 'wiki/%'", (m["id"],))]:
        fm, _ = parse_frontmatter((root / rel).read_text(encoding="utf-8", errors="ignore")) if (root / rel).exists() else ({}, "")
        if fm.get("stale_after") and str(fm["stale_after"]) <= today:
            stale.append({"path": rel, "stale_after": fm["stale_after"], "status": fm.get("status")})
    lint = None
    lint_script = root / "meta/scripts/kb_lint.py"
    if lint_script.exists():
        res = subprocess.run(["python3", str(lint_script)], cwd=str(root), capture_output=True, text=True, timeout=60)
        lint = {"exit": res.returncode, "fails": [l.strip() for l in res.stdout.splitlines() if "[FAIL]" in l],
                "warns": [l.strip() for l in res.stdout.splitlines() if "[WARN]" in l]}
    recent = []
    res = _git(m["path"], "log", "-30", "--format=%H%x09%h%x09%ad%x09%s", "--date=iso-strict")
    prefix = w.get("commit_prefix", "kb(review):")
    ar = _ar()
    try:
        auto = ar.auto_commits(sys.modules[__name__]) if ar else set()
    except Exception:  # noqa: BLE001
        auto = set()
    for line in res.stdout.splitlines():
        full, short, at, msg = (line.split("\t") + ["", "", "", ""])[:4]
        if msg.startswith(prefix):
            try:
                age_h = (_dt.datetime.now(_dt.timezone.utc) - _dt.datetime.fromisoformat(at)).total_seconds() / 3600
            except (ValueError, TypeError):
                age_h = 1e9
            pname = re.search(r"(?:accept|merge|apply-config) (\S+\.md)", msg)
            note = _read_note(root, pname.group(1)) if pname else {}
            window = _undo_window(cfg, short, auto)
            recent.append({"commit": short, "at": at, "message": msg, "undoable": age_h <= window, "undo_window_hours": window,
                           "auto_reflect": bool(ar and ar.is_auto_commit(sys.modules[__name__], short, auto)),
                           "kind": "config" if " apply-config " in msg else None,
                           "explain": note.get("explain"), "rationale": note.get("rationale")})
    return {"inbox": items, "rejected": rejected, "stale": stale, "lint": lint, "recent_actions": recent,
            "require_reject_reason": w.get("require_reject_reason", True)}


def _accept_name(name: str, w: dict) -> str:
    for pre in (w.get("prefixes") or {}).values():
        if name.startswith(pre):
            name = name[len(pre):]
            break
    return re.sub(r"^\d{8}-", "", name)


def _inside(root: Path, rel: str) -> Path:
    p = (root / rel).resolve()
    if root.resolve() not in p.parents:
        raise ValueError("path_outside_mount")
    return p


def _known_to_git(root: Path, rel: str) -> bool:
    return (_git(str(root), "ls-files", "--error-unmatch", "--", rel).returncode == 0
            or _git(str(root), "cat-file", "-e", f"HEAD:{rel}").returncode == 0)


def _commit(root: Path, paths: list[str], message: str, host: str = "auto") -> tuple[bool, str, str]:
    # 从没进过 Git 的文件（例如宿主直接写进 inbox 的提案）删掉后，Git 不认得它的路径，必须跳过
    addable = [p for p in paths if (root / p).exists() or _known_to_git(root, p)]
    if addable:
        add = _git(str(root), "add", "-A", "--", *addable)
        if add.returncode != 0:
            return False, "", add.stderr.strip()
    paths = [p for p in paths if _known_to_git(root, p)]
    if not paths:
        return False, "", "nothing_to_commit"
    res = _git(str(root), "commit", "-m", message, "--", *paths, timeout=180, env_extra=_unlock_env(host))
    out = (res.stdout + "\n" + res.stderr).strip()
    if res.returncode != 0:
        _git(str(root), "reset", "-q", "--", *paths)
        return False, "", out
    h = _git(str(root), "rev-parse", "--short", "HEAD").stdout.strip()
    return True, h, out


def _next_kb_id(conn) -> str:
    day = _ep_time.today().strftime("%Y%m%d")
    used = [r[0] for r in conn.execute("SELECT kb_id FROM docs WHERE kb_id LIKE ?", (f"kb-{day}-%",))]
    nums = [int(x.rsplit("-", 1)[1]) for x in used if x.rsplit("-", 1)[1].isdigit()]
    return f"kb-{day}-{(max(nums) + 1 if nums else 1):03d}"


@_exclusive
def review_accept(path: str, target: str | None = None, host: str = "console") -> dict:
    cfg = load_config()
    m = _primary(cfg)
    root = Path(m["path"]).expanduser()
    w = cfg.get("write") or {}
    src = _inside(root, path)
    if not str(src.relative_to(root.resolve())).startswith(w.get("inbox_dir", "inbox/").rstrip("/")):
        raise ValueError("only_inbox_items_can_be_accepted")
    if parse_frontmatter(src.read_text(encoding="utf-8", errors="ignore"))[0].get("kind") == "config":
        if host != "console" and _human_gate(cfg):
            raise ValueError("config_proposal_needs_human:配置类提案只能在控制台由人采纳")
        return _accept_config(root, m, w, src, host, path)
    merge_rel = None if target else _merge_target(m, src.read_text(encoding="utf-8", errors="ignore"))
    if merge_rel:
        return _accept_merge(root, m, w, src, merge_rel, host, path)
    dest_rel = target or str(Path(w.get("accept_dir", "wiki/")) / _accept_name(src.name, w))
    dest = _inside(root, dest_rel)
    if any(dest_rel.startswith(d) for d in (m.get("readonly_dirs") or [])):
        raise ValueError("cannot_write_readonly_dir")
    if dest.exists():
        raise ValueError(f"target_exists:{dest_rel}（请在 Obsidian 中手动合并后再拒绝或删除该提案）")
    original_text = text = src.read_text(encoding="utf-8", errors="ignore")
    fm, body = parse_frontmatter(text)
    added_id = None
    if not fm.get("id") or "inbox" in str(fm.get("id")):
        added_id = _next_kb_id(_db())
        if fm:
            text = re.sub(r"^(---\s*\n)(?:id:.*\n)?", lambda mm: f"{mm.group(1)}id: {added_id}\n", text, count=1)
        else:
            text = f"---\nid: {added_id}\ntype: concept\nstatus: draft\nsources: []\n---\n\n{text}"
    src_rel = str(src.relative_to(root.resolve()))
    with _undo_if_killed(root, [src_rel, dest_rel, *_note_paths(src.name)]):
        _write_text(dest, text)
        src.unlink()
        moved = _archive_note(root, src.name, "accepted", {"target": dest_rel})
        ok, commit, log = _commit(root, [src_rel, dest_rel, *moved], f"{w.get('commit_prefix', 'kb(review):')} accept {src.name} -> {dest_rel}", host=host)
        if not ok:
            dest.unlink(missing_ok=True)
            _write_text(src, original_text)
            _unarchive(root, moved)
            _git(str(root), "add", "-A", "--", src_rel)  # restore index state of the inbox file
    if not ok:
        audit("write", "accept_refused", host=host, path=path, log=log[-2000:])
        return {"ok": False, "error": "pre_commit_refused", "log": log[-4000:]}
    _clear_review_state(path)
    audit("write", "accept", host=host, path=path, target=dest_rel, commit=commit, kb_id=added_id or fm.get("id"))
    index_build(m["id"], vectors=True)
    res = {"ok": True, "commit": commit, "target": dest_rel, "kb_id": added_id or fm.get("id"), "log": log[-2000:]}
    _gov_after_accept(m, path, res, host)
    return res


def _accept_merge(root: Path, m: dict, w: dict, src: Path, merge_rel: str, host: str, path: str) -> dict:
    """采纳融合修订：用提案正文修订目标文档（保留其 kb_id），删除 inbox 提案，一次提交；失败则原样还原。"""
    if any(merge_rel.startswith(d) for d in (m.get("readonly_dirs") or [])):
        raise ValueError("cannot_write_readonly_dir")
    dest = _inside(root, merge_rel)
    proposal_text = src.read_text(encoding="utf-8", errors="ignore")
    original_target = dest.read_text(encoding="utf-8", errors="ignore")
    merged_from = _replayed_patch(root, src.name, proposal_text, original_target)
    new_len = len(parse_frontmatter(merged_from)[1].strip())
    old_len = len(parse_frontmatter(original_target)[1].strip())
    if old_len and new_len < 0.6 * old_len:  # 融合 = 整篇替换正文；修订稿太短多半只写了片段，会冲掉原文
        raise ValueError(f"merge_body_too_short:修订稿正文 {new_len} 字，原文 {old_len} 字；融合修订要提交完整正文，不能只写新增片段")
    src_rel = str(src.relative_to(root.resolve()))
    with _undo_if_killed(root, [src_rel, merge_rel, *_note_paths(src.name)]):
        _write_text(dest, _merged_text(original_target, merged_from))
        src.unlink()
        moved = _archive_note(root, src.name, "accepted", {"target": merge_rel})
        ok, commit, log = _commit(root, [src_rel, merge_rel, *moved], f"{w.get('commit_prefix', 'kb(review):')} merge {src.name} -> {merge_rel}", host=host)
        if not ok:
            _write_text(dest, original_target)
            _write_text(src, proposal_text)
            _unarchive(root, moved)
            _git(str(root), "add", "-A", "--", src_rel)
    if not ok:
        audit("write", "accept_refused", host=host, path=path, log=log[-2000:])
        return {"ok": False, "error": "pre_commit_refused", "log": log[-4000:]}
    _clear_review_state(path)
    kb_id = parse_frontmatter(original_target)[0].get("id")
    audit("write", "accept", host=host, path=path, target=merge_rel, commit=commit, kb_id=kb_id, mode="merge")
    index_build(m["id"], vectors=True)
    out = {"ok": True, "commit": commit, "target": merge_rel, "kb_id": kb_id, "mode": "merge", "log": log[-2000:]}
    if _control_plane(root, merge_rel):
        out["golden"] = _golden_after(f"auto:{commit} {merge_rel}")
    _gov_after_accept(m, path, out, host)
    return out


def _text_sha(text: str) -> str:
    return hashlib.sha256(text.strip().encode("utf-8", "surrogatepass")).hexdigest()


def _replayed_patch(root: Path, name: str, proposal_text: str, target_text: str) -> str:
    """按条修订的提案里存的是“提案当时的整篇 + 本次改动”。目标在这之后又变过，就把同样的几条改动重新应用到
    现在的正文上；整篇盖上去会冲掉中间那次修订。提案正文被人手改过的，按手改后的正文走。"""
    note = _read_note(root, name)
    base, result = note.get("base_sha256"), note.get("result_sha256")
    head = FM_RE.match(proposal_text)
    current = parse_frontmatter(target_text)[1]
    if not (note.get("ops") and base and head) or _text_sha(current) == base \
            or _text_sha(parse_frontmatter(proposal_text)[1]) != result:
        return proposal_text
    body, _ = apply_rule_patch(current, note["ops"], core_locked=_human_gate())
    return proposal_text[:head.end()] + "\n" + body.strip() + "\n"


def _gov_after_accept(m: dict, inbox_rel: str, res: dict, host: str) -> None:
    """生效后的治理动作（合并账本、补别名、取代标记、增量矛盾查）。任何失败都不影响提案已经生效这件事。"""
    rv = _rev()
    if rv:  # 修订登记与派生产物写入记录（revisions 开关全关时不写任何文件）
        try:
            rv.after_accept(sys.modules[__name__], m, inbox_rel, res, host)
        except Exception as error:  # noqa: BLE001
            audit("write", "revision_lineage_error", host=host, path=inbox_rel, error=str(error)[:300])
    gov = _gov()
    if not gov:
        return
    try:
        _self = sys.modules[__name__]
        gov.on_accept(_self, inbox_rel, res, host)
        gov.incremental_hook(_self, str(res.get("target") or ""), m["id"])
    except Exception as error:
        audit("write", "governance_error", host=host, path=inbox_rel, error=str(error)[:300])


@_exclusive
def review_reject(path: str, reason: str, host: str = "console") -> dict:
    cfg = load_config()
    m = _primary(cfg)
    root = Path(m["path"]).expanduser()
    w = cfg.get("write") or {}
    reason = (reason or "").strip()
    if w.get("require_reject_reason", True) and not reason:
        raise ValueError("reject_reason_required")
    src = _inside(root, path)
    dest_rel = str(Path(w.get("rejected_dir", "inbox/rejected/")) / src.name)
    dest = _inside(root, dest_rel)
    text = src.read_text(encoding="utf-8", errors="ignore")
    fm, body = parse_frontmatter(text)
    note = f"> **拒绝原因**（{_ep_time.today().isoformat()}）：{reason or '未填写'}\n\n"
    if fm:
        end = FM_RE.match(text).end()
        new_text = text[:end] + "\n" + note + text[end:]
    else:
        new_text = note + text
    src_rel = str(src.relative_to(root.resolve()))
    with _undo_if_killed(root, [src_rel, dest_rel, *_note_paths(src.name)]):
        _write_text(dest, new_text)
        src.unlink()
        moved = _archive_note(root, src.name, "rejected", {"reason": reason})
        ok, commit, log = _commit(root, [src_rel, dest_rel, *moved], f"{w.get('commit_prefix', 'kb(review):')} reject {src.name}: {reason[:60]}", host=host)
        if not ok:
            _write_text(src, text)
            dest.unlink(missing_ok=True)
            _unarchive(root, moved)
    if not ok:
        audit("write", "reject_refused", host=host, path=path, log=log[-2000:])
        return {"ok": False, "error": "pre_commit_refused", "log": log[-4000:]}
    _clear_review_state(path)
    audit("write", "reject", host=host, path=path, reason=reason, commit=commit)
    index_build(m["id"], vectors=False)
    return {"ok": True, "commit": commit, "target": dest_rel}


@_exclusive
def review_restore(path: str, host: str = "console") -> dict:
    cfg = load_config()
    m = _primary(cfg)
    root = Path(m["path"]).expanduser()
    w = cfg.get("write") or {}
    src = _inside(root, path)
    dest_rel = str(Path(w.get("inbox_dir", "inbox/")) / src.name)
    dest = _inside(root, dest_rel)
    text = re.sub(r"\n?> \*\*拒绝原因\*\*[^\n]*\n\n?", "\n", src.read_text(encoding="utf-8", errors="ignore"), count=1)
    src_rel = str(src.relative_to(root.resolve()))
    with _undo_if_killed(root, [src_rel, dest_rel]):
        _write_text(dest, text)
        src.unlink()
        ok, commit, log = _commit(root, [src_rel, dest_rel], f"{w.get('commit_prefix', 'kb(review):')} reopen {src.name}", host=host)
    audit("write", "reopen", host=host, path=path, commit=commit, ok=ok)
    return {"ok": ok, "commit": commit, "log": log[-2000:]}


@_exclusive
def review_defer(path: str, days: int = 7, host: str = "console") -> dict:
    state = _review_state(for_update=True)
    until = (_ep_time.today() + _dt.timedelta(days=int(days))).isoformat()
    state[path] = {"deferred_until": until}
    _ensure_root()
    _state_json.write(REVIEW_STATE_PATH, state)
    audit("write", "defer", host=host, path=path, until=until)
    return {"ok": True, "deferred_until": until}


def _unarchive(root: Path, moved: list[str]) -> None:
    """提交失败时把讲解从档案搬回 inbox/notes/。"""
    if len(moved) == 2 and (root / moved[1]).exists():
        data = json.loads((root / moved[1]).read_text(encoding="utf-8"))
        for k in ("outcome", "decided_at", "target", "reason"):
            data.pop(k, None)
        (root / moved[0]).parent.mkdir(parents=True, exist_ok=True)
        (root / moved[0]).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        (root / moved[1]).unlink()


def _clear_review_state(path: str) -> None:
    state = _review_state()  # 读不出来时是空的，下面不会写回
    if path in state:
        state.pop(path)
        _state_json.write(REVIEW_STATE_PATH, state)


def _undo_window(cfg: dict, commit: str, commits: set | None = None) -> float:
    """撤销窗口（小时）：自动复盘生效的修订单独放长（auto_reflect.undo_window_hours，默认 7 天），其余照旧 write.undo_window_hours。"""
    hours = None
    ar = _ar()
    if ar:
        try:
            hours = ar.undo_window_hours(sys.modules[__name__], cfg, commit, commits)
        except Exception as quiet_exc:  # noqa: BLE001
            _note_quiet("knowledge_plane._undo_window", quiet_exc)
    if hours is None:
        hours = float((cfg.get("write") or {}).get("undo_window_hours") or 24)
    rv = _rev()
    if rv and rv.recording_enabled(cfg):  # 观察中的修订：撤销窗口至少覆盖观察期，自动回滚与手动撤销都不会因窗口过期失败
        try:
            hours = max(hours, rv.undo_window_floor(sys.modules[__name__], cfg, commit))
        except Exception as quiet_exc:  # noqa: BLE001
            _note_quiet("knowledge_plane._undo_window", quiet_exc)
    return hours


@_exclusive
def review_undo(commit: str, host: str = "console") -> dict:
    cfg = load_config()
    m = _primary(cfg)
    w = cfg.get("write") or {}
    if not re.fullmatch(r"[0-9a-f]{4,40}", commit or ""):
        raise ValueError("invalid_commit")
    info = _git(m["path"], "log", "-1", "--format=%s%x09%ad", "--date=iso-strict", commit)
    msg, at = (info.stdout.strip().split("\t") + [""])[:2]
    if not msg.startswith(w.get("commit_prefix", "kb(review):")):
        raise ValueError("only_review_commits_can_be_undone")
    age_h = (_dt.datetime.now(_dt.timezone.utc) - _dt.datetime.fromisoformat(at)).total_seconds() / 3600
    if age_h > _undo_window(cfg, commit):
        raise ValueError("undo_window_expired")
    _review_state(for_update=True)  # 撤销后要往里记“不再自动生效”：读不出来就先停，别等回退提交之后才失败
    snap = None
    if " apply-config " in msg:
        snap = next((r for r in reversed(_read_jsonl(CONFIG_HISTORY_PATH, 2000))
                     if str(r.get("commit")) and (str(r["commit"]).startswith(commit) or commit.startswith(str(r["commit"])))), None)
        if not snap:
            raise ValueError("config_snapshot_missing:找不到这次配置采纳的快照，无法安全还原")
        if snap.get("config_after") is not None and CONFIG_PATH.exists() and CONFIG_PATH.read_text(encoding="utf-8") != snap["config_after"]:
            raise ValueError("config_changed_since:采纳后配置又被改过，自动还原会覆盖之后的改动；请先撤销更晚的配置变更")
        if snap.get("golden_after") is not None and GOLDEN_PATH.exists() and GOLDEN_PATH.read_text(encoding="utf-8") != snap["golden_after"]:
            raise ValueError("golden_changed_since:采纳后黄金题集又被改过，请先处理更晚的改动")
    # 关掉目录改名推断：提案档案目录文件少时，Git 会把 inbox/notes → 提案档案 的移动误判成“目录改名”，撤销时与之后新增的档案冲突
    res = _git(m["path"], "-c", "merge.directoryRenames=false", "revert", "--no-edit", commit, timeout=180, env_extra=_unlock_env(host))
    ok = res.returncode == 0
    if not ok:
        _git(m["path"], "revert", "--abort")
    audit("write", "undo", host=host, commit=commit, ok=ok)
    if ok and snap:
        if snap.get("config_before") is not None:
            CONFIG_PATH.write_text(snap["config_before"], encoding="utf-8")
        elif snap.get("config_after") is not None:
            CONFIG_PATH.unlink(missing_ok=True)
        if snap.get("golden_before") is not None:
            GOLDEN_PATH.write_text(snap["golden_before"], encoding="utf-8")
        elif snap.get("golden_after") is not None:
            GOLDEN_PATH.unlink(missing_ok=True)
        audit("config", "undo_config_proposal", host=host, commit=commit)
    if ok:
        restored = _git(m["path"], "show", "--no-renames", "--name-status", "--format=", "HEAD").stdout.splitlines()
        inbox_dir = w.get("inbox_dir", "inbox/").rstrip("/") + "/"
        state = _review_state(for_update=True)
        for line in restored:
            parts = line.split("\t")
            if len(parts) == 2 and parts[0] == "A" and parts[1].startswith(inbox_dir):
                state[parts[1]] = {"held": True, "reason": f"已撤销 {commit}，不再自动生效"}
        _ensure_root()
        _state_json.write(REVIEW_STATE_PATH, state)
        touched = _git(m["path"], "show", "--no-renames", "--name-only", "--format=", commit).stdout.split()
        with REGRESSION_CANDIDATES_PATH.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": _now(), "commit": commit, "title": msg, "host": host,
                                 "files": [f for f in touched if not f.startswith(inbox_dir)][:10]}, ensure_ascii=False) + "\n")
        index_build(m["id"], vectors=True)
        _rev_after_undo([commit], host)
    return {"ok": ok, "log": (res.stdout + res.stderr)[-3000:]}



# ---------------------------------------------------------------------------
# 按条补丁：元认知文档的条目带编号 [g-01]，修订只接受结构化补丁，
# 由下面的确定性代码合并，不再整篇重写。核心区用 <!-- core:begin --> / <!-- core:end --> 锁定。
# ---------------------------------------------------------------------------
RULE_ENTRY_RE = re.compile(r"^(\s*)(?:[-*]|\d+\.)\s+(?:\*\*)?\[([a-z]{1,3})-(\d{2,3})\](?:\*\*)?\s?")
CORE_BEGIN, CORE_END = "<!-- core:begin -->", "<!-- core:end -->"
HISTORY_HEADING = "## 历史（已停用或合并的条目）"
PATCH_OPS = ("ADD", "NARROW", "MERGE", "DEPRECATE")
PATCH_MAX_OPS = 3


def rule_ids(body: str) -> list[str]:
    return [f"{m.group(2)}-{m.group(3)}" for m in (RULE_ENTRY_RE.match(l) for l in body.splitlines()) if m]


def _core_spans(lines: list[str]) -> list[tuple[int, int]]:
    spans, start = [], None
    for i, l in enumerate(lines):
        if l.strip() == CORE_BEGIN:
            start = i
        elif l.strip() == CORE_END and start is not None:
            spans.append((start, i)); start = None
    return spans


def _core_text(body: str) -> str:
    lines = body.splitlines()
    return "\n".join("\n".join(lines[a:b + 1]) for a, b in _core_spans(lines))


def _entry_blocks(lines: list[str]) -> dict:
    """条目 id → (起始行, 结束行不含, 缩进)。条目包含其后更深缩进的续行与子条目。"""
    blocks, i = {}, 0
    # 文末“历史”区里是停用 / 收窄前的旧原文，编号与现行条目相同；只认历史区之前的现行条目，
    # 否则同一条目第二次被收窄时，补丁会改到历史区的旧原文上（2026-12-16 g-38 实际发生）。
    end = next((k for k, l in enumerate(lines) if l.strip() == HISTORY_HEADING), len(lines))
    while i < end:
        m = RULE_ENTRY_RE.match(lines[i])
        if not m:
            i += 1; continue
        indent = len(m.group(1)); j = i + 1
        while j < len(lines):
            l = lines[j]
            if not l.strip() or l.lstrip().startswith("#") or RULE_ENTRY_RE.match(l) and len(RULE_ENTRY_RE.match(l).group(1)) <= indent:
                break
            if len(l) - len(l.lstrip()) <= indent:
                break
            j += 1
        blocks[f"{m.group(2)}-{m.group(3)}"] = (i, j, indent)
        i = j
    return blocks


def _entry_text(lines: list[str], blk) -> str:
    a, b, _ = blk
    first = RULE_ENTRY_RE.sub("", lines[a], count=1)
    return "\n".join([first] + lines[a + 1:b]).strip()


def _render_entry(rid: str, text: str, indent: int, marker: str = "-") -> list[str]:
    text = re.sub(r"^\s*(?:[-*]|\d+\.)\s+", "", text.strip())
    if re.match(r"^\[?[a-z]{1,3}-\d{2,3}\]", text):
        raise ValueError("patch_text_has_id:补丁正文不要自带编号，编号由系统分配")
    out = text.splitlines()
    pad = " " * indent
    return [f"{pad}{marker} [{rid}] {out[0]}"] + [l if l.startswith(pad + "  ") else pad + "  " + l.lstrip() for l in out[1:]]


def apply_rule_patch(body: str, ops: list[dict], today: str | None = None, core_locked: bool = True) -> tuple[str, list[str]]:
    """把补丁确定性地合并进正文，返回 (新正文, 变更说明)。任何不合规的补丁直接报错，不做部分合并。

    core_locked：核心区（core:begin / core:end 之间）是否只能由人改。开着人工闸门时为 True；
    不设人工闸门时由调用方传 False，核心区的条目同样可以按条修订，旧原文照常进“历史”区。
    """
    today = today or _ep_time.today().isoformat()
    if not isinstance(ops, list) or not ops:
        raise ValueError("patch_ops_required")
    if len(ops) > PATCH_MAX_OPS:
        raise ValueError(f"patch_too_many_ops:每批最多 {PATCH_MAX_OPS} 条，请按专题分批")
    core_before = _core_text(body)
    lines = body.splitlines()
    ids = rule_ids(body)
    if not ids:
        raise ValueError("patch_target_not_numbered:目标文档还没有编号条目，首次迁移请提交完整正文")
    prefix = ids[0].split("-")[0]
    history, notes = [], []
    for op in ops:
        kind = str(op.get("op") or "").upper()
        if kind not in PATCH_OPS:
            raise ValueError(f"patch_bad_op:{kind}（只允许 {'/'.join(PATCH_OPS)}）")
        blocks = _entry_blocks(lines)
        spans = _core_spans(lines)
        in_core = lambda rid: any(a <= blocks[rid][0] <= b for a, b in spans)  # noqa: E731

        def need(rid):
            if rid not in blocks:
                raise ValueError(f"patch_unknown_id:{rid}")
            if core_locked and in_core(rid):
                raise ValueError(f"patch_core_locked:{rid} 在锁定核心区，补丁不能改；核心区只能由人修改")
            return blocks[rid]

        if kind == "ADD":
            text = str(op.get("text") or "").strip()
            if len(text) < 6:
                raise ValueError("patch_add_text_required")
            nums = [int(x.split("-")[1]) for x in rule_ids("\n".join(lines))] + [int(x.split("-")[1]) for x in ids]
            rid = f"{prefix}-{max(nums) + 1:02d}"
            if op.get("after"):
                a, b, indent = need(str(op["after"]))
                marker = re.match(r"^\s*([-*]|\d+\.)", lines[a]).group(1)
                lines[b:b] = _render_entry(rid, text, indent, "-" if marker[0].isdigit() else marker)
            elif op.get("section"):
                sec = str(op["section"])
                h = next((i for i, l in enumerate(lines) if l.startswith("#") and sec in l), None)
                if h is None:
                    raise ValueError(f"patch_unknown_section:{sec}")
                end = next((i for i in range(h + 1, len(lines)) if lines[i].startswith("#")), len(lines))
                if core_locked and any(a <= h <= b for a, b in spans):
                    raise ValueError("patch_core_locked:不能往锁定核心区里加条目")
                while end > h + 1 and not lines[end - 1].strip():
                    end -= 1
                lines[end:end] = _render_entry(rid, text, 0)
            else:
                raise ValueError("patch_add_needs_after_or_section")
            notes.append(f"ADD {rid}")
        elif kind == "NARROW":
            rid = str(op.get("id") or "")
            a, b, indent = need(rid)
            text = str(op.get("text") or "").strip()
            if len(text) < 6:
                raise ValueError("patch_narrow_text_required")
            old = _entry_text(lines, blocks[rid])
            marker = re.match(r"^\s*([-*]|\d+\.)", lines[a]).group(1)
            lines[a:b] = _render_entry(rid, text, indent, marker if not marker[0].isdigit() else marker)
            history.append(f"- [{rid}] （{today} 收窄前原文）{old}")
            notes.append(f"NARROW {rid}")
        elif kind == "MERGE":
            rids = [str(x) for x in (op.get("ids") or [])]
            if len(rids) < 2:
                raise ValueError("patch_merge_needs_two_ids")
            text = str(op.get("text") or "").strip()
            if len(text) < 6:
                raise ValueError("patch_merge_text_required")
            for rid in rids:
                need(rid)
            keep = rids[0]
            for rid in rids:
                history.append(f"- [{rid}] （{today} 合并进 {keep} 前原文）{_entry_text(lines, blocks[rid])}")
            for rid in sorted(rids[1:], key=lambda r: -blocks[r][0]):
                a, b, _ = blocks[rid]
                del lines[a:b]
            blocks = _entry_blocks(lines)
            a, b, indent = blocks[keep]
            marker = re.match(r"^\s*([-*]|\d+\.)", lines[a]).group(1)
            lines[a:b] = _render_entry(keep, text, indent, marker)
            notes.append(f"MERGE {'+'.join(rids)} -> {keep}")
        else:  # DEPRECATE
            rid = str(op.get("id") or "")
            a, b, _ = need(rid)
            reason = str(op.get("reason") or "").strip()
            if len(reason) < 4:
                raise ValueError("patch_deprecate_reason_required")
            history.append(f"- [{rid}] （{today} 停用：{reason}）{_entry_text(lines, blocks[rid])}")
            del lines[a:b]
            notes.append(f"DEPRECATE {rid}")
    text = "\n".join(lines).rstrip()
    if history:
        if HISTORY_HEADING not in text:
            text += f"\n\n{HISTORY_HEADING}\n"
        text += "\n" + "\n".join(history)
    if core_locked and _core_text(text) != core_before:
        raise ValueError("patch_core_changed:锁定核心区被改动，补丁拒绝")
    return text.strip() + "\n", notes


# ---------------------------------------------------------------------------
# 提案详情与配置类提案
# ---------------------------------------------------------------------------
EXPLAIN_MIN_CHARS = 80
CONFIG_OPS = ("intent_upsert", "intent_remove", "triggers", "golden_upsert", "golden_remove", "alias_set", "override_set")
ALIAS_MAX_PER_DOC = 8


def _control_plane(root: Path, rel: str) -> bool:
    """与 Git 提交护栏同源：读主库 meta/scripts/kb_guard_rules.py 的禁区清单。"""
    import importlib.util
    f = root / "meta/scripts/kb_guard_rules.py"
    if not f.exists():
        return False
    spec = importlib.util.spec_from_file_location("kb_guard_rules", f)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return bool(mod.is_locked(rel))


def _note_rel(name: str) -> str:
    return NOTES_DIR + Path(name).stem + ".json"


def _read_note(root: Path, name: str) -> dict:
    for rel in (_note_rel(name), ARCHIVE_DIR + Path(name).stem + ".json"):
        f = root / rel
        if f.exists():
            try:
                return json.loads(f.read_text(encoding="utf-8"))
            except Exception as quiet_exc:
                _note_quiet("knowledge_plane._read_note", quiet_exc, expected=(FileNotFoundError,))
                return {}
    return {}


def _note_paths(name: str) -> list[str]:
    return [_note_rel(name), ARCHIVE_DIR + Path(name).stem + ".json"]


def _archive_note(root: Path, name: str, outcome: str, extra: dict | None = None) -> list[str]:
    """采纳或拒绝时把讲解从 inbox/notes/ 移到 meta/提案档案/，返回需要一起提交的路径。"""
    src = root / _note_rel(name)
    if not src.exists():
        return []
    data = json.loads(src.read_text(encoding="utf-8") or "{}")
    data.update({"outcome": outcome, "decided_at": _now(), **(extra or {})})
    dest = root / ARCHIVE_DIR / (Path(name).stem + ".json")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    src.unlink()
    return [_note_rel(name), ARCHIVE_DIR + Path(name).stem + ".json"]


def _config_changes_of(text: str) -> list[dict]:
    m = re.search(r"```json\s*\n(.*?)\n```", text, re.S)
    if not m:
        raise ValueError("config_proposal_without_changes")
    data = json.loads(m.group(1))
    return data.get("changes") if isinstance(data, dict) else data


def _golden_guard(op: str, before: dict | None, case: dict | None, docs: set) -> None:
    """出方案的 AI 不能动考它的题：可以加新的公开题，不能删题、改旧题、往留出集里塞题。
    唯一例外：旧题指向的文档已经改名或移走，允许只改期望路径。要改题由用户在控制台「检索质量」里做。"""
    tail = "（考题不由出方案的 AI 改；题目确实有错时告诉用户，请他在控制台「知识库 → 检索质量」里改）"
    if op == "golden_remove":
        raise ValueError("golden_protected:不能删除考题" + tail)
    if (case or {}).get("split", "dev") != (before or {}).get("split", "dev"):
        raise ValueError("golden_protected:不能往留出集加题或改变题目分组" + tail)
    if not before:
        return
    gone = bool(before.get("expect")) and not any(isinstance(e, dict) and (e.get("mount"), e.get("path")) in docs for e in before["expect"])
    if not gone or case.get("no_answer") or (case.get("stratum") or "") != (before.get("stratum") or ""):
        raise ValueError("golden_protected:不能改已有考题" + tail)


def _config_plan(changes: list[dict], host: str = "console") -> dict:
    """确定性推演一组配置变更：返回新的已存配置、新黄金题集和逐项说明。不写盘。"""
    if not isinstance(changes, list) or not changes:
        raise ValueError("config_changes_required")
    if len(changes) > 20:
        raise ValueError("config_changes_too_many:一次最多 20 项")
    stored = json.loads(CONFIG_PATH.read_text(encoding="utf-8")) if CONFIG_PATH.exists() else {}
    stored = json.loads(json.dumps(stored))
    cfg = load_config()
    golden = _golden(for_update=True)
    docs = set(_db().execute("SELECT mount, rel FROM docs").fetchall())
    items = []
    for ch in changes:
        op = (ch or {}).get("op")
        if op not in CONFIG_OPS:
            raise ValueError(f"config_op_unknown:{op}")
        if op == "intent_upsert":
            it = dict(ch.get("intent") or {})
            for r in it.get("read") or []:
                if (r.get("mount"), r.get("path")) not in docs:
                    raise ValueError(f"config_read_doc_missing:{r.get('mount')}:{r.get('path')}")
            cur = [i for i in (stored.get("intents") or cfg.get("intents") or [])]
            before = next((i for i in cur if i.get("id") == it.get("id")), None)
            stored["intents"] = [i for i in cur if i.get("id") != it.get("id")] + [it]
            reads = "；".join(f"{r['mount']}:{r['path']}" for r in it.get("read") or [])
            items.append({"op": op, "label": f"请求类型「{it.get('name') or it.get('id')}」" + ("（修改）" if before else "（新增）"),
                          "effect": f"你的提问里出现 {'、'.join((it.get('patterns') or [])[:8])} 等词"
                                    + (f"、且不含 {'、'.join(it.get('exclude') or [])}" if it.get("exclude") else "")
                                    + f" 时，钩子会提示 AI 先读：{reads or '（无）'}。",
                          "before": before, "after": it})
        elif op == "intent_remove":
            cur = stored.get("intents") or cfg.get("intents") or []
            before = next((i for i in cur if i.get("id") == ch.get("id")), None)
            if not before:
                raise ValueError(f"config_intent_missing:{ch.get('id')}")
            stored["intents"] = [i for i in cur if i.get("id") != ch.get("id")]
            items.append({"op": op, "label": f"删除请求类型「{before.get('name') or ch.get('id')}」",
                          "effect": "这些词不再触发对应的方法论提示。", "before": before, "after": None})
        elif op == "triggers":
            mounts = json.loads(json.dumps(stored.get("mounts") or cfg["mounts"]))
            mt = next((x for x in mounts if x.get("id") == ch.get("mount")), None)
            if not mt:
                raise ValueError(f"config_mount_missing:{ch.get('mount')}")
            before = list(mt.get("triggers") or [])
            add = [t for t in ch.get("add") or [] if t not in before]
            rem = [t for t in ch.get("remove") or [] if t in before]
            if not add and not rem:
                raise ValueError("config_triggers_noop")
            mt["triggers"] = [t for t in before if t not in rem] + add
            stored["mounts"] = mounts
            items.append({"op": op, "label": f"「{mt.get('name')}」的触发词",
                          "effect": (f"新增 {'、'.join(add)}：提到这些词时钩子会点名该库。" if add else "")
                                    + (f"移除 {'、'.join(rem)}：提到这些词不再点名该库。" if rem else ""),
                          "before": before, "after": mt["triggers"]})
        elif op == "alias_set":
            key = (ch.get("mount"), ch.get("path"))
            if key not in docs:
                raise ValueError(f"alias_doc_missing:{key}")
            new = list(dict.fromkeys(str(x).strip() for x in (ch.get("aliases") or []) if str(x).strip()))
            if len(new) > ALIAS_MAX_PER_DOC or any(len(x) > 40 for x in new):
                raise ValueError(f"alias_too_many_or_long:每篇最多 {ALIAS_MAX_PER_DOC} 条、每条不超过 40 字（别名是口语叫法，不是摘要）")
            cur = json.loads(json.dumps(stored.get("aliases") or cfg.get("aliases") or []))
            before = next((a.get("aliases") for a in cur if (a.get("mount"), a.get("path")) == key), None)
            cur = [a for a in cur if (a.get("mount"), a.get("path")) != key]
            if new:
                cur.append({"mount": key[0], "path": key[1], "aliases": new, "added": _ep_time.today().isoformat(), "evidence": str(ch.get("evidence") or "")[:300]})
            elif before is None:
                raise ValueError("alias_noop")
            stored["aliases"] = cur
            items.append({"op": op, "label": f"「{key[1]}」的口语别名",
                          "effect": ("检索时把这些说法也算作这篇文档的叫法：" + "、".join(new) + "。不改文档原文。") if new else "清空这篇文档的别名。",
                          "before": before, "after": new})
        elif op == "override_set":
            mt, pth = ch.get("mount"), str(ch.get("path") or "").strip()
            is_glob = any(c in pth for c in "*?")
            if not pth or (not is_glob and (mt, pth) not in docs) or mt not in {m["id"] for m in cfg["mounts"]}:
                raise ValueError(f"override_doc_missing:{mt}:{pth}")
            st, vol = str(ch.get("status") or ""), str(ch.get("volatility") or "")
            if (st and st not in DOC_STATUSES) or (vol and vol not in DOC_VOLATILITY):
                raise ValueError(f"override_bad_value:status 只能是 {'/'.join(DOC_STATUSES)}，volatility 只能是 {'/'.join(DOC_VOLATILITY)}")
            cur = json.loads(json.dumps(stored.get("overrides") or cfg.get("overrides") or []))
            before = next((o for o in cur if (o.get("mount"), o.get("path")) == (mt, pth)), None)
            cur = [o for o in cur if (o.get("mount"), o.get("path")) != (mt, pth)]
            if st or vol:
                cur.append({"mount": mt, "path": pth, **({"status": st} if st else {}), **({"volatility": vol} if vol else {}),
                            "note": str(ch.get("note") or "")[:200], "added": _ep_time.today().isoformat()})
            elif before is None:
                raise ValueError("override_noop")
            stored["overrides"] = cur
            items.append({"op": op, "label": f"「{mt}:{pth}」的状态覆写",
                          "effect": ("检索时把它当作" + "、".join(x for x in (f"状态 {st}" if st else "", f"易变性 {vol}" if vol else "") if x)
                                     + "：草稿降权、过期默认不出、易过期的带核对提示。不改原文件。") if (st or vol) else "取消对它的状态覆写。",
                          "before": before, "after": cur[-1] if (st or vol) else None})
        elif op == "golden_upsert":
            case = dict(ch.get("case") or {})
            q = str(case.get("query") or "").strip()
            exp = [] if case.get("no_answer") else (case.get("expect") or [])
            if not q or (not exp and not case.get("no_answer")):
                raise ValueError("golden_case_needs_query_and_expect")
            for e in exp:
                if not isinstance(e, dict) or (e.get("mount"), e.get("path")) not in docs:
                    raise ValueError(f"golden_expect_missing:{e}")
            if case.get("split", "dev") not in GOLDEN_SPLITS or (case.get("stratum") and case["stratum"] not in GOLDEN_STRATA):
                raise ValueError("golden_bad_split_or_stratum")
            before = next((g for g in golden if g.get("query") == q), None)
            if host not in GOLDEN_EDITORS:
                _golden_guard(op, before, case, docs)
            golden = [g for g in golden if g.get("query") != q]
            golden.append({"id": hashlib.sha1(q.encode()).hexdigest()[:10], "query": q, "expect": exp, "note": case.get("note", ""),
                           "split": case.get("split", "dev"), "stratum": case.get("stratum", ""),
                           "added_at": (before or {}).get("added_at") or _now(),
                           **({"no_answer": True} if case.get("no_answer") else {})})
            items.append({"op": op, "label": f"黄金题「{q}」" + ("（修改）" if before else "（新增）"),
                          "effect": ("以后重跑回归时多考这一题：库里没有答案，检索应报“低置信”。" if case.get("no_answer") else
                                     "以后重跑回归时多考这一题：" + "、".join(f"{e['mount']}:{e['path']}" for e in exp) + " 应排进前几名。")
                                    + ("（进留出集，平时不显示名次）" if case.get("split") == "holdout" else ""),
                          "before": before, "after": golden[-1]})
        elif op == "golden_remove":
            before = next((g for g in golden if g.get("id") == ch.get("id")), None)
            if not before:
                raise ValueError(f"golden_case_missing:{ch.get('id')}")
            if host not in GOLDEN_EDITORS:
                _golden_guard(op, before, None, docs)
            golden = [g for g in golden if g.get("id") != ch.get("id")]
            items.append({"op": op, "label": f"删除黄金题「{before.get('query')}」", "effect": "回归不再考这一题。",
                          "before": before, "after": None})
    errs = _validate(_deep_merge(DEFAULT_CONFIG, stored) if "mounts" in stored else _deep_merge(load_config(), stored))
    if errs:
        raise ValueError("config_invalid:" + "；".join(errs))
    return {"stored": stored, "golden": golden,
            "touch_config": any(i["op"] in ("intent_upsert", "intent_remove", "triggers", "alias_set", "override_set") for i in items),
            "touch_index": any(i["op"] == "alias_set" for i in items),
            "touch_golden": any(i["op"].startswith("golden") for i in items), "items": items}


def _accept_config(root: Path, m: dict, w: dict, src: Path, host: str, path: str) -> dict:
    text = src.read_text(encoding="utf-8", errors="ignore")
    plan = _config_plan(_config_changes_of(text), host)
    before_cfg = CONFIG_PATH.read_text(encoding="utf-8") if CONFIG_PATH.exists() else None
    before_golden = GOLDEN_PATH.read_text(encoding="utf-8") if GOLDEN_PATH.exists() else None
    _ensure_root()
    src_rel = str(src.relative_to(root.resolve()))
    with _undo_if_killed(root, [src_rel, *_note_paths(src.name), CONFIG_PATH, GOLDEN_PATH]):
        if plan["touch_config"]:
            _save_config(plan["stored"])
        if plan["touch_golden"]:
            _state_json.write(GOLDEN_PATH, plan["golden"])
        src.unlink()
        moved = _archive_note(root, src.name, "accepted")
        ok, commit, log = _commit(root, [src_rel, *moved], f"{w.get('commit_prefix', 'kb(review):')} apply-config {src.name}", host=host)
        if not ok:
            if before_cfg is not None and plan["touch_config"]:
                _write_text(CONFIG_PATH, before_cfg)
            if before_golden is not None and plan["touch_golden"]:
                _write_text(GOLDEN_PATH, before_golden)
            _write_text(src, text)
            _unarchive(root, moved)
            _git(str(root), "add", "-A", "--", src_rel, *[x for x in moved if x.startswith(NOTES_DIR)])
    if not ok:
        audit("write", "accept_refused", host=host, path=path, log=log[-2000:])
        return {"ok": False, "error": "pre_commit_refused", "log": log[-4000:]}
    with CONFIG_HISTORY_PATH.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"at": _now(), "commit": commit, "path": path,
                             "config_before": before_cfg if plan["touch_config"] else None,
                             "config_after": CONFIG_PATH.read_text(encoding="utf-8") if plan["touch_config"] else None,
                             "golden_before": before_golden if plan["touch_golden"] else None,
                             "golden_after": GOLDEN_PATH.read_text(encoding="utf-8") if plan["touch_golden"] else None},
                            ensure_ascii=False) + "\n")
    _clear_review_state(path)
    audit("config", "apply_config_proposal", host=host, path=path, commit=commit, changes=[i["label"] for i in plan["items"]])
    if plan.get("touch_index"):
        index_build(vectors=True)  # 别名变了：只重建指纹变化的那几篇
    return {"ok": True, "commit": commit, "target": "配置", "mode": "config", "log": log[-2000:],
            "golden": _golden_after(f"auto:{commit} 配置")}


def _rule_entry_diff(old_body: str, new_body: str) -> list[dict]:
    a, b = old_body.splitlines(), new_body.splitlines()
    ea, eb = _entry_blocks(a), _entry_blocks(b)
    out = []
    for rid in sorted(set(ea) | set(eb), key=lambda x: (x.split("-")[0], int(x.split("-")[1]))):
        ta = "\n".join(a[ea[rid][0]:ea[rid][1]]).strip() if rid in ea else None
        tb = "\n".join(b[eb[rid][0]:eb[rid][1]]).strip() if rid in eb else None
        if ta != tb:
            out.append({"id": rid, "change": "新增" if ta is None else "移入历史" if tb is None else "改写", "before": ta, "after": tb})
    return out


def _section_changes(old_body: str, new_body: str) -> list[str]:
    def secs(t):
        out, cur = {}, "（开头）"
        for line in t.splitlines():
            if line.startswith("## "):
                cur = line[3:].strip()
            out[cur] = out.get(cur, "") + line + "\n"
        return out
    sa, sb = secs(old_body), secs(new_body)
    res = []
    for k in list(dict.fromkeys(list(sa) + list(sb))):
        if k not in sa:
            res.append(f"新增小节：{k}")
        elif k not in sb:
            res.append(f"删除小节：{k}")
        elif sa[k] != sb[k]:
            res.append(f"改动小节：{k}")
    return res


def _proposal_detail(root: Path, m: dict, it: dict, text: str) -> dict:
    """采纳前详情：提案人写的讲解 + 系统确定性核对的影响。讲解可能美化，影响清单不依赖 AI 措辞。"""
    fm, body = parse_frontmatter(text)
    note = _read_note(root, it["name"])
    srcs = [str(x) for x in (fm.get("sources") or [])]
    rationale = next((x.split(":", 1)[1].strip() for x in srcs if x.startswith("rationale:")), None) or note.get("rationale")
    evidence = [x for x in srcs if not x.startswith(("patch:", "rationale:", "proposed-by:"))]
    d = {"explain": note.get("explain"), "rationale": rationale, "evidence": evidence, "impact": [], "entries": [], "config": []}
    if fm.get("kind") == "config":
        d["kind"], d["kind_label"] = "config", "配置变更"
        d["rationale"] = d["rationale"] or (re.split(r"\n## 变更内容", body)[0].split("## 说明", 1)[-1].strip() or None)
        try:
            plan = _config_plan(_config_changes_of(text))
            d["config"] = plan["items"]
            d["what"] = "修改 EP 知识库配置：" + "；".join(i["label"] for i in plan["items"])
            d["impact"] = [i["effect"] for i in plan["items"]]
            d["impact"].append("配置属于控制面：会改变之后每一轮 AI 怎么被提示、怎么被考核，所以只能由你在这里采纳，不会自动生效。")
        except Exception as error:
            d["what"], d["error"] = "配置变更（推演失败）", str(error)
        d["impact"].append("采纳后 24 小时内可在「最近生效」撤销：配置与黄金题会还原到采纳前的快照。")
        return d
    target_rel = it.get("merge_into")
    if target_rel:
        old = parse_frontmatter((root / target_rel).read_text(encoding="utf-8", errors="ignore"))[1]
        entries = _rule_entry_diff(old, body) if rule_ids(old) else []
        d["kind"], d["kind_label"] = ("patch", "按条修订") if entries else ("merge", "融合修订")
        d["entries"] = entries
        d["what"] = (f"按条修订 {target_rel}：" + "；".join(f"{e['change']} {e['id']}" for e in entries)) if entries \
            else f"融合修订 {target_rel}（用修订稿替换正文，保留 kb_id）"
        if not entries:
            d["impact"] += _section_changes(old, body)
        d["impact"].append(f"正文 {len(old.strip())} 字 → {len(body.strip())} 字。")
    else:
        d["kind"], d["kind_label"] = "new", "新建"
        target_rel = it.get("accept_target")
        d["what"] = f"新建文档 {target_rel}（type={fm.get('type')}，status={fm.get('status')}）"
        d["impact"].append("采纳后进入检索：相关提问时它会出现在结果里；status=draft 的文档在排序上会被降权，不能当现行规则。")
    if target_rel and _control_plane(root, target_rel):
        d["control_plane"] = True
        d["impact"].insert(0, "这是控制面文件（规则的规则）：会改变之后所有 AI 怎么沉淀、怎么读取、怎么防退化，所以必须人工采纳。")
    d["impact"].append("采纳后 24 小时内可在「最近生效」一键撤销（Git 回退）。")
    return d


# 信号权重（飞轮燃料）：带外部锚点的信号重，AI 无锚点的自省轻（自我反思缺外部验证时信噪比很低）。
# 同一条目累计 ≥2 分才够提按条补丁。
NOTE_SOURCES = {"agent", "user_marker", "post_edit"}
# 这次摩擦的根因落在哪：决定下一步是改规则、加规则，还是根本不该动规则
NOTE_DIAGNOSES = {
    "not_followed": "规则是对的，但没被照做",
    "rule_wrong": "规则本身有错、过宽或过时",
    "rule_missing": "没有规则管这件事",
    "tool_defect": "工具或代码的毛病（能复现；规则没错，改规则也修不好）",
    "not_rule": "不是规则的问题（知识盲区、提问不清或一次性需求）",
}
DIAGNOSIS_NEXT = {
    "not_followed": "规则没被照做时不要再加新规则：加了同样不会被照做。攒够后把它挪到动作发生的地方（工具返回值、钩子点名、代码检查），或收窄成更可执行的一句。",
    "rule_wrong": "规则有错或过时是最该先处理的一类：过时的规则会被照做并压过事实。攒到 1 条外部信号即可提 NARROW 或 DEPRECATE。",
    "rule_missing": "规则空白先进候选：同类情况在不同日子或不同宿主再出现，够了证据闸门再提 ADD。",
    "tool_defect": "已记进工具缺陷清单：不等用户纠正、不进规则复盘，直接改代码。evidence 写清怎么复现；修好后在提案 sources 或提交说明里引用 note:<id> 关闭。",
    "not_rule": "已记为“不是规则的问题”，不计分，不会推动任何修订。",
}
NO_WEIGHT_DIAGNOSES = {"not_rule", "tool_defect"}  # 不推动规则修订：前者无事可做，后者该改的是代码


def note_weight(n: dict) -> float:
    if n.get("diagnosis") in NO_WEIGHT_DIAGNOSES:
        return 0.0  # 不是规则的问题就不计分，哪怕它来自用户纠正：先于下面的来源判断
    if n.get("source") == "user_marker":
        return 2.0  # 用户亲口标记：零误报
    if n.get("kind") == "correction":
        return 2.0  # 用户纠正（AI 代记，但锚在用户原话上）
    if n.get("source") == "post_edit":
        return 1.0  # 生效后被大幅改写：外部摩擦
    if n.get("kind") == "praise":
        return 0.0  # 认可不推动修订，只作反例保护
    return 0.5      # AI 自检写的“没覆盖 / 与实际冲突”：无外部锚点，降权


USER_MARKER_RE = re.compile(r"^\s*(?:元认知|#meta)\s*(认可|赞|好评)?\s*[：:]\s*(.+)", re.S)


def capture_user_marker(prompt: str, host: str = "hook", check_id: str | None = None) -> dict | None:
    """用户以“元认知：……”开头说的话，原样记为最高权重的元认知信号（显式标记，零误报）。"""
    m = USER_MARKER_RE.match(str(prompt or ""))
    if not m:
        return None
    body = m.group(2).strip()
    if len(body) < 2:
        return None
    allowed = ((load_config().get("routing") or {}).get("allowed_hosts") or [])
    if host not in allowed:  # 宿主 ID 常带变体后缀（claude-desktop、codex-cli）：归到名单里的基名
        base = re.split(r"[-_]", str(host or ""))[0].lower()
        host = base if base in allowed else host
    text = ("用户标记：" + body)[:600]
    if len(text) < 10:
        text = (text + "（用户显式标记的元认知信号）")[:600]
    return meta_note(text, kind="praise" if m.group(1) else "correction", evidence="用户原话（显式标记）", host=host,
                     check_id=check_id, source="user_marker")


def note_day(n: dict) -> str:
    """信号算在哪一天：事后补记的按事情发生那天（occurred_at），当场记的按写入时间。"""
    return str(n.get("occurred_at") or n.get("at") or "")[:10]


def meta_note(text: str, kind: str = "gap", rules: list[str] | None = None, evidence: str = "", host: str = "console",
              check_id: str | None = None, source: str = "agent", diagnosis: str = "", occurred_at: str | None = None,
              event: str | None = None) -> dict:
    """记一条元认知信号。不改任何规则：只留证据，复盘时归并，攒够再按条修订（单源不升格）。

    diagnosis（可选）：not_followed 规则对但没照做 / rule_wrong 规则有错或过时 / rule_missing 没有规则 / tool_defect 工具的毛病 / not_rule 不是规则的问题。
    occurred_at / event（可选，从历史对话补记时用，见 mine-friction.py）：occurred_at 是事情发生的时间，
    证据闸门按它算“哪一天”，否则一次补记的几十条会全部挤在补记当天、只算一个单位；
    event 是事件的稳定编号，同一编号已记过就原样返回，不重复写。
    """
    cfg = load_config()
    if host not in ((cfg.get("routing") or {}).get("allowed_hosts") or []):
        raise ValueError(f"host_not_allowed:{host}")
    text, evidence = (text or "").strip(), (evidence or "").strip()
    if kind not in NOTE_KINDS:
        raise ValueError(f"note_kind:{'/'.join(NOTE_KINDS)}")
    if not (10 <= len(text) <= 600):
        raise ValueError("note_text_length:10–600 字，写清发生了什么、哪条规则没管到")
    for pat in (cfg.get("privacy") or {}).get("secret_patterns") or []:
        if re.search(pat, text) or re.search(pat, evidence):
            raise ValueError("secret_detected_refused")
    m = _primary(cfg)
    root = Path(m["path"]).expanduser()
    rules = [str(r).strip() for r in (rules or []) if str(r).strip()][:8]
    nid = "n-" + hashlib.sha1((text + _now()).encode()).hexdigest()[:8]
    if source not in NOTE_SOURCES:
        raise ValueError(f"note_source:{'/'.join(sorted(NOTE_SOURCES))}")
    diagnosis = (diagnosis or "").strip()
    if diagnosis and diagnosis not in NOTE_DIAGNOSES:
        raise ValueError(f"note_diagnosis:{'/'.join(NOTE_DIAGNOSES)}")
    row = {"id": nid, "at": _now(), "kind": kind, "text": text, "rules": rules, "evidence": evidence[:600], "host": host,
           "check_id": check_id or None, "source": source}
    if diagnosis:
        row["diagnosis"] = diagnosis
    f = root / NOTES_LOG
    event = (event or "").strip()
    if event:
        if not re.fullmatch(r"[A-Za-z0-9_.:-]{4,64}", event):
            raise ValueError("note_event:事件编号只能是 4–64 位的字母、数字和 -_.:")
        for old in _read_jsonl(f):
            if old.get("event") == event:
                return {"ok": True, "duplicate": True, "id": old.get("id"), "note": "这个事件已经记过，没有重复写入。"}
        row["event"] = event
    if occurred_at:
        when = _parse_at(occurred_at)
        if not when:
            raise ValueError("note_occurred_at:要 ISO 8601 时间，如 2026-12-13T20:26:00-08:00")
        if when > _dt.datetime.now().astimezone() + _dt.timedelta(minutes=5):
            raise ValueError("note_occurred_at:发生时间不能晚于现在")
        row["occurred_at"] = when.isoformat(timespec="seconds")
    f.parent.mkdir(parents=True, exist_ok=True)
    with f.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    ok, commit, log = _commit(root, [NOTES_LOG], f"kb(note): {NOTE_KINDS[kind]} {text[:40]}", host=host)
    if not ok:
        lines = f.read_text(encoding="utf-8").splitlines()
        f.write_text("\n".join(l for l in lines if nid not in l) + ("\n" if len(lines) > 1 else ""), encoding="utf-8")
        return {"ok": False, "error": "pre_commit_refused", "log": log[-2000:]}
    (KP_ROOT / "friction-cache.json").unlink(missing_ok=True)
    audit("write", "meta_note", host=host, id=nid, note_kind=kind, rules=rules, check_id=check_id or None)
    return {"ok": True, "id": nid, "commit": commit, "diagnosis": diagnosis or None,
            "note": "已记为元认知信号。不要当场改规则：复盘（kb_reflect）时按涉及条目归并，攒够证据再按条修订；修订提案的 sources 写上 note:" + nid + " 表示已处理。"
                    + (DIAGNOSIS_NEXT[diagnosis] if diagnosis else "下次可以带上 diagnosis（规则对但没照做 / 规则有错 / 没有规则 / 工具的毛病 / 不是规则的问题），复盘时能直接分流。")}


def _notes_by_id(root: Path, ids) -> dict:
    ids, out = set(ids), {}
    f = root / NOTES_LOG
    if ids and f.exists():
        for line in f.read_text(encoding="utf-8").splitlines():
            try:
                n = json.loads(line)
            except ValueError:
                continue
            if n.get("id") in ids:
                out[n["id"]] = n
    return out


def is_tool_defect(n: dict) -> bool:
    """还没修的工具缺陷：走“改代码”这条路，不占规则复盘的名额，也不会被“证据不足”暂缓。"""
    return not n.get("resolved") and n.get("diagnosis") == "tool_defect"


def _evidence_units(notes) -> dict:
    """把一组信号折成独立证据：同一宿主同一天算一个单位，取其中最重的一条（一次调试里连续纠正不重复计数）。"""
    units: dict[tuple, float] = {}
    diag: dict[str, int] = {}
    for n in notes:
        w = note_weight(n)
        if w <= 0:
            continue
        key = (str(n.get("host") or ""), note_day(n))
        units[key] = max(units.get(key, 0.0), w)
        d = n.get("diagnosis") or "unspecified"
        diag[d] = diag.get(d, 0) + 1
    return {"units": len(units), "days": len({k[1] for k in units}), "hosts": len({k[0] for k in units}),
            "score": round(sum(units.values()), 2), "user_anchored": any(note_weight(n) >= 2 for n in notes), "diagnosis": diag}


def evidence_of(root: Path, sources) -> dict:
    ids = sorted({i for s in (sources or []) for i in re.findall(r"note:(n-[0-9a-f]{8})", str(s))})
    found = _notes_by_id(root, ids)
    ev = _evidence_units(found.values())
    ev.update({"notes": len(found), "unknown_notes": [i for i in ids if i not in found]})
    return ev


def _evidence_gate(cfg: dict, root: Path, ops: list[dict], sources, host: str) -> dict:
    """新增条目的证据闸门。不过线直接报错（信号留在待改进记录里继续攒），不做部分放行。"""
    ev = evidence_of(root, sources)
    g = ((cfg.get("write") or {}).get("evidence_gate") or {})
    adds = [o for o in (ops or []) if str(o.get("op") or "").upper() == "ADD"]
    if not adds or not g.get("enabled", True) or host == "console":
        ev["basis"] = "not_required"
        return ev
    need_score, need_days, cross = float(g.get("add_min_score", 3.0)), int(g.get("add_min_days", 2)), float(g.get("cross_host_min_score", 2.0))
    d = ev["diagnosis"]
    if d.get("not_followed", 0) > sum(d.values()) / 2:
        raise ValueError("evidence_points_to_compliance:引用的信号多数是“规则对但没照做”。再加一条规则同样不会被照做，还会稀释其余规则；"
                         "改用 NARROW 把原条目写得更可执行，或用 config_changes 的 intent_upsert 让钩子在这类请求上点名要读的文档，"
                         "能机械判定的交给代码检查。")
    if all(str(o.get("severity") or "") == "hard" for o in adds) and ev["user_anchored"]:
        ev["basis"] = "hard_one_shot"
    elif ev["hosts"] >= 2 and ev["score"] >= cross:
        ev["basis"] = "cross_host"
    elif ev["score"] >= need_score and ev["days"] >= need_days:
        ev["basis"] = "repeated"
    else:
        raise ValueError(f"evidence_insufficient:新增条目的证据不够（现有 {ev['units']} 个独立证据单位、跨 {ev['days']} 天、{ev['hosts']} 个宿主、合计 {ev['score']} 分；"
                         f"需要 ≥{need_score:g} 分且跨 ≥{need_days} 天，或跨 ≥2 个宿主且 ≥{cross:g} 分）。"
                         "sources 里用 note:<id> 引用依据的信号；还不够就先不提，同类情况再出现时继续用 kb_note 记。"
                         "数据破坏、编造这类硬底线可给该条补丁加 severity=hard，凭一条锚在用户原话上的信号（用户纠正或“元认知：”标记）即可。")
    return ev


def _meta_signals(root: Path, since_iso: str) -> dict:
    """读提案档案与待改进记录：采纳/拒绝与理由、讲解覆盖率、未处理的纠正与缺口（按条目归并）。"""
    arch = []
    adir = root / ARCHIVE_DIR
    if adir.is_dir():
        for f in sorted(adir.glob("*.json")):
            try:
                d = json.loads(f.read_text(encoding="utf-8"))
            except Exception as quiet_exc:
                _note_quiet("knowledge_plane._meta_signals", quiet_exc, expected=(FileNotFoundError,))
                continue
            if str(d.get("decided_at") or "") >= since_iso:
                arch.append({"name": f.stem, **{k: d.get(k) for k in ("title", "host", "outcome", "reason", "target", "decided_at")},
                             "has_explain": bool(d.get("explain"))})
    notes = []
    nf = root / NOTES_LOG
    if nf.exists():
        for line in nf.read_text(encoding="utf-8").splitlines():
            try:
                n = json.loads(line)
            except ValueError:
                continue
            if str(n.get("at") or "") >= since_iso:
                notes.append(n)
    # 已处理：任何提案（inbox、档案、wiki 提交信息）引用了 note:<id>
    cited = set()
    # 被撤销后搁置（held）的提案不算处理过：用户撤销了那次修订，它依据的信号要重新打开
    held = {k for k, v in _review_state().items() if isinstance(v, dict) and v.get("held")}
    for folder in (root / "inbox", adir):
        if folder.is_dir():
            for f in list(folder.glob("*.md")) + list(folder.glob("*.json")):
                if str(f.relative_to(root)) in held:
                    continue
                cited.update(re.findall(r"note:(n-[0-9a-f]{8})", f.read_text(encoding="utf-8", errors="ignore")))
    cited.update(re.findall(r"note:(n-[0-9a-f]{8})", _git(str(root), "log", "-200", "--format=%B").stdout))
    # 已生效的修订把 note:<id> 写进目标文档的 sources（融合时来源取并集），也算已处理
    for folder in (root / "meta", root / "wiki"):
        if folder.is_dir():
            for f in folder.rglob("*.md"):
                try:
                    head = f.read_text(encoding="utf-8", errors="ignore")[:8000]
                except OSError:
                    continue
                if "note:n-" in head:
                    cited.update(re.findall(r"note:(n-[0-9a-f]{8})", head))
    for n in notes:
        n["resolved"] = n["id"] in cited
    _mark_deferred(root, notes)
    by_rule: dict[str, int] = {}
    for n in notes:
        if not n["resolved"]:
            for r in n.get("rules") or ["（未指明条目）"]:
                by_rule[r] = by_rule.get(r, 0) + note_weight(n)
    return {"archive": arch, "notes": notes, "tool_defects": [n for n in notes if is_tool_defect(n)], "open_by_rule": dict(sorted(by_rule.items(), key=lambda x: -x[1])),
            "post_edits": _post_edit_signals(root, since_iso)}


# 自动复盘的结案记录（kb_auto_reflect 写，进 Git）：关闭的信号以 note:<id> 引用，沿用上面“被引用即已处理”的判定；
# 暂缓的信号只写裸编号（不带 note: 前缀，不会被当成已处理），由 _mark_deferred 标成 deferred。
# 撤销这次结案提交（review_undo）文件就随之消失，关闭与暂缓一并恢复。
AUTO_DISPOSITION_PREFIX = "自动复盘结案-"


def _deferral_index(root: Path) -> dict[str, dict]:
    """每条信号最近一次被判“暂缓”的记录：{note_id: {at, until, rules, reason, run}}（按结案时间取最新）。"""
    out: dict[str, dict] = {}
    adir = root / ARCHIVE_DIR
    if not adir.is_dir():
        return out
    for f in sorted(adir.glob(AUTO_DISPOSITION_PREFIX + "*.json")):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except Exception as quiet_exc:
            _note_quiet("knowledge_plane._deferral_index", quiet_exc, expected=(FileNotFoundError,))
            continue
        for item in d.get("deferred") or []:
            nid = str((item or {}).get("id") or "")
            if not re.fullmatch(r"n-[0-9a-f]{8}", nid):
                continue
            rec = {"at": d.get("at"), "until": item.get("until"), "rules": item.get("rules") or [], "reason": item.get("reason"),
                   "diagnosis": item.get("diagnosis"), "run": d.get("run"), "examined": d.get("examined") or []}
            if str(rec["at"] or "") >= str((out.get(nid) or {}).get("at") or ""):
                out[nid] = rec
    return out


def _mark_deferred(root: Path, notes: list[dict]) -> None:
    """暂缓中的信号标 deferred（不计入自动复盘门槛）。到期，或之后出现指向同一条目的新信号（未处理），就重新打开。"""
    idx = _deferral_index(root)
    if not idx:
        return
    import datetime as _dt
    now = _dt.datetime.now().astimezone()
    for n in notes:
        rec = idx.get(str(n.get("id")))
        if n.get("resolved") or not rec:
            continue
        if rec.get("diagnosis") == "tool_defect":  # 复盘判定是工具的毛病：转进缺陷清单，不设到期日
            n["diagnosis"] = "tool_defect"
        if n.get("diagnosis") == "tool_defect":
            continue
        until = _parse_at(rec.get("until"))
        if not until or until <= now:
            n["deferral_expired"] = rec
            continue
        keys = set(rec.get("rules") or []) | set(n.get("rules") or [])
        seen = set(rec.get("examined") or [])  # 那次复盘已经看过的信号不算“新信号”
        newer = next((m for m in notes if m is not n and not m.get("resolved") and m.get("id") not in seen
                      and str(m.get("at") or "") >= str(rec.get("at") or "")[:19] and keys & set(m.get("rules") or [])), None)
        if newer:
            n["deferral_reopened_by"] = newer.get("id")
            continue
        n["deferred"] = rec


POST_EDIT_WINDOW_H = 24
POST_EDIT_RATIO = 0.3
AUTO_SUBJECTS = ("kb(propose)", "kb(review)", "kb(note)")


def _post_edit_signals(root: Path, since_iso: str) -> list[dict]:
    """AI 自动生效的内容，24 小时内又被改写 ≥30% 行：说明那次沉淀的判断有问题（外部摩擦，零 Token）。

    比对对象是生效提交之后、窗口内最后一次非自动提交；窗口还没过完时也算上工作区里没提交的改动。
    """
    import datetime as _dt
    out = []
    log = _git(str(root), "log", f"--since={since_iso}", "--format=@@%H|%cI|%s", "--name-only", "--", "wiki/").stdout
    commits, cur = [], None
    for line in log.splitlines():
        if line.startswith("@@"):
            h, at, subj = (line[2:].split("|", 2) + ["", ""])[:3]
            cur = {"hash": h, "at": at, "subject": subj, "files": []}
            commits.append(cur)
        elif line.strip() and cur is not None and line.strip().endswith(".md"):
            cur["files"].append(line.strip())
    commits.reverse()  # 从旧到新
    now = _dt.datetime.now().astimezone()
    for i, c in enumerate(commits):
        if not c["subject"].startswith(("kb(propose)", "kb(review)")):
            continue
        t0 = _parse_at(c["at"])
        if not t0:
            continue
        deadline = t0 + _dt.timedelta(hours=POST_EDIT_WINDOW_H)
        for f in c["files"]:
            later = [x for x in commits[i + 1:] if f in x["files"] and (_parse_at(x["at"]) or deadline) <= deadline]
            if any(x["subject"].startswith(("kb(propose)", "kb(review)")) for x in later):
                continue  # 又被一次自动生效覆盖：交给那一次去算
            manual = [x for x in later if not x["subject"].startswith(AUTO_SUBJECTS)]
            args = ["diff", "--numstat", c["hash"]]
            if manual:
                args.append(manual[-1]["hash"])
            elif now > deadline:
                continue
            numstat = _git(str(root), *args, "--", f).stdout.strip().split("\t")
            if len(numstat) < 2 or not numstat[0].isdigit():
                continue
            changed = int(numstat[0]) + int(numstat[1])
            base = _git(str(root), "show", f"{c['hash']}:{f}").stdout.count("\n") or 1
            if changed / base >= POST_EDIT_RATIO:
                out.append({"file": f, "commit": c["hash"][:8], "at": c["at"], "subject": c["subject"][:80],
                            "changed_lines": changed, "ratio": round(changed / base, 2),
                            "by": manual[-1]["hash"][:8] if manual else "worktree"})
    return out


def review_pending() -> dict:
    """轻量：现在有哪些提案要用户决定（先跑一次自动生效，剩下的就是要人决定的；延后中的不算）。供控制台轮询角标。"""
    try:
        inbox_autoapply(host="auto")
    except Exception as quiet_exc:
        _note_quiet("knowledge_plane.review_pending", quiet_exc)
    cfg = load_config()
    if not cfg.get("mounts"):
        return {"count": 0, "items": []}
    items = _pending_items(cfg)
    fr = friction_summary()
    ar = _ar()
    nxt = None
    if ar:
        try:
            nxt = ar.due(sys.modules[__name__], friction=fr)
            nxt = {"state": nxt["state"], "text": nxt["text"], "enabled": nxt["state"] != "disabled"}
        except Exception as quiet_exc:  # noqa: BLE001
            _note_quiet("knowledge_plane.review_pending", quiet_exc)
            nxt = None
    return {"count": len(items), "items": items, "friction": fr, "auto_reflect": nxt}


FRICTION_BADGE_MIN = 5            # 未处理的摩擦信号攒到这个数，控制台「飞轮与元认知」标签显示红色角标、提示复盘
FRICTION_CACHE_TTL_S = 600


def friction_summary(days: int = 30) -> dict:
    """轻量：近 N 天还没处理的摩擦信号数（用户纠正 / 显式标记 / AI 自检 / 生效后被改写；认可不算）。

    供控制台每分钟轮询的角标用，结果在状态目录缓存 10 分钟（git log 与 diff 不必每分钟跑）。
    """
    cache = KP_ROOT / "friction-cache.json"
    try:
        c = json.loads(cache.read_text(encoding="utf-8"))
        if time.time() - float(c.get("ts") or 0) < FRICTION_CACHE_TTL_S and c.get("days") == days and "fingerprint" in c["value"]:
            return c["value"]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    value = friction_compute(days)
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps({"ts": time.time(), "days": days, "value": value}, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
    return value


def friction_compute(days: int = 30) -> dict:
    """friction_summary 的计算本体（不读写缓存）。fingerprint 是这批未处理信号的指纹：信号没变，自动复盘不重复花模型。"""
    cfg = load_config()
    if not cfg.get("mounts"):
        return {"count": 0, "threshold": FRICTION_BADGE_MIN, "ripe": False, "by_kind": {}, "fingerprint": ""}
    sig = _meta_signals(Path(_primary(cfg)["path"]).expanduser(), _since(days).isoformat())
    by_kind: dict[str, int] = {}
    keys = []
    deferred = 0
    for n in sig["notes"]:
        if is_tool_defect(n):
            continue
        if not n["resolved"] and n.get("kind") != "praise" and n.get("deferred"):
            deferred += 1  # 暂缓中：不计入门槛，也不进指纹（出现同一条目的新信号或到期后重新计入）
            continue
        if not n["resolved"] and n.get("kind") != "praise":
            k = "user_marker" if n.get("source") == "user_marker" else n.get("kind") or "gap"
            by_kind[k] = by_kind.get(k, 0) + 1
            keys.append(str(n.get("id")))
    if sig.get("post_edits"):
        by_kind["post_edit"] = len(sig["post_edits"])
        keys += [f"{p.get('commit')}:{p.get('file')}" for p in sig["post_edits"]]
    count = sum(by_kind.values())
    fp = hashlib.sha1("\n".join(sorted(keys)).encode()).hexdigest()[:12] if keys else ""
    return {"count": count, "threshold": FRICTION_BADGE_MIN, "ripe": count >= FRICTION_BADGE_MIN, "by_kind": by_kind, "fingerprint": fp,
            "deferred": deferred,
            "tool_defects": [{"id": n.get("id"), "at": n.get("at"), "text": str(n.get("text") or "")[:120]} for n in sig["tool_defects"]]}


def lag_metrics(days: int = 90) -> dict:
    """飞轮是否真的在变好的三个滞后指标（窗口默认 90 天：单人低流量，30 天样本太少）。只读。

    - 同类纠正复发率：用户纠正里，同一条目此前已被纠正过的占比。飞轮在转，这个数应逐月下降。
    - 每 10 次沉淀的人工介入：拒绝 + 撤销 + 生效后被大幅改写，折算到每 10 次提案。越低说明 AI 越懂你要什么。
    - 首次免返工率：自动 / 人工生效的提案里，没被撤销、也没在 24 小时内被改写 ≥30% 的占比。
    样本少于 5 时只给计数、不给比率（避免小样本的假精确）。
    """
    cfg = load_config()
    root = Path(_primary(cfg)["path"]).expanduser()
    since = _since(days)
    sig = _meta_signals(root, since.isoformat())
    rows = [r for r in _read_jsonl(AUDIT_PATH) if (_parse_at(r.get("at")) or since) >= since]
    corr = sorted((n for n in sig["notes"] if n.get("kind") == "correction"), key=lambda n: str(n.get("occurred_at") or n.get("at") or ""))
    seen, recur = set(), 0
    for n in corr:
        rules = set(n.get("rules") or [])
        if rules & seen:
            recur += 1
        seen |= rules
    proposals = sum(1 for r in rows if r.get("action") == "propose")
    applied = sum(1 for r in rows if r.get("action") == "accept")
    rejects = sum(1 for r in rows if r.get("action") == "reject")
    undos = sum(1 for r in rows if r.get("action") == "undo" and r.get("ok") is not False)
    post = len(sig.get("post_edits") or [])
    rate = lambda num, den: round(num / den, 2) if den >= 5 else None  # noqa: E731
    return {
        "window_days": days,
        "recurrence": {"label": "同类纠正复发率", "value": rate(recur, len(corr)), "recurrent": recur, "corrections": len(corr),
                       "better": "lower"},
        "interventions_per_10": {"label": "每 10 次沉淀的人工介入", "value": (round(10 * (rejects + undos + post) / proposals, 1) if proposals >= 5 else None),
                                 "interventions": rejects + undos + post, "proposals": proposals, "better": "lower"},
        "first_pass": {"label": "首次免返工率", "value": rate(max(applied - undos - post, 0), applied), "applied": applied,
                       "reworked": undos + post, "better": "higher"},
    }


def _pending_items(cfg: dict) -> list[dict]:
    """inbox 里要人决定的提案（不跑自动生效，只读；延后中的不算）。钩子与 review_pending 共用。"""
    state, today = _review_state(), _ep_time.today().isoformat()
    items = []
    for it in _inbox_items(cfg):
        st = state.get(it["path"]) or {}
        if st.get("deferred_until") and str(st["deferred_until"]) >= today:
            continue
        kind = "config" if (it.get("frontmatter") or {}).get("kind") == "config" else ("held" if st.get("held") else "blocked")
        items.append({"name": it["name"], "title": it["title"], "host": it["host"], "kind": kind, "age_days": it["age_days"]})
    return items


def propose(title: str, body: str, host: str = "console", target_kb_id: str | None = None, sources: list[str] | None = None,
            check_id: str | None = None, ops: list[dict] | None = None, explain: str | None = None,
            config_changes: list[dict] | None = None, supersedes: str | None = None, doc_type: str | None = None,
            source_check: dict | None = None) -> dict:
    body, source_check = _kb_intake.split_check(body or "", source_check)
    refused, tell = _intake_gate(title, body, host, target_kb_id, sources, check_id, ops, config_changes, source_check)
    if refused:
        return refused
    res = _propose(title, body, host=host, target_kb_id=target_kb_id, sources=sources, check_id=check_id, ops=ops,
                   explain=explain, config_changes=config_changes, supersedes=supersedes, doc_type=doc_type)
    # 规则放在动作发生的地方才会被执行（2026-12-14 回放：写在说明书里的规则 6 次都没被打开）。
    # 这两句原本只在说明书 g-09 / g-28 / g-29 里，现在随提案结果一起返回。只提醒、不拦截（r-15：新护栏先只告警）。
    if res.get("ok") and tell:
        res["tell_user"] = tell
        res["tell_user_note"] = "这些是原文里的期限或邀请，交差时单独列给用户，不要埋在正文里。"
    if res.get("ok") and host not in ("console", "test", "auto"):
        g = guide_ref()
        if g and not _guide_read_recently(host, check_id):
            res["reminder"] = (f"这次提案前没有读《{g['title']}》（{_guide_read_hint(g)}）。本条已按原样处理；"
                               "下一次提案前先读，尤其是“值不值得沉淀”的判断和“融合还是新建”。")
            audit("write", "propose_without_guide", host=host, path=res.get("path"), check_id=check_id or None)
        res["self_check"] = "交差前自检：这次判断时，说明书有没有没覆盖、说得模糊或与实际冲突的地方？有就用 kb_note 记一条（kind=gap 或 conflict，rules 填条目编号），不要只写在回复里。用户改了你的整理稿，就用 kb_ledger 的 add_example 存一对好坏样例。"
    return res


def _intake_gate(title, body, host, target_kb_id, sources, check_id, ops, config_changes, source_check) -> tuple[dict | None, list[str]]:
    """写入前的检查。返回（拒绝结果或 None，要转告用户的期限与邀请）。还没有说明书的库不检查。"""
    cfg = load_config()
    if (host in _kb_intake.EXEMPT_HOSTS or config_changes is not None or not (body or "").strip()
            or not (cfg.get("write") or {}).get("intake_gate", True)):
        return None, []
    g = guide_ref(cfg)
    if not g:
        return None, []
    missing = []
    if not _guide_read_recently(host, check_id):
        missing.append(f"没有读《{g['title']}》：先 {_guide_read_hint(g)}")
    material = None
    if not ops:  # 按条修订规则另有证据闸门，只要求先读说明书
        old = ""
        rel = _target_rel(_primary(cfg), target_kb_id) if target_kb_id else None
        if rel and (Path(_primary(cfg)["path"]).expanduser() / rel).is_file():
            old = parse_frontmatter((Path(_primary(cfg)["path"]).expanduser() / rel).read_text(encoding="utf-8", errors="ignore"))[1]
        big = not old or _kb_intake.changed_ratio(old, body) >= _kb_intake.BIG_CHANGE
        if big or _kb_intake.RECEIPT_RE.search(old):
            missing += _kb_intake.receipt_problems(body)
        if big or source_check is not None:
            material = _kb_intake.load_material(source_check, sources)
            missing += _kb_intake.check_problems(body, source_check, material)
    if missing:
        audit("write", "propose_intake_refused", host=host, title=(title or "")[:120], missing=missing[:12], check_id=check_id or None)
        return {"ok": False, "error": "intake_incomplete", "applied": False, "missing": missing, "how_to": _kb_intake.HOW_TO}, []
    return None, _kb_intake.tell_user(source_check, material)


DOC_TYPES = ("concept", "method", "domain", "rule", "source")
PROMOTE_WINDOW_DAYS = 90
PROMOTE_MIN_READS = 2
GUIDE_FRESH_S = 6 * 3600


def roles(cfg: dict | None = None) -> dict:
    """按角色解析元认知文档（说明书、防退化通则、参考库的演进规范、证据文档），见 lib/kb_roles.py。"""
    return _kb_roles.resolve(cfg or load_config())


def meta_docs(cfg: dict | None = None) -> list[dict]:
    return roles(cfg).get("meta_docs") or []


def evidence_docs(cfg: dict | None = None) -> list[dict]:
    return roles(cfg).get("evidence_docs") or []


def guide_ref(cfg: dict | None = None) -> dict | None:
    """说明书：{mount, kb_id, path, title}；解析不到返回 None（调用方据此不提“先读说明书”或说明缺什么）。"""
    return roles(cfg).get("guide")


def _guide_read_hint(g: dict) -> str:
    return f"kb_read kb_id={g['kb_id']}" if g.get("kb_id") else f"kb_read path={g['path']} mount={g['mount']}"


def _is_guide_read(r: dict, g: dict) -> bool:
    if g.get("kb_id") and r.get("kb_id") == g["kb_id"]:
        return True
    return bool(r.get("path") and r.get("path") == g.get("path") and (not r.get("mount") or r.get("mount") == g.get("mount")))


def _guide_read_recently(host: str, check_id: str | None) -> bool:
    """同一轮（check_id）读过说明书，或同一宿主 6 小时内读过，都算读过。"""
    g = guide_ref()
    if not g:
        return True  # 没有说明书时不提醒
    base = re.split(r"[-_]", str(host or ""))[0].lower()
    now = _dt.datetime.now().astimezone()
    for r in reversed(_read_jsonl(AUDIT_PATH, 600)):
        if r.get("action") != "kb_read" or not _is_guide_read(r, g):
            continue
        if check_id and r.get("check_id") == check_id:
            return True
        t = _parse_at(r.get("at"))
        if t and (now - t).total_seconds() <= GUIDE_FRESH_S and str(r.get("host") or "").lower().startswith(base):
            return True
    return False


def _flywheel_gate(cfg: dict, root: Path, old_body: str, new_body: str) -> dict | None:
    """J4：规则修订合入前的机械检查。开关 flywheel.gate_enabled 默认关：关着时照跑、只把结果挂在 evidence 里，不拦；
    检查器自身出错一律放行（返回 None），不能因为检查代码的问题拦住提案。"""
    try:
        try:
            from . import flywheel_gate as fg
        except ImportError:
            import flywheel_gate as fg  # type: ignore
        known_rules = set(_meta_doc_rules(cfg))
        known_kb = {r[0] for r in _db().execute("SELECT kb_id FROM docs WHERE kb_id IS NOT NULL")}
        known_notes = {n.get("id") for n in _read_jsonl(root / NOTES_LOG, 50000) if n.get("id")}
        return fg.mechanical_check(old_body, new_body, cfg, known_rules=known_rules, known_kb=known_kb, known_notes=known_notes)
    except Exception as error:
        audit("write", "mechanical_check_error", error=str(error)[:200])
        return None


def _gov():
    """治理层（lib/kb_governance.py）：懒加载，加载失败时知识平面照常工作。"""
    try:
        from . import kb_governance as g
    except ImportError:
        try:
            import kb_governance as g  # type: ignore
        except ImportError:
            return None
    return g


@_exclusive
def _propose(title: str, body: str, host: str = "console", target_kb_id: str | None = None, sources: list[str] | None = None,
             check_id: str | None = None, ops: list[dict] | None = None, explain: str | None = None,
             config_changes: list[dict] | None = None, supersedes: str | None = None, doc_type: str | None = None) -> dict:
    cfg = load_config()
    routing = cfg.get("routing") or {}
    if host not in (routing.get("allowed_hosts") or []):
        raise ValueError(f"host_not_allowed:{host}")
    m = _primary(cfg)
    root = Path(m["path"]).expanduser()
    w = cfg.get("write") or {}
    title = (title or "").strip()
    if not title or not (body or "").strip():
        raise ValueError("title_and_body_required")
    for pat in (cfg.get("privacy") or {}).get("secret_patterns") or []:
        if re.search(pat, body) or re.search(pat, title):
            raise ValueError("secret_detected_refused")
    doc_type = str(doc_type or "").strip()
    if doc_type and doc_type not in DOC_TYPES:
        raise ValueError(f"doc_type:{'/'.join(DOC_TYPES)}")
    if doc_type and (target_kb_id or config_changes is not None):
        raise ValueError("doc_type_is_for_new_docs:融合修订沿用目标文档的类型，配置类提案没有类型")
    patch_notes = None
    evidence = None
    base_body = None
    explain = (explain or "").strip()
    if config_changes is not None:
        if target_kb_id or ops:
            raise ValueError("config_proposal_is_standalone:配置类提案不能同时带 target_kb_id 或 ops")
        _config_plan(config_changes, host)  # 先推演一遍，非法直接拒
    if target_kb_id:
        _rel0 = _target_rel(m, target_kb_id)
        if not _rel0:
            raise ValueError(f"merge_target_not_found:{target_kb_id}（写 kb_id；没有 kb_id 的文件写成 path:相对路径）")
        target_body = parse_frontmatter((root / _rel0).read_text(encoding="utf-8", errors="ignore"))[1] if (root / _rel0).exists() else ""
        if rule_ids(target_body):
            if not ops:
                raise ValueError("patch_only_doc:目标文档已改为按条修订，请用 ops 提交 ADD/NARROW/MERGE/DEPRECATE（每批最多 3 条），"
                                 "body 写修订理由与依据信号，不要整篇重写")
            rationale = body.strip()
            evidence = _evidence_gate(cfg, root, ops, sources, host)
            live_before = len(_entry_blocks(target_body.splitlines()))
            base_body = target_body
            body, patch_notes = apply_rule_patch(target_body, ops, core_locked=_human_gate(cfg))
            live_after = len(_entry_blocks(body.splitlines()))
            budget = int(w.get("rule_budget") or 0)
            if budget and live_after > budget and live_after > live_before and host != "console":
                raise ValueError(f"rule_budget_exceeded:这份文档现行 {live_before} 条，上限 {budget} 条。新增一条必须在同一批里合并（MERGE）或停用（DEPRECATE）一条："
                                 "先看规则台账里长期没有信号、已被工具层替代或回放不再复现的条目。")
            evidence["live_rules"] = {"before": live_before, "after": live_after, "budget": budget or None}
            gate = _flywheel_gate(cfg, root, target_body, body)
            if gate:
                evidence["mechanical_check"] = {"ok": gate["ok"], "enforced": gate["enforced"], "failures": gate["failures"]}
                if gate["blocked"]:
                    audit("write", "mechanical_check_refused", host=host, target=target_kb_id, failures=gate["failures"])
                    raise ValueError("mechanical_check_failed:机械检查未通过，修订不合入：" + "；".join(gate["failures"]))
            _explain_rationale = rationale
            sources = list(sources or []) + [f"patch: {'; '.join(patch_notes)}", f"rationale: {rationale[:300]}"]
    elif ops:
        raise ValueError("patch_needs_target_kb_id")
    target_rel = None
    if target_kb_id:
        target_rel = _target_rel(m, target_kb_id)
    needs_explain = config_changes is not None or (target_rel and _control_plane(root, target_rel))
    if needs_explain and len(explain) < EXPLAIN_MIN_CHARS:
        raise ValueError(f"explain_required:配置类和控制面提案必须附采纳前讲解（explain，≥{EXPLAIN_MIN_CHARS} 字）：按《高吸收讲解协议》"
                         "写清这是什么、为什么改、采纳前后同一场景会有什么不同、比喻及其失效点、风险与怎么撤销")
    gov_route = None
    gov = _gov()
    if gov and config_changes is None and not ops:
        _self = sys.modules[__name__]
        g = gov.gcfg(_self, cfg)
        _fire("kb_dedupe" if g["dedupe_enabled"] else "")
        _fire("kb_route" if g["route_enabled"] else "")
        if g["dedupe_enabled"]:  # I1：能从现有文件直接查到的纯重复，自动驳回并写明重复于哪篇
            verdict = gov.dedupe_check(_self, title, body, target_kb_id, cfg)
            if verdict and verdict.get("empty_revision") and sources:
                had = parse_frontmatter((root / _rel0).read_text(encoding="utf-8", errors="ignore"))[0].get("sources") or []
                if set(map(str, sources)) - set(map(str, had if isinstance(had, list) else [had])):
                    verdict = None  # 正文没变、只补了新出处：这也是修订
            if verdict:
                gov.log_auto_reject(_self, host, title, verdict)
                return {"ok": False, "error": "duplicate_proposal", "auto_rejected": True, **verdict}
        if g["route_enabled"]:  # I2：取代 / 并列 / 融合 / 新建
            gov_route = gov.route_proposal(_self, title, body, target_kb_id, supersedes, cfg)
        elif supersedes:
            raise ValueError("supersedes_disabled:取代路由未开启（governance.route_enabled）")
    prefix = (w.get("prefixes") or {}).get(host, f"{host}-")
    slug = re.sub(r"[\\/:*?\"<>|\s]+", "-", title)[:60].strip("-")
    name = f"{prefix}{_ep_time.today().strftime('%Y%m%d')}-{slug}.md"
    inbox = root / w.get("inbox_dir", "inbox/")
    inbox.mkdir(parents=True, exist_ok=True)
    dest = inbox / name
    n = 2
    while dest.exists():
        dest = inbox / name.replace(".md", f"-{n}.md"); n += 1
    similar = _similar(f"{title}\n{body}", root / w.get("rejected_dir", "inbox/rejected/"))
    fm_lines = ["---", f"id: kb-inbox-{hashlib.sha1((title + _now()).encode()).hexdigest()[:8]}", f"type: {doc_type or 'concept'}", "status: draft", "sources:"]
    fm_lines += [f"  - {s}" for s in (sources or [f"proposed-by:{host}"])]
    if target_kb_id:
        fm_lines.append(f"target: {target_kb_id}")
    if gov_route and gov_route["decision"] == "supersede":
        fm_lines.append(f"supersedes: {gov_route['supersedes']}")
    if gov_route and gov_route["decision"] == "parallel" and gov_route["related"]:
        fm_lines.append("related:")
        fm_lines += [f"  - {r}" for r in gov_route["related"]]
    if config_changes is not None:
        fm_lines.append("kind: config")
    fm_lines.append("---")
    # 融合修订：body 就是目标文档修订后的完整正文，不再额外加标题
    if config_changes is not None:
        content = (f"# {title}\n\n## 说明\n\n{body.strip()}\n\n## 变更内容（系统读取，勿手改）\n\n```json\n"
                   + json.dumps({"changes": config_changes}, ensure_ascii=False, indent=2) + "\n```")
    else:
        content = body.strip() if target_kb_id else f"# {title}\n\n{body.strip()}"
    rel = str(dest.relative_to(root))
    to_commit = [rel]
    if explain or config_changes is not None or ops:
        note_rel = _note_rel(dest.name)
        patch = {"ops": ops, "base_sha256": _text_sha(base_body), "result_sha256": _text_sha(content)} if base_body is not None else {}
        _write_text(root / note_rel, json.dumps({"title": title, "host": host, "created": _now(), "explain": explain or None,
                                                 "rationale": locals().get("_explain_rationale") or (body.strip()[:2000] if config_changes is not None else None),
                                                 "check_id": check_id or None, **patch}, ensure_ascii=False, indent=2))
        to_commit.append(note_rel)
    _write_text(dest, "\n".join(fm_lines) + f"\n\n{content}\n")  # 讲解先落盘：提案一出现在 inbox 就可能被采纳
    commit = None
    if w.get("auto_commit", True):
        ok, commit, log = _commit(root, to_commit, f"kb(propose): {host} {title[:60]}")
        if not ok:
            dest.unlink(missing_ok=True)
            for x in to_commit[1:]:
                (root / x).unlink(missing_ok=True)
            audit("write", "propose_refused", host=host, title=title, log=log[-1500:])
            return {"ok": False, "error": "pre_commit_refused", "log": log[-3000:]}
    audit("write", "propose", host=host, path=rel, title=title, commit=commit, similar_rejected=similar,
          check_id=check_id or None, target_kb_id=target_kb_id or None,
          evidence={k: evidence.get(k) for k in ("basis", "units", "days", "hosts", "score")} if evidence else None)
    extra = {"evidence": evidence} if evidence else {}
    if gov_route:
        extra["route"] = {k: gov_route.get(k) for k in ("decision", "similar", "advice") if gov_route.get(k)}
        extra["route"]["ledger_id"] = gov.ledger_pending(sys.modules[__name__], rel, gov_route, title, host)
    if config_changes is not None and _human_gate(cfg):
        return {"ok": True, "path": rel, "commit": commit, "applied": False, "kind": "config",
                "note": "配置类提案不会自动生效：已放进控制台「知识库 → 审核与撤销」，用户展开看讲解与影响后点“采纳”；24 小时内可撤销。"}
    if w.get("auto_accept", True):
        auto = inbox_autoapply(host=host)
        mine = next((x for x in auto["applied"] if x["path"] == rel), None)
        why = next((x["reason"] for x in auto["blocked"] if x["path"] == rel), None)
        return {**extra, "ok": True, "path": rel, "commit": commit, "similar_rejected": similar,
                "applied": bool(mine), "target": (mine or {}).get("target"), "mode": (mine or {}).get("mode"),
                "apply_commit": (mine or {}).get("commit"), "blocked_reason": why,
                "note": "已自动生效，可在控制台「知识库 → 审核与撤销」24 小时内撤销。" if mine else f"被安全检查拦下，留在 inbox：{why}"}
    return {**extra, "ok": True, "path": rel, "commit": commit, "similar_rejected": similar,
            "note": "提案已写入 inbox，等待人工审核；与已拒提案相似时请在正文说明差异。" if similar else "提案已写入 inbox，等待人工审核。"}


# --------------------------------------------------------------------------- logs / config

def logs(kind: str | None = None, host: str | None = None, q: str | None = None, limit: int = 200, offset: int = 0) -> dict:
    rows = list(reversed(_read_jsonl(AUDIT_PATH, 50000)))
    if kind:
        rows = [r for r in rows if r.get("kind") == kind]
    if host:
        rows = [r for r in rows if r.get("host") == host]
    if q:
        rows = [r for r in rows if q in json.dumps(r, ensure_ascii=False)]
    kinds: dict[str, int] = {}
    for r in rows:
        kinds[r.get("kind", "?")] = kinds.get(r.get("kind", "?"), 0) + 1
    return {"total": len(rows), "kinds": kinds, "items": rows[offset:offset + limit]}


def config_get() -> dict:
    cfg = load_config()
    return {"config": cfg, "defaults": DEFAULT_CONFIG, "path": str(CONFIG_PATH)}


def _validate(cfg: dict) -> list[str]:
    errors = []
    ids = set()
    prim = 0
    for m in cfg.get("mounts") or []:
        if not m.get("id") or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{1,40}", str(m["id"])):
            errors.append(f"挂载点 ID 非法：{m.get('id')}（小写字母/数字/-/_）")
        if m.get("id") in ids:
            errors.append(f"挂载点 ID 重复：{m['id']}")
        ids.add(m.get("id"))
        if not str(m.get("path") or "").strip():
            errors.append(f"挂载点 {m.get('id')} 缺少路径")
        if m.get("role") not in ("primary", "reference"):
            errors.append(f"挂载点 {m.get('id')} 角色只能是 primary / reference")
        prim += 1 if m.get("role") == "primary" else 0
    if prim > 1:
        errors.append("只能有一个主库（primary）")
    r = cfg.get("retrieval") or {}
    if not (1 <= int(r.get("top_k") or 0) <= 50):
        errors.append("top_k 需在 1–50")
    if not (200 <= int(r.get("token_budget") or 0) <= 32000):
        errors.append("token_budget 需在 200–32000")
    if (cfg.get("write") or {}).get("inbox_dir", "inbox/").startswith("raw"):
        errors.append("inbox 不能位于只读目录")
    seen_intents = set()
    for it in cfg.get("intents") or []:
        iid = str((it or {}).get("id") or "")
        if not re.fullmatch(r"[a-z][a-z0-9_-]{1,30}", iid):
            errors.append(f"请求类型 ID 非法：{iid}")
        if iid in seen_intents:
            errors.append(f"请求类型 ID 重复：{iid}")
        seen_intents.add(iid)
        if not [x for x in (it.get("patterns") or []) if str(x).strip()]:
            errors.append(f"请求类型 {iid} 没有触发词")
        for r in it.get("read") or []:
            if not (isinstance(r, dict) and r.get("mount") and r.get("path")):
                errors.append(f"请求类型 {iid} 的 read 需写成 {{mount, path}}")
    for pat in (cfg.get("privacy") or {}).get("secret_patterns") or []:
        try:
            re.compile(pat)
        except re.error:
            errors.append(f"密钥规则不是合法正则：{pat}")
    return errors


@_exclusive
def config_set(patch: dict, host: str = "console") -> dict:
    try:
        before = load_config(for_update=True)
    except _state_json.StateUnreadable as error:
        return {"ok": False, "errors": [str(error)]}
    after = _deep_merge(before, patch or {})
    if isinstance((patch or {}).get("mounts"), list):
        after["mounts"] = patch["mounts"]
    errors = _validate(after)
    if errors:
        return {"ok": False, "errors": errors}
    _save_config(after)
    changed = sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))
    audit("config", "config_set", host=host, changed=changed,
          before={k: before.get(k) for k in changed}, after={k: after.get(k) for k in changed})
    return {"ok": True, "changed": changed, "config": after}


@_exclusive
def config_reset(host: str = "console") -> dict:
    before = load_config()
    _save_config(json.loads(json.dumps(DEFAULT_CONFIG)))
    audit("config", "config_reset", host=host, before=before)
    return {"ok": True}


def logs_clear(host: str = "console") -> dict:
    if AUDIT_PATH.exists():
        backup = AUDIT_PATH.with_name(f"audit-{_dt.datetime.now().strftime('%Y%m%d-%H%M%S')}.jsonl.bak")
        shutil.copy2(AUDIT_PATH, backup)
        AUDIT_PATH.write_text("", encoding="utf-8")
        audit("config", "logs_clear", host=host, backup=str(backup))
        return {"ok": True, "backup": str(backup)}
    return {"ok": True, "backup": None}


def _enabled_mounts(cfg: dict) -> list[dict]:
    return [m for m in cfg.get("mounts") or [] if m.get("enabled", True)]


def onboarding() -> dict:
    """没有任何库时给人和 AI 的起步指引（控制台空状态与 kb_status 共用）。"""
    return {
        "what": ("知识库是挂在 EP 上的、你自己的 Markdown 文件夹（Git 版本化）：放方法论、领域长文和规则。"
                 "AI 干活前用 kb_search / kb_read 查它；你要求沉淀时，AI 用 kb_propose 写进来，自动生效、可撤销。它和 EP 的记忆是分开的。"),
        "steps": [
            "选一个空目录作为你的主库（例如 ~/Documents/my-kb）。",
            "运行初始化命令：生成目录骨架、起步版《沉淀与提炼说明书》和《防退化通则》、git init，并把它登记为主库、建好索引。",
            "在任意 AI 对话里正常工作；想把某段经验存下来时说“把这个沉淀进知识库”。",
        ],
        "init_command": "ep kb-init <目录>",
        "init_command_alt": "python3 host-adapter/ep-cli.py kb-init <目录> [--lang en]",
        "after": [
            "钩子会在相关对话里提醒 AI“库里有相关文档”，由它决定查不查。",
            "AI 的沉淀提案过密钥检测与体检后自动生效，24 小时内可在控制台撤销；不需要你审核。",
            "用户纠正、说明书没覆盖、与实际冲突会被记成摩擦信号；攒够后系统自动复盘、按条修订说明书与通则，另一家模型互审，过闸门直接生效，你只保留撤销。",
            "回归题（检索质量）在每次修订后自动重跑，命中率下降的修订会被撤回。",
        ],
    }


def status(host: str = "console") -> dict:
    cfg = load_config()
    idx = index_status()
    empty = not _enabled_mounts(cfg)
    inbox = _inbox_items(cfg) if not empty else []
    rl = roles(cfg)
    g = rl.get("guide")
    prim_name = (rl.get("primary") or {}).get("name") or "主库"
    if empty:
        usage_text = "还没有挂载任何知识库：kb_search / kb_read 不会有结果。让用户运行 `ep kb-init <目录>` 生成起步主库（见 onboarding），之后再查与写。"
    else:
        usage_text = (f"查：kb_search / kb_read 覆盖全部挂载库。写：按命中库的归属走——主库（{prim_name}）用 kb_propose，自动生效、可撤销；"
                      "有自己流程的库（见 ownership）按它的规矩与配套 skill 写回原库。"
                      + (f"用户明确要求沉淀时先 kb_read 《{g['title']}》（{_guide_read_hint(g)}）。" if g else "主库里还没有说明书（见 roles.missing）。"))
    return {"schema": SCHEMA, "plane": PLANE, "enabled": cfg.get("enabled", True), "empty": empty,
            "onboarding": onboarding(),
            "mounts": [{k: v for k, v in mi.items() if k != "excluded_preview"} for mi in idx["mounts"]],
            "inbox_pending": len(inbox), "embedding_model": idx["embedding_model"],
            "usage": usage_text,
            "roles": rl,
            "ownership": [{"mount": m["id"], "name": m["name"], "role": m.get("role"), "path": m["path"],
                           "write_mode": m.get("write_mode") or "inbox_review", "skill": m.get("skill") or None,
                           "native_search": m.get("native_search") or None, "rules_docs": m.get("rules_docs") or [],
                           "write_note": m.get("write_note") or ""} for m in cfg["mounts"]],
            "guide": ({"kb_id": g.get("kb_id"), "path": g["path"], "mount": g["mount"], "title": g.get("title"),
                       "read_first_when": "用户明确要求把内容沉淀 / 提炼 / 整理进 EP 知识库时，动手前先读完"} if g else None),
            "governance": _governance_status(cfg)}


def _governance_status(cfg: dict) -> dict:
    """治理层开关与最近一次报告摘要（读缓存，不现算：现算要遍历全部文档）。完整报告：kb-governance.py report。"""
    gov = _gov()
    if not gov:
        return {"available": False}
    g = gov.gcfg(sys.modules[__name__], cfg)
    cache = KP_ROOT / "governance-report.json"
    last = None
    if cache.exists():
        try:
            last = json.loads(cache.read_text(encoding="utf-8"))
        except Exception as quiet_exc:
            _note_quiet("knowledge_plane._governance_status", quiet_exc, expected=(FileNotFoundError,))
            last = None
    return {"available": True, "switches": {k: g[k] for k in ("route_enabled", "dedupe_enabled", "signals_enabled", "reports_enabled",
                                                              "cadence_enabled", "contradiction_enabled")},
            "last_report": last}


def qmd_compare(query: str, limit: int = 8) -> dict:
    """Run the optional qmd CLI backend side by side (comparison only, never the default)."""
    exe = shutil.which("qmd") or str(HOME / ".npm-global/bin/qmd")
    env = {**os.environ, "PATH": f"/opt/homebrew/opt/node@24/bin:{HOME}/.npm-global/bin:" + os.environ.get("PATH", "")}
    started = time.time()
    try:
        res = subprocess.run([exe, "search", query, "-n", str(int(limit)), "--format", "json"], capture_output=True,
                             text=True, timeout=60, env=env)
        rows = json.loads(res.stdout or "[]")
    except Exception as error:
        return {"status": f"unavailable:{type(error).__name__}", "items": []}
    items = [{"path": str(r.get("file", "")).replace("qmd://", ""), "title": r.get("title"), "score": r.get("score"),
              "snippet": str(r.get("snippet", ""))[:400]} for r in rows]
    return {"status": "ok", "backend": "qmd(BM25, 空格分词)", "items": items, "latency_ms": int((time.time() - started) * 1000)}


def reveal(path: str, mount_id: str | None = None) -> dict:
    cfg = load_config()
    m = _mount(cfg, mount_id)
    target = _inside(Path(m["path"]).expanduser(), path)
    subprocess.run(["open", "-R", str(target)], timeout=10)
    return {"ok": True}


def schedule_apply(hour: int, minute: int, host: str = "console") -> dict:
    cfg = load_config()
    label = (cfg.get("schedule") or {}).get("launchd_label") or ""
    plist = HOME / f"Library/LaunchAgents/{label}.plist"
    if not plist.exists():
        raise ValueError(f"launchd_plist_missing:{plist}")
    hour, minute = int(hour), int(minute)
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError("invalid_time")
    for key, value in (("Hour", hour), ("Minute", minute)):
        subprocess.run(["/usr/libexec/PlistBuddy", "-c", f"Set :StartCalendarInterval:{key} {value}", str(plist)], check=True, timeout=10)
    uid = os.getuid()
    subprocess.run(["launchctl", "bootout", f"gui/{uid}/{label}"], capture_output=True, timeout=20)
    res = subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(plist)], capture_output=True, text=True, timeout=20)
    config_set({"schedule": {"index_refresh": f"{hour:02d}:{minute:02d}"}}, host=host)
    audit("config", "schedule_apply", host=host, label=label, at=f"{hour:02d}:{minute:02d}", ok=res.returncode == 0)
    return {"ok": res.returncode == 0, "log": res.stderr[-500:]}


def vectors_reset(mount_id: str | None = None, host: str = "console") -> dict:
    conn = _db()
    if mount_id:
        conn.execute("UPDATE chunks SET vec=NULL WHERE doc_id IN (SELECT id FROM docs WHERE mount=?)", (mount_id,))
    else:
        conn.execute("UPDATE chunks SET vec=NULL")
    conn.commit()
    audit("ops", "vectors_reset", host=host, mount=mount_id or "all")
    return index_build(mount_id, vectors=True)


# --------------------------------------------------------------------------- usage (热门文档) and per-prompt activity

USAGE_WEIGHTS = {"hit": 1.0, "top1": 1.0, "read": 3.0}
USAGE_DEFAULT_EXCLUDE_HOSTS = ["console", "test"]


def _doc_ranks(items: list[dict]) -> list[dict]:
    """Distinct documents of one search in rank order (several chunks of one doc count once)."""
    out, seen = [], set()
    for it in items:
        key = f'{it["mount"]}:{it["path"]}'
        if key in seen:
            continue
        seen.add(key)
        out.append({"doc": key, "rank": len(out) + 1})
    return out


def _parse_at(value: Any) -> "_dt.datetime | None":
    import datetime as _dt
    try:
        d = _dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (ValueError, OverflowError):
        return None
    return d if d.tzinfo else d.astimezone()


def _row_docs(row: dict, conn, mount_ids: set, default_mount: str) -> list[dict]:
    """Normalise old and new search rows to [{doc, rank}] with mount-qualified keys."""
    if row.get("hits"):
        return row["hits"]
    out, seen = [], set()
    for raw in row.get("top") or []:
        head, _, tail = str(raw).partition(":")
        if not (tail and head in mount_ids):
            hit = conn.execute("SELECT mount FROM docs WHERE rel=? LIMIT 1", (raw,)).fetchone()
            head, tail = (hit[0] if hit else default_mount), raw
        key = f"{head}:{tail}"
        if key not in seen:
            seen.add(key)
            out.append({"doc": key, "rank": len(out) + 1})
    return out


def usage(days: int | None = 30, mount_id: str | None = None, exclude_hosts: list[str] | None = None,
          limit: int = 100, weeks: int = 8) -> dict:
    """热门文档: how much each document is actually used by agents, with the weighting spelled out."""
    import datetime as _dt
    cfg = load_config()
    conn = _db()
    mount_ids = {m["id"] for m in cfg["mounts"]}
    default_mount = _primary(cfg)["id"]
    exclude = set(USAGE_DEFAULT_EXCLUDE_HOSTS if exclude_hosts is None else exclude_hosts)
    now = _dt.datetime.now().astimezone()
    since = now - _dt.timedelta(days=int(days)) if days else None
    week_starts = [(now - _dt.timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
                   - _dt.timedelta(weeks=i) for i in range(weeks - 1, -1, -1)]
    docs: dict[str, dict] = {}
    searches = reads = 0
    hosts_seen: dict[str, int] = {}

    def entry(key: str) -> dict:
        if key not in docs:
            docs[key] = {"key": key, "hits": 0, "top1": 0, "rank_sum": 0, "reads": 0, "hosts": {}, "queries": {},
                         "first_at": None, "last_at": None, "weekly": [0] * weeks}
        return docs[key]

    def touch(e: dict, at, host: str, weight: float) -> None:
        e["hosts"][host] = e["hosts"].get(host, 0) + 1
        iso = at.isoformat() if at else None
        if iso and (not e["last_at"] or iso > e["last_at"]):
            e["last_at"] = iso
        if iso and (not e["first_at"] or iso < e["first_at"]):
            e["first_at"] = iso
        if at:
            for i in range(weeks - 1, -1, -1):
                if at >= week_starts[i]:
                    e["weekly"][i] += weight
                    break

    for r in _read_jsonl(AUDIT_PATH):
        kind = r.get("kind")
        if kind not in ("search", "read"):
            continue
        host = str(r.get("host") or "unknown")
        if host in exclude:
            continue
        at = _parse_at(r.get("at"))
        if since and (not at or at < since):
            continue
        hosts_seen[host] = hosts_seen.get(host, 0) + 1
        if kind == "search":
            searches += 1
            for h in _row_docs(r, conn, mount_ids, default_mount):
                if mount_id and not h["doc"].startswith(mount_id + ":"):
                    continue
                e = entry(h["doc"])
                e["hits"] += 1
                e["rank_sum"] += int(h.get("rank") or 1)
                if int(h.get("rank") or 1) == 1:
                    e["top1"] += 1
                if r.get("query"):
                    e["queries"][r["query"]] = e["queries"].get(r["query"], 0) + 1
                touch(e, at, host, USAGE_WEIGHTS["hit"] + (USAGE_WEIGHTS["top1"] if int(h.get("rank") or 1) == 1 else 0))
        elif r.get("path"):
            m = r.get("mount") or default_mount
            if mount_id and m != mount_id:
                continue
            reads += 1
            e = entry(f"{m}:{r['path']}")
            e["reads"] += 1
            touch(e, at, host, USAGE_WEIGHTS["read"])

    meta = {}
    for mount, rel, title, dtype, status, kb_id in conn.execute("SELECT mount, rel, title, type, status, kb_id FROM docs"):
        meta[f"{mount}:{rel}"] = {"title": title, "type": dtype, "status": status, "kb_id": kb_id}
    rows = []
    for key, e in docs.items():
        score = e["hits"] * USAGE_WEIGHTS["hit"] + e["top1"] * USAGE_WEIGHTS["top1"] + e["reads"] * USAGE_WEIGHTS["read"]
        mount, _, rel = key.partition(":")
        info = meta.get(key) or {}
        rows.append({
            "mount": mount, "path": rel, "title": info.get("title") or rel, "type": info.get("type"),
            "status": info.get("status"), "kb_id": info.get("kb_id"), "indexed": key in meta,
            "score": round(score, 1),
            "parts": {"hit": e["hits"] * USAGE_WEIGHTS["hit"], "top1": e["top1"] * USAGE_WEIGHTS["top1"],
                      "read": e["reads"] * USAGE_WEIGHTS["read"]},
            "hits": e["hits"], "top1": e["top1"], "reads": e["reads"],
            "avg_rank": round(e["rank_sum"] / e["hits"], 2) if e["hits"] else None,
            "read_rate": round(e["reads"] / e["hits"], 2) if e["hits"] else None,
            "hosts": e["hosts"], "distinct_queries": len(e["queries"]),
            "top_queries": [{"query": q, "count": n} for q, n in sorted(e["queries"].items(), key=lambda x: -x[1])[:8]],
            "first_at": e["first_at"], "last_at": e["last_at"], "weekly": e["weekly"],
        })
    rows.sort(key=lambda x: (-x["score"], -(x["reads"]), x["path"]))
    for i, row in enumerate(rows):
        row["rank"] = i + 1
    used = {f'{x["mount"]}:{x["path"]}' for x in rows}
    cold_by_mount: dict[str, list] = {}
    indexed_by_mount: dict[str, int] = {}
    for key, info in meta.items():
        mount, _, rel = key.partition(":")
        if mount_id and mount != mount_id:
            continue
        indexed_by_mount[mount] = indexed_by_mount.get(mount, 0) + 1
        if key not in used:
            cold_by_mount.setdefault(mount, []).append({"path": rel, "title": info.get("title") or rel,
                                                         "type": info.get("type"), "status": info.get("status")})
    by_mount = []
    for m in cfg["mounts"]:
        if mount_id and m["id"] != mount_id:
            continue
        mine = [x for x in rows if x["mount"] == m["id"]]
        by_mount.append({"id": m["id"], "name": m["name"], "indexed": indexed_by_mount.get(m["id"], 0),
                         "used": len(mine), "score": round(sum(x["score"] for x in mine), 1),
                         "cold": len(cold_by_mount.get(m["id"], []))})
    return {
        "plane": PLANE, "window_days": days, "since": since.isoformat() if since else None,
        "weights": USAGE_WEIGHTS,
        "formula": f'热度 = 检索命中 ×{USAGE_WEIGHTS["hit"]:g} + 排第一 +{USAGE_WEIGHTS["top1"]:g} + 被读取全文 ×{USAGE_WEIGHTS["read"]:g}'
                   '（同一次检索里同一文档的多个片段只算一次）',
        "excluded_hosts": sorted(exclude), "hosts": hosts_seen,
        "totals": {"searches": searches, "reads": reads, "used_docs": len(rows),
                   "indexed_docs": sum(indexed_by_mount.values()),
                   "coverage": round(len(rows) / sum(indexed_by_mount.values()), 3) if indexed_by_mount else None},
        "week_starts": [w.date().isoformat() for w in week_starts],
        "by_mount": by_mount,
        "items": rows[:limit], "total_items": len(rows),
        "cold": {k: sorted(v, key=lambda x: x["path"])[:200] for k, v in cold_by_mount.items()},
        "boundary": "只统计知识平面审计日志里的 kb_search / kb_read；默认排除网页调试（console）与测试调用。",
    }


def prompt_activity(check_id: str | None = None, at: str | None = None, minutes: int = 20, host: str | None = None,
                    until: str | None = None) -> dict:
    """Knowledge-plane calls belonging to one prompt (链路页): exact by check_id, else same time window (unattributed)."""
    import datetime as _dt
    cfg = load_config()
    conn = _db()
    mount_ids = {m["id"] for m in cfg["mounts"]}
    default_mount = _primary(cfg)["id"]
    start = _parse_at(at) if at else None
    end = (_parse_at(until) if until else None) or (start + _dt.timedelta(minutes=int(minutes)) if start else None)
    bound, window = [], []
    for r in _read_jsonl(AUDIT_PATH):
        if r.get("kind") not in ("search", "read", "write"):
            continue
        row = {k: r.get(k) for k in ("at", "kind", "action", "host", "query", "returned", "latency_ms", "tokens", "zero",
                                     "mount", "path", "kb_id", "section", "check_id")}
        row["docs"] = _row_docs(r, conn, mount_ids, default_mount)[:5] if r.get("kind") == "search" else []
        if check_id and r.get("check_id") == check_id:
            bound.append(row)
            continue
        if start and r.get("host") not in ("console", "test", "schedule"):
            t = _parse_at(r.get("at"))
            if t and start <= t <= end and not r.get("check_id"):
                window.append(row)
    idx = {x["id"]: x for x in index_status()["mounts"]}
    mounts = [{"id": m["id"], "name": m["name"], "path": m["path"], "role": m["role"], "enabled": m.get("enabled", True),
               "available": Path(m["path"]).expanduser().is_dir(), "docs": idx.get(m["id"], {}).get("docs", 0),
               "vectors": idx.get(m["id"], {}).get("vectors", 0), "chunks": idx.get(m["id"], {}).get("chunks", 0)}
              for m in cfg["mounts"]]
    return {"plane": PLANE, "check_id": check_id, "at": at, "until": end.isoformat() if end else None, "window_minutes": minutes,
            "bound": bound, "window": window[:20], "mounts": mounts,
            "tools": ["kb_search", "kb_read", "kb_propose", "kb_status"],
            "boundary": "bound = 同一 check_id 的调用（确定属于这条 Prompt）；window = 同一时间窗内未带 check_id 的调用，只能作为线索，不能证明属于本轮。"}


# --------------------------------------------------------------------------- hook probe (每轮 UserPromptSubmit)

CORRECTION_RE = re.compile(r"(不对|错了|又是|还是没|你没有?(用|读|查|按)|不应该|我不是这个意思|你忘了|怎么又|没用上|用.{0,6}了吗)")
REFLECT_RE = re.compile(r"(元认知|飞轮|复盘.{0,8}(知识库|沉淀|提炼|读取)|(优化|改进|迭代).{0,8}(沉淀|提炼|读取|检索).{0,4}(方法|方式|规则|说明))")
SEDIMENT_RE = re.compile(r"(沉淀|提炼|蒸馏|入库|归档进|(写|存|整理|加|放|记|并)(进|到|入).{0,8}(知识库|经验库|资料库|笔记库|wiki))")


CORRECTION_CANDIDATES_PATH = KP_ROOT / "correction-candidates.jsonl"
CORRECTION_MAX_CHARS = 1200
_NOT_USER_WORDS = re.compile(r"<(pasted_content|agent-message|system-reminder|task-notification)\b.*?(?:</\1>|\Z)", re.S)


def _correction_in(text: str) -> re.Match | None:
    """用户自己的话里像纠正的那一处。子智能体回报、长篇转贴里也常有“不对”“错了”，那不是用户在纠正（12 月 17 条候选里约一半是这种）。"""
    text = str(text or "")
    own = _NOT_USER_WORDS.sub(" ", text)
    if not own.strip():  # 整条都是粘贴框：用户常把口述稿贴进来，短的仍当作他说的话
        own = re.sub(r"</?pasted_content[^>]*>", " ", text) if text.lstrip().startswith("<pasted_content") else ""
    return CORRECTION_RE.search(own) if len(own.strip()) <= CORRECTION_MAX_CHARS else None

CORRECTION_KB_WINDOW_S = 1800


def _correction_key(text: Any) -> str:
    return re.sub(r"\s+", "", str(text or ""))


def _unique_corrections(rows: list[dict]) -> list[dict]:
    """按原话去重，保留最早一条，times 记重复次数。没存原话的无从比较，各算各的。"""
    out, seen = [], {}
    for r in rows:
        key = _correction_key(r.get("text"))
        if key and key in seen:
            seen[key]["times"] += 1
            continue
        row = {**r, "times": 1}
        out.append(row)
        if key:
            seen[key] = row
    return out


def _capture_correction_candidate(text: str, host: str, check_id: str | None, triggered: bool) -> None:
    """用户的话像是在纠正，而且最近 30 分钟这个宿主用过知识库（或本轮点名了库）：记一条候选。

    候选不是信号：不计分、不进规则台账，只在复盘时列出来请用户确认；确认后才用 kb_note 记成 correction。
    这样做是因为纠正句式的正则很宽（“不对”“错了”），直接当信号会把与知识库无关的纠正也算进来。
    """
    try:
        if not triggered:
            import datetime as _dt
            base = re.split(r"[-_]", str(host or ""))[0].lower()
            now = _dt.datetime.now().astimezone()
            recent = False
            for r in reversed(_read_jsonl(AUDIT_PATH, 300)):
                t = _parse_at(r.get("at"))
                if not t or (now - t).total_seconds() > CORRECTION_KB_WINDOW_S:
                    break
                if r.get("kind") in ("search", "read", "write") and str(r.get("host") or "").lower().startswith(base):
                    recent = True
                    break
            if not recent:
                return
        keep_text = (load_config().get("privacy") or {}).get("log_query_text", True)
        body = text.strip()[:240]
        if keep_text and any(_correction_key(c.get("text")) == _correction_key(body) for c in _read_jsonl(CORRECTION_CANDIDATES_PATH, 500)):
            return  # 同一句话因重发、续接多次经过钩子：只算一次
        _ensure_root()
        with CORRECTION_CANDIDATES_PATH.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": _now(), "host": host, "check_id": check_id or None,
                                 "text": text.strip()[:240] if keep_text else None,
                                 "match": _correction_in(text).group(0)}, ensure_ascii=False) + "\n")
    except Exception as quiet_exc:  # noqa: BLE001  钩子里任何异常都不能影响用户这一轮
        _note_quiet("knowledge_plane._capture_correction_candidate", quiet_exc)
        return


def _repair_requeries(searches: list[dict], rows: list[dict]) -> list[dict]:
    """换说法重查：同一宿主短时间内两次查询词重合过半、中间没有读任何文档。最可信的免费失败信号。"""
    out = []
    reads = [(r.get("host"), _parse_at(r.get("at"))) for r in rows if r.get("kind") == "read"]
    by_host: dict = {}
    for r in sorted(searches, key=lambda x: str(x.get("at") or "")):
        if r.get("query"):
            by_host.setdefault(r.get("host"), []).append(r)
    for host, seq in by_host.items():
        for a, b in zip(seq, seq[1:]):
            ta, tb = _parse_at(a.get("at")), _parse_at(b.get("at"))
            if not ta or not tb or a["query"] == b["query"] or (tb - ta).total_seconds() > REPAIR_WINDOW_S:
                continue
            sa, sb = set(terms(a["query"])), set(terms(b["query"]))
            if not sa or not sb or len(sa & sb) / len(sa | sb) < REPAIR_JACCARD:
                continue
            if any(h == host and t and ta <= t <= tb for h, t in reads):
                continue  # 先读了再追问属于正常探索
            out.append({"at": b.get("at"), "host": host, "first": a["query"], "then": b["query"], "first_top": (a.get("top") or [])[:3]})
    return out


def _names_of(mount: str, rels: list[str]) -> dict[str, str]:
    """这几篇的标题 + 别名。"""
    if not rels:
        return {}
    conn = _db()
    try:
        return {rel: f"{title} {aliases or ''}" for rel, title, aliases in conn.execute(
            f"SELECT rel, title, aliases FROM docs WHERE mount=? AND rel IN ({','.join('?' * len(rels))})", [mount, *rels])}
    finally:
        conn.close()


def _hit_terms(low: str, terms) -> list[str]:
    hits = []
    for t in terms or []:
        parts = [x.strip().lower() for x in str(t).split("+") if x.strip()]
        if parts and all(x in low for x in parts) and t not in hits:
            hits.append(t)
    return hits


def match_intents(prompt: str, cfg: dict | None = None) -> list[tuple[dict, list[str]]]:
    """确定性匹配请求类型：命中 patterns 且不命中 exclude。供钩子与回放测试共用。"""
    cfg = cfg or load_config()
    low = str(prompt or "").lower()
    out = []
    for it in cfg.get("intents") or []:
        if it.get("enabled", True) is False:
            continue
        hits = _hit_terms(low, it.get("patterns"))
        if hits and not _hit_terms(low, it.get("exclude")):
            out.append((it, hits))
    return out


def hook_probe(prompt: str, check_id: str | None = None, host: str = "hook", budget_ms: int = 400) -> dict:
    """钩子用的确定性预查：固定导航 + 领域触发词点名库 + 沉淀意图提示。不加载向量模型，通常 < 150 ms。"""
    started = time.time()
    cfg = load_config()
    if not cfg.get("enabled", True):
        return {"text": "", "triggered": [], "sediment": False}
    from lib import kb_prompt, synthetic_traffic
    text = kb_prompt.own_words(prompt)  # 系统消息、粘贴的日志里出现触发词，不是用户在问知识库
    test_run = bool(synthetic_traffic.declared_type())  # 测试流量照常给提示，但不记账、不当作用户纠正
    low = text.lower()
    mounts = [m for m in cfg["mounts"] if m.get("enabled", True)]
    if not mounts:  # 还没有任何库：不注入知识库提示（避免让 AI 去查一个空库）
        return {"text": "", "triggered": [], "intents": [], "sediment": False, "reflect": False, "starts": [], "empty": True,
                "latency_ms": int((time.time() - started) * 1000)}
    triggered = []
    for m in mounts:
        hits = []
        for t in m.get("triggers") or []:
            # “A+B” 是组合词：A 和 B 同时出现才算，避免单个宽词（如“知识库”）点名整套导航
            parts = [x.strip().lower() for x in str(t).split("+") if x.strip()]
            if parts and all(x in low for x in parts) and t.lower() not in {h.lower() for h in hits}:
                hits.append(t)
        if hits:
            triggered.append((m, hits))
    sediment = bool(SEDIMENT_RE.search(text))
    lines = ["EP 知识库（知识平面）可查：" + "｜".join(m["name"] for m in mounts)
             + "。方法论、领域知识、原子规则类问题用 kb_search 整句查、kb_read 读全文；写入按库归属（kb_status.ownership）。"]
    starts: list[dict] = []
    for m, hits in triggered:
        note = f"- 本轮涉及「{m['name']}」（触发词：{'、'.join(hits[:4])}）。"
        if m.get("skill"):
            note += f"配套 skill：{m['skill']}，按它的流程做。"
        if m.get("native_search"):
            note += f"规则以库内原生检索为准：{m['native_search']}。"
        if (time.time() - started) * 1000 < budget_ms:
            try:
                asked = kb_prompt.topic(text)
                res = search(asked, mounts=[m["id"]], mode="lexical", limit=12, record=False)
                seen = kb_prompt.start_paths(res["items"], {(guide_ref(cfg) or {}).get("path")}, asked, set(terms(asked)),
                                             _names_of(m["id"], [it["path"] for it in res["items"]]), terms)
                if seen:
                    note += "可先读：" + "、".join(seen) + "。"
                    starts.append({"mount": m["id"], "paths": seen})
                else:
                    note += "按这句话没找到明显对得上的文章，需要时用具体的事去查。"
            except Exception as quiet_exc:
                _note_quiet("knowledge_plane.hook_probe", quiet_exc)
        lines.append(note)
    if sediment:
        if triggered:
            own = [m for m, _ in triggered if m.get("write_mode") == "own_process"]
            target = "；".join(f"「{m['name']}」：{m.get('write_note')}" for m in own) if own else ""
        else:
            target = ""
        g = guide_ref(cfg)
        prim = next((m for m in mounts if m.get("role") == "primary"), mounts[0])
        lines.append("- 本轮像是要沉淀 / 提炼："
                     + (f"动手前先 kb_read 读《{g['title']}》（{g.get('kb_id') or g['path']}），逐条判断值不值得、融合还是新建；" if g
                        else "主库里还没有说明书，先按“值不值得、融合还是新建、不写隐私与密钥”自行判断；")
                     + (target if target else f"主库（{prim.get('name') or prim['id']}）的内容用 kb_propose 写入，自动生效、可撤销。")
                     + "没有用户明确要求就不写。交差时按说明书附一句元认知自检；发现“元认知待改进”时用 kb_note 记下（不当场改规则）。")
    intents = match_intents(text, cfg)
    for it, hits in intents:
        reads = []
        for r in it.get("read") or []:
            ref = f"{r['mount']}:{r['path']}" + (f"（section=“{r['section']}”）" if r.get("section") else "")
            reads.append(ref)
        lines.append(f"- 本轮是「{it.get('name') or it['id']}」类请求（触发词：{'、'.join(hits[:3])}）。"
                     + (f"先 kb_read 读：{'；'.join(reads)}。" if reads else "") + str(it.get("note") or ""))
    if _correction_in(text):
        if not test_run:
            _capture_correction_candidate(text, host, check_id, bool(triggered))
        lines.append("- 本轮像是用户在纠正你：先就地改正；若暴露的是规则没覆盖、没被调用或与实际冲突，用 kb_note（kind=correction，rules 填涉及的条目编号）记一条，复盘时据此按条修订。")
    reflect = bool(REFLECT_RE.search(text))
    if reflect:
        lines.append("- 本轮涉及元认知复盘：调用 kb_reflect 拿近 30 天的使用信号，再按说明书对元认知文档提按条修订（附信号证据，不放宽旧门禁，黄金题集不能下降）。"
                     "平时信号攒够会自动复盘，这次按用户要求立即做；提案直接生效，不需要等人审。")
    if (triggered or sediment or reflect or intents) and not test_run:
        audit("probe", "hook_probe", host=host, check_id=check_id or None, triggered=[m["id"] for m, _ in triggered],
              words=[w for _, hits in triggered for w in hits[:4]],
              sediment=sediment, reflect=reflect, intents=[it["id"] for it, _ in intents], starts=starts,
              latency_ms=int((time.time() - started) * 1000))
    body = "\n".join(lines)
    attr = f' check_id="{check_id}"' if check_id else ""
    return {"text": f"<ep_knowledge_plane{attr}>\n{body}\n</ep_knowledge_plane>", "triggered": [m["id"] for m, _ in triggered],
            "intents": [it["id"] for it, _ in intents], "sediment": sediment, "reflect": reflect, "starts": starts, "latency_ms": int((time.time() - started) * 1000)}


# --------------------------------------------------------------------------- 元认知飞轮：复盘信号

DIR_LABELS = {  # 常见英文目录名的中文说明，只用于展示
    "wiki": "正文", "meta": "元规则与索引", "raw": "原始资料", "inbox": "待处理提案", "rules": "规则卡", "pitfalls": "踩坑卡",
    "sources": "来源卡", "distill": "蒸馏区", "templates": "模板", "obsidian_graph": "知识图谱", "dataset": "数据真源",
}


def _dir_label(seg: str) -> str:
    if seg in DIR_LABELS:
        return DIR_LABELS[seg]
    return re.sub(r"^(\d+[_\-. ]+|[A-Z]\d?[_\-])", "", seg) or seg


def coverage(days: int = 30) -> dict:
    """知识库涵盖方向：按目录分组（过大的目录自动再细分一层），每组给出篇数、分块、热度和代表标题。只读。"""
    cfg = load_config()
    conn = _db()
    heat: dict[tuple, float] = {}
    try:
        for it in usage(days, limit=2000).get("items", []):
            heat[(it["mount"], it["path"])] = float(it.get("score") or 0)
    except Exception as quiet_exc:
        _note_quiet("knowledge_plane.coverage", quiet_exc)
    chunks = {(m, r): n for m, r, n in conn.execute(
        "SELECT d.mount, d.rel, COUNT(c.id) FROM docs d LEFT JOIN chunks c ON c.doc_id=d.id GROUP BY d.id")}
    out = []
    for m in cfg["mounts"]:
        if not m.get("enabled", True):
            continue
        rows = conn.execute("SELECT rel, title, type, status FROM docs WHERE mount=?", (m["id"],)).fetchall()
        total = len(rows) or 1

        def key_of(rel: str, depth: int) -> str:
            parts = rel.split("/")
            return "/".join(parts[:min(depth, len(parts) - 1)]) if len(parts) > 1 else ""

        groups: dict[str, list] = {}
        for r in rows:
            groups.setdefault(key_of(r[0], 1), []).append(r)
        # 某个目录占比超过 35% 且还有子目录时，再细分一层（最多到第 3 层）
        for depth in (2, 3):
            for k in list(groups):
                members = groups[k]
                if k and len(members) / total > 0.35 and k.count("/") == depth - 2:
                    sub: dict[str, list] = {}
                    for r in members:
                        sub.setdefault(key_of(r[0], depth) or k, []).append(r)
                    if len(sub) > 1:
                        del groups[k]
                        groups.update(sub)
        tiers = {"active": 0, "draft": 0, "archive": 0, "unknown": 0, "hidden": 0}
        dirs = []
        for k, members in groups.items():
            score = sum(heat.get((m["id"], r[0]), 0.0) for r in members)
            used = sum(1 for r in members if heat.get((m["id"], r[0])))
            ranked = sorted(members, key=lambda r: (-heat.get((m["id"], r[0]), 0.0), -chunks.get((m["id"], r[0]), 0)))
            for r in members:
                tiers[_tier(m, r[0], r[3], cfg.get("retrieval") or {})] += 1
            dirs.append({"key": k, "label": "根目录（核心文档）" if not k else " / ".join(_dir_label(x) for x in k.split("/")[-2:]),
                         "docs": len(members), "chunks": sum(chunks.get((m["id"], r[0]), 0) for r in members),
                         "heat": round(score, 1), "used_docs": used,
                         "samples": [{"path": r[0], "title": r[1] or Path(r[0]).stem} for r in ranked[:5]]})
        dirs.sort(key=lambda d: -d["docs"])
        out.append({"mount": m["id"], "name": m["name"], "role": m.get("role"), "docs": len(rows),
                    "chunks": sum(chunks.get((m["id"], r[0]), 0) for r in rows), "tiers": tiers, "directions": dirs})
    return {"plane": PLANE, "window_days": days, "mounts": out,
            "note": "方向按目录自动分组：占比超过 35% 的大目录会再细分一层；热度 = 近 N 天被检索命中与被读取的加权分。"}


def _git_log(root: str, rel: str, n: int = 20) -> list[dict]:
    try:
        res = _git(root, "log", f"-{n}", "--date=iso-strict", "--format=%h%x1f%ad%x1f%s", "--", rel, timeout=15)
    except Exception as quiet_exc:
        _note_quiet("knowledge_plane._git_log", quiet_exc)
        return []
    rows = []
    for line in res.stdout.splitlines():
        parts = line.split("\x1f")
        if len(parts) == 3:
            rows.append({"commit": parts[0], "at": parts[1], "message": parts[2]})
    return rows


def flywheel(days: int = 30) -> dict:
    """飞轮与元认知：四个环节的当前数字、元认知文档的大纲与修订记录、飞轮转动时间线。只读。"""
    cfg = load_config()
    mr = meta_review(days)
    sd, rd, hk = mr["sediment"], mr["reading"], mr["hook"]
    golden = _read_jsonl(GOLDEN_RESULTS_PATH, 200)
    docs, events = [], []
    rl = mr.get("roles") or roles(cfg)
    for spec in rl.get("meta_docs") or []:
        mnt = next((m for m in cfg["mounts"] if m["id"] == spec["mount"]), None)
        rel = spec.get("path")
        info = {"kb_id": spec.get("kb_id") or None, "mount": spec["mount"], "path": rel, "role": spec["role"], "key": spec.get("key"),
                "revise": spec.get("revise"), "outline": [], "summary": "", "revisions": []}
        if mnt and rel:
            fp = Path(mnt["path"]).expanduser() / rel
            if fp.exists():
                text = fp.read_text(encoding="utf-8", errors="replace")
                _, body = parse_frontmatter(text)
                info["title"] = next((l[2:].strip() for l in body.splitlines() if l.startswith("# ")), Path(rel).stem)
                info["outline"] = [l.lstrip("#").strip() for l in body.splitlines() if l.startswith("## ")][:12]
                quote = next((l.lstrip("> ").strip() for l in body.splitlines() if l.startswith(">")), "")
                quote = re.sub(r"\*\*|\[\^?[^\]]*\]|\([^)]*https?://[^)]*\)", "", quote)
                info["summary"] = quote[:160] + ("…" if len(quote) > 160 else "")
                info["revisions"] = _git_log(mnt["path"], rel, 20)
                for rv in info["revisions"]:
                    events.append({"at": rv["at"], "kind": "method", "title": f"修订《{info['title']}》", "detail": rv["message"],
                                   "ref": rv["commit"], "mount": mnt["id"]})
        docs.append(info)
    try:
        _sig = _meta_signals(Path(_primary(cfg)["path"]).expanduser(), "")
        for n in _sig["notes"][-40:]:
            events.append({"at": n["at"], "kind": "signal", "title": f"{NOTE_KINDS.get(n['kind'], n['kind'])}" + ("（已提修订）" if n["resolved"] else ""),
                           "detail": n["text"], "ref": n["id"]})
        for a in _sig["archive"][-40:]:
            events.append({"at": a["decided_at"], "kind": "proposal", "title": ("采纳" if a["outcome"] == "accepted" else "拒绝") + f"提案：{a.get('title') or a['name']}",
                           "detail": a.get("reason") or a.get("target") or "", "ref": a["name"]})
    except Exception as quiet_exc:
        _note_quiet("knowledge_plane.flywheel", quiet_exc)
    prev = None
    for g in golden:
        same_set = prev is not None and prev.get("cases") == g.get("cases")
        delta = round((g.get("mrr") or 0) - (prev.get("mrr") or 0), 3) if same_set else None
        if prev is not None and not same_set:
            cmp = f"（题集 {prev.get('cases')}→{g.get('cases')} 道，扩充后不能直接比较）"
        elif delta:
            cmp = f"（同一题集较上次 {'+' if delta > 0 else ''}{delta}）"
        else:
            cmp = ""
        events.append({"at": g.get("at"), "kind": "verify", "title": f"跑回归题（{g.get('cases')} 道）",
                       "detail": f"{_reason_label(g.get('reason'))}：前3命中 {g.get('hit_at_3')}，MRR {g.get('mrr')}{cmp}",
                       "delta": delta, "cases_changed": prev is not None and not same_set})
        g["reason_label"] = _reason_label(g.get("reason"))
        prev = g
    events.sort(key=lambda e: str(e.get("at") or ""), reverse=True)
    searches = rd.get("agent_searches") or 0
    phase = ("起步期：样本还少，信号只作参考" if searches < 50 else
             "积累期：信号开始可信，按建议小步修订" if searches < 300 else "稳定期：按信号定期修订")
    latest = golden[-1] if golden else {}
    try:
        used_docs = len(usage(days, limit=2000).get("items") or [])
    except Exception as quiet_exc:
        _note_quiet("knowledge_plane.flywheel", quiet_exc)
        used_docs = None
    stages = [
        {"key": "use", "name": "① 使用", "what": "Agent 按说明书查询、读取、沉淀",
         "numbers": [{"label": "检索", "value": searches}, {"label": "被用到的文档", "value": used_docs},
                     {"label": "文档覆盖率", "value": f"{round(100 * (rd.get('coverage') or 0), 1)}%"}],
         "detail": f"近 {days} 天 Agent 检索 {searches} 次；钩子点名 {hk.get('probes', 0)} 次"},
        {"key": "signal", "name": "② 信号", "what": "系统自动记下哪里没查到、提醒准不准、哪些被拒；你的纠正由 AI 用 kb_note 记下",
         "numbers": [{"label": "未处理纠正/缺口", "value": len((mr.get("signals") or {}).get("notes_open") or [])},
                     {"label": "零结果查询", "value": len(rd.get("zero_hit_queries") or [])},
                     {"label": "钩子漏点名", "value": len(hk.get("missed_trigger_queries") or [])},
                     {"label": "点名过宽", "value": hk.get("noisy_probes", 0)},
                     {"label": "被拒提案", "value": sd.get("rejected", 0)}],
         "detail": (f"{len(mr.get('suggestions') or [])} 条复盘建议，见下方「信号说了什么」" if mr.get("suggestions") else "暂无需要处理的信号")},
        {"key": "revise", "name": "③ 改方法", "what": "据信号修订说明书、触发词、回归题（受防退化门禁约束）",
         "numbers": [{"label": f"近 {days} 天方法修订", "value": sum(1 for e in events if e["kind"] == "method"
                                                                     and (_parse_at(e["at"]) or _dt_min()) >= _since(days))},
                     {"label": "生效提案", "value": sd.get("accepted", 0)}],
         "detail": "修订须附信号证据；单一信号只作候选；不放宽已有门禁"},
        {"key": "verify", "name": "④ 验证", "what": "改完重跑回归题，成绩不得下降",
         "numbers": [{"label": "回归题", "value": latest.get("cases")}, {"label": "前3命中", "value": latest.get("hit_at_3")},
                     {"label": "MRR", "value": latest.get("mrr")}],
         "detail": f"最近一次：{_reason_label(latest.get('reason')) if latest else '—'}"},
    ]
    try:
        lag = lag_metrics(max(int(days), 90))
    except Exception as quiet_exc:
        _note_quiet("knowledge_plane.flywheel", quiet_exc)
        lag = None
    fr = friction_summary()
    return {"plane": PLANE, "window_days": days, "phase": phase, "stages": stages, "meta_docs": docs, "roles": rl, "missing_roles": rl.get("missing") or [], "suggestions": mr.get("suggestions") or [],
            "lag": lag, "friction": fr, "auto_reflect": _auto_reflect_summary(fr),
            "ledger": mr.get("ledger"), "replay": mr.get("replay"),
            "golden_series": [{"at": g.get("at"), "reason": g.get("reason_label") or g.get("reason"), "cases": g.get("cases"), "hit_at_1": g.get("hit_at_1"),
                               "hit_at_3": g.get("hit_at_3"), "mrr": g.get("mrr")} for g in golden],
            "timeline": events[:60], "suggestions": mr.get("suggestions") or [], "how_to_revise": mr.get("how_to_revise")}


def _auto_reflect_summary(friction: dict) -> dict | None:
    ar = _ar()
    if not ar:
        return None
    try:
        return ar.status_summary(sys.modules[__name__], friction=friction)
    except Exception as error:  # noqa: BLE001
        return {"enabled": True, "next": {"state": "error", "text": f"状态读取失败：{type(error).__name__}"}, "runs": []}


REASON_LABELS = {
    "manual": "手动运行", "schedule": "每晚自动", "nightly": "每晚自动", "seed": "初始种子题",
    "after-rsi-revision": "修订防退化通则后复测", "after-reindex": "重建索引后复测", "add-review-cases": "新增 2 道审核类题",
    "zscore-fusion": "融合方式改为标准化加权", "embeddinggemma": "向量模型换成 EmbeddingGemma",
    "widen-teaching-case": "放宽一道题的可接受答案", "audit-fix": "按审计意见修复后复测",
}


def _reason_label(reason: Any) -> str:
    r = str(reason or "")
    return REASON_LABELS.get(r, r or "未注明")


def _since(days: int):
    import datetime as _dt
    return _dt.datetime.now().astimezone() - _dt.timedelta(days=days)


def _dt_min():
    import datetime as _dt
    return _dt.datetime.min.replace(tzinfo=_dt.timezone.utc)


# 元认知文档不再在代码里登记：按角色从配置 / frontmatter / 约定解析，见 roles() 与 lib/kb_roles.py。


LEDGER_PATH = "meta/规则台账.json"       # 每条元认知条目的类别、出生模型、起源案例（只存标签，计数现算）
EXAMPLES_LOG = "meta/沉淀样例.jsonl"     # 好坏成对的提炼样例：读说明书时一起给出
REPLAY_LOG = "meta/回放案例.jsonl"        # 起源案例：引出一条修订的那次失败，供“无补丁 / 有补丁”对照回放
RULE_KINDS = {"domain_invariant", "model_workaround", "unlabeled"}
RULE_ID_RE = re.compile(r"\[((?:g|r)-\d{2,3})\]")


def _meta_doc_rules(cfg: dict) -> dict:
    """主库元认知文档（说明书、防退化通则）里现行的条目编号 → 所在文档（“历史”区里的旧原文不算）。"""
    out = {}
    for d in meta_docs(cfg):
        if d.get("revise") != "auto" or not d.get("kb_id"):  # 参考库的演进规范按各自流程修订
            continue
        mnt = next((x for x in cfg["mounts"] if x["id"] == d["mount"]), None)
        if not mnt:
            continue
        full = Path(mnt["path"]).expanduser() / d["path"]
        try:
            text = full.read_text(encoding="utf-8").split("\n## 历史", 1)[0]
        except OSError:
            continue
        for rid in RULE_ID_RE.findall(text):
            out.setdefault(rid, d["kb_id"])
    return out


def _ledger_labels(root: Path) -> dict:
    try:
        return json.loads((root / LEDGER_PATH).read_text(encoding="utf-8")).get("rules") or {}
    except (OSError, ValueError):
        return {}


def rule_ledger(days: int = 180) -> dict:
    """规则台账：每条现行元认知条目的类别、出生模型、起源案例，以及近期有害 / 有用信号与回放案例数。只读。

    有害分 = 指向该条目的纠正、显式标记、事后改写、AI 自检信号按权重相加；evidence 是把这些信号折成独立证据后的结果
    （同一宿主同一天算一个单位）。“有用”分三层、互不相加：helpful = 用户认可（最弱，认可常与迎合同时出现）；
    replay_verified = 起源案例回放里“去掉它就复发、留着就不复发”的案例数（唯一能说明因果的一层）；
    replay_unreproduced = 去掉它也不再出错的案例数（当前模型下这条可能已经不需要）。没被纠正不等于有用，所以不计。
    类别 model_workaround（弥补模型短板的补丁）在换主力模型时要做成组关闭回放；domain_invariant（你的私有约定）不随模型变。
    """
    import datetime as _dt
    cfg = load_config()
    root = Path(_primary(cfg)["path"]).expanduser()
    since = (_dt.datetime.now().astimezone() - _dt.timedelta(days=int(days))).isoformat()
    labels = _ledger_labels(root)
    sig = _meta_signals(root, since)
    cases = _read_replay_cases(root)
    verdicts = _replay_verdicts()
    rules = {}
    for rid, kb_id in _meta_doc_rules(cfg).items():
        lab = labels.get(rid) or {}
        mine = [c.get("id") for c in cases if rid in (c.get("rules") or [])]
        got = [verdicts[c] for c in mine if c in verdicts]
        rules[rid] = {"rule": rid, "doc": kb_id, "kind": lab.get("kind") or "unlabeled",
                      "origin_model": lab.get("origin_model") or "", "origin_case": lab.get("origin_case") or "",
                      "note": lab.get("note") or "", "harmful": 0.0, "helpful": 0, "last_signal": "",
                      **{k: lab[k] for k in ("reason", "scope", "last_replay", "last_verified_at", "expires_at", "status", "control") if k in lab},
                      "replay_cases": len(mine),
                      "replay_verified": sum(1 for v in got if v["verdict"] == "verified"),
                      "replay_unreproduced": sum(1 for v in got if v["verdict"] == "unreproduced"),
                      "replay_not_fixed": sum(1 for v in got if v["verdict"] == "not_fixed")}
    open_by: dict[str, list] = {}
    for n in sig["notes"]:
        for rid in n.get("rules") or []:
            r = rules.get(rid)
            if not r:
                continue
            if n.get("kind") == "praise":
                r["helpful"] += 1
            else:
                r["harmful"] += note_weight(n)
                if not n.get("resolved"):
                    open_by.setdefault(rid, []).append(n)
            r["last_signal"] = max(r["last_signal"], str(n.get("at") or ""))
    for rid, r in rules.items():
        r["evidence"] = _evidence_units(open_by.get(rid, []))
    items = sorted(rules.values(), key=lambda r: (-r["harmful"], r["rule"]))
    # 可以考虑退役的：回放显示去掉也不再出错，且近期没有任何信号指向它。只列候选，停用仍走按条补丁
    retire = [r["rule"] for r in items if r["replay_unreproduced"] and not r["replay_verified"] and not r["harmful"]]
    budget = int(((cfg.get("write") or {}).get("rule_budget")) or 0)
    per_doc: dict[str, int] = {}
    for r in items:
        per_doc[r["doc"]] = per_doc.get(r["doc"], 0) + 1
    return {"window_days": days, "items": items,
            "counts": {k: sum(1 for r in items if r["kind"] == k) for k in sorted(RULE_KINDS)},
            "workarounds": [r["rule"] for r in items if r["kind"] == "model_workaround"],
            "retire_candidates": retire,
            "budget": {"limit": budget or None, "live": per_doc, "full": [d for d, n in per_doc.items() if budget and n >= budget]},
            "doc_usage": _gov_signals(days)}


def _gov_signals(days: int) -> dict | None:
    """I3：生效文档的使用信号（被读、被纠正）。只读汇总，开关 governance.signals_enabled（默认开）。"""
    gov = _gov()
    try:
        if gov and gov.gcfg(sys.modules[__name__])["signals_enabled"]:
            _fire("kb_signals")
            sig = gov.doc_signals(sys.modules[__name__], days=max(int(days), 30))
            return {"totals": sig["totals"], "items": sig["items"][:20], "window_days": sig["window_days"]}
    except Exception as error:
        return {"error": str(error)[:200]}
    return None


REPLAY_RESULTS_PATH = KP_ROOT / "replay-results.jsonl"


def _replay_verdicts() -> dict:
    """每个起源案例最近一次回放的裁决。A = 没有这条补丁，B = 有。
    verified：A 多数失败且 B 不失败（补丁确实在起作用）；unreproduced：A 也不怎么失败（当前模型下可能已不需要）；
    not_fixed：有补丁仍失败。"""
    out = {}
    for row in _read_jsonl(REPLAY_RESULTS_PATH, 2000):
        cond = row.get("conditions") or {}
        a, b = cond.get("A") or {}, cond.get("B") or {}
        if row.get("kind") == "paired" or not row.get("case") or "fail" not in a or "fail" not in b:
            continue  # 任务级配对回放（带 / 不带知识库）另由 paired_summary 读，不算单条补丁的裁决
        if a["fail"] < 2:
            verdict = "unreproduced"
        elif b["fail"] == 0:
            verdict = "verified"
        else:
            verdict = "not_fixed"
        out[row["case"]] = {"verdict": verdict, "at": row.get("at"), "runs": row.get("runs"), "model": row.get("model"),
                            "a_fail": a["fail"], "b_fail": b["fail"], "a_state": row.get("a_state") or ""}
    return out


def ledger_label(rule: str, kind: str, origin_model: str = "", origin_case: str = "", note: str = "",
                 host: str = "console", card: dict | None = None) -> dict:
    """给一条元认知条目打标签（类别 / 出生模型 / 起源案例）。只写标签文件，不动条目正文。
    card（J1 规则卡，可选）：reason / scope / last_replay / last_verified_at / expires_at / status / control，
    校验后合并进该条；不给 card 时，台账里该条已有的卡片字段原样保留（不会被重新打标签冲掉）。"""
    cfg = load_config()
    if host not in ((cfg.get("routing") or {}).get("allowed_hosts") or []):
        raise ValueError(f"host_not_allowed:{host}")
    if not RULE_ID_RE.fullmatch(f"[{rule}]"):
        raise ValueError("rule_id:形如 g-28 / r-05")
    if kind not in RULE_KINDS:
        raise ValueError(f"rule_kind:{'/'.join(sorted(RULE_KINDS))}")
    root = Path(_primary(cfg)["path"]).expanduser()
    if rule not in _meta_doc_rules(cfg):
        raise ValueError("rule_not_found:只给现行元认知条目打标签")
    f = root / LEDGER_PATH
    data = _state_json.read_for_update(f, {"schema": "kb-rule-ledger.v1", "rules": {}})
    before = f.read_text(encoding="utf-8") if f.exists() else None
    base_entry = {k: v for k, v in {"kind": kind, "origin_model": origin_model.strip()[:60],
                                    "origin_case": origin_case.strip()[:120], "note": note.strip()[:200],
                                    "labeled_at": _now(), "labeled_by": host}.items() if v}
    old = (data.get("rules") or {}).get(rule) or {}
    kept = {k: old[k] for k in ("reason", "scope", "last_replay", "last_verified_at", "expires_at", "status", "control") if k in old}
    entry = {**kept, **base_entry}
    if card:
        try:
            from . import flywheel_card as _fc
        except ImportError:
            import flywheel_card as _fc  # type: ignore
        entry = _fc.merge_card_update(entry, card)
    data.setdefault("rules", {})[rule] = entry
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    ok, commit, log = _commit(root, [LEDGER_PATH], f"kb(ledger): {rule} {kind}", host=host)
    if not ok:
        if before is None:
            f.unlink(missing_ok=True)
        else:
            f.write_text(before, encoding="utf-8")
        return {"ok": False, "error": "pre_commit_refused", "log": log[-2000:]}
    audit("write", "ledger_label", host=host, rule=rule, rule_kind=kind)
    return {"ok": True, "rule": rule, "commit": commit}


def _read_replay_cases(root: Path) -> list[dict]:
    out = []
    try:
        for line in (root / REPLAY_LOG).read_text(encoding="utf-8").splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    except OSError:
        pass
    return out


# read：过程记录里读过路径含 value 的文件即通过（确定性，优先于 judge；“有没有先读某篇”这类问题都用它）
REPLAY_CHECKS = {"contains", "not_contains", "read", "judge"}


REPLAY_CASE_KINDS = {"origin", "task"}


def _read_examples(root: Path) -> list[dict]:
    return _read_jsonl(root / EXAMPLES_LOG, 5000)


def sediment_examples(material_type: str = "", limit: int = 8) -> dict:
    rows = _read_examples(Path(_primary(load_config())["path"]).expanduser())
    return {"ok": True, "total": len(rows), "items": _kb_intake.pick_examples(rows, material_type, limit),
            "repeated_mistakes": _kb_intake.repeated_mistakes(rows)}


@_exclusive
def sediment_example_add(bad: str, good: str, why: str, source: str, material_type: str = "通用", mistake: str = "",
                         quote: str = "", host: str = "console") -> dict:
    """存一对好坏样例：同一处内容，提炼坏了是什么样、提炼好了是什么样、差在哪。之后每次读说明书都会带上。"""
    cfg = load_config()
    if host not in ((cfg.get("routing") or {}).get("allowed_hosts") or []):
        raise ValueError(f"host_not_allowed:{host}")
    fields = {"material_type": material_type or "通用", "mistake": mistake, "quote": quote, "bad": bad, "good": good, "why": why, "source": source}
    fields = {k: str(v or "").strip() for k, v in fields.items()}
    problems = _kb_intake.example_problems(fields) + [f"{k} 超过 400 字" for k, v in fields.items() if len(v) > 400]
    if problems:
        raise ValueError("example:" + "；".join(problems))
    if any(re.search(pat, v) for pat in (cfg.get("privacy") or {}).get("secret_patterns") or [] for v in fields.values()):
        raise ValueError("secret_detected_refused")
    root = Path(_primary(cfg)["path"]).expanduser()
    rows = _read_examples(root)
    if any(_kb_intake.norm(r.get("bad")) == _kb_intake.norm(fields["bad"]) for r in rows):
        return {"ok": False, "error": "example_exists"}
    eid = "s-" + hashlib.sha1((fields["bad"] + fields["good"]).encode()).hexdigest()[:8]
    f = root / EXAMPLES_LOG
    before = f.read_text(encoding="utf-8") if f.exists() else None
    f.parent.mkdir(parents=True, exist_ok=True)
    row = {"id": eid, "at": _now(), "host": host, **{k: v for k, v in fields.items() if v}}
    _write_text(f, (before or "") + json.dumps(row, ensure_ascii=False) + "\n")
    ok, commit, log = _commit(root, [EXAMPLES_LOG], f"kb(example): {eid} {fields['mistake'][:30]}", host=host)
    if not ok:
        if before is None:
            f.unlink(missing_ok=True)
        else:
            _write_text(f, before)
        return {"ok": False, "error": "pre_commit_refused", "log": log[-2000:]}
    audit("write", "sediment_example", host=host, id=eid, mistake=fields["mistake"])
    return {"ok": True, "id": eid, "commit": commit, "repeated_mistakes": _kb_intake.repeated_mistakes(rows + [row])}


def replay_case_add(prompt: str, check: dict, rules: list[str] | None = None, note_id: str = "", base_commit: str = "",
                    host: str = "console", mode: str = "cold", context: list | None = None,
                    kind: str = "origin", task_at: str = "") -> dict:
    """存一个起源案例：当时的提问 + 一条能机器判定的检查 + 出事时的知识库版本。

    kind：origin（默认，引出某条修订的那次失败，供“无补丁 / 有补丁”对照）或 task（一个历史任务，
          供 meta-replay.py --paired 做“不带知识库 / 带知识库”配对回放）。task 案例的检查要按回答本身判对错
          （contains / not_contains / judge）；read 型检查在不带知识库时必然不过，配对结果没有信息量。
    task_at：任务发生的时间（ISO）。给了它而没给 base_commit 时，取该时刻之前的最后一个提交，
          保证回放用的知识库里没有事后写的排错笔记（防泄题）。

    mode：cold（默认，回放时只发原话，还原出事现场）或 guided（回放时提醒先读宪章与说明书）。
    context：出事前的对话 [{role: user|assistant, text}]，回放时排在原话前面——长对话里“以为自己已经知道”
             这类失败，只发原话复现不出来。每段 ≤12000 字，合计 ≤30000 字，同样过密钥检查。
    check：{"type": "contains" | "not_contains", "value": "..."} 按回答文本判定；
           {"type": "judge", "value": "一句是非题"} 交给另一个模型盲判（回放脚本用 Codex 判 Claude 的回答）。
    之后任何指向这些条目的修订，都可以用 meta-replay.py 在临时 worktree 里做“无补丁 / 有补丁”各 3 次的对照。
    """
    cfg = load_config()
    if host not in ((cfg.get("routing") or {}).get("allowed_hosts") or []):
        raise ValueError(f"host_not_allowed:{host}")
    prompt = (prompt or "").strip()
    if not (4 <= len(prompt) <= 4000):
        raise ValueError("prompt_length:4–4000 字，写当时用户的原话")
    if not isinstance(check, dict) or check.get("type") not in REPLAY_CHECKS or not str(check.get("value") or "").strip():
        raise ValueError(f"check:{{type: {'/'.join(sorted(REPLAY_CHECKS))}, value}}")
    for pat in (cfg.get("privacy") or {}).get("secret_patterns") or []:
        if re.search(pat, prompt) or re.search(pat, str(check.get("value"))):
            raise ValueError("secret_detected_refused")
    if mode not in ("cold", "guided"):
        raise ValueError("mode:cold/guided")
    if kind not in REPLAY_CASE_KINDS:
        raise ValueError(f"case_kind:{'/'.join(sorted(REPLAY_CASE_KINDS))}")
    when = _parse_at(task_at) if str(task_at or "").strip() else None
    if str(task_at or "").strip() and not when:
        raise ValueError("task_at:ISO 时间，如 2026-12-14T15:00:00-08:00")
    turns = []
    for t in context or []:
        role, text = str((t or {}).get("role") or ""), str((t or {}).get("text") or "").strip()
        if role not in ("user", "assistant") or not text or len(text) > 12000:
            raise ValueError("context:[{role: user|assistant, text ≤12000 字}]")
        turns.append({"role": role, "text": text})
    if sum(len(t["text"]) for t in turns) > 30000:
        raise ValueError("context_too_long:合计 ≤30000 字")
    for pat in (cfg.get("privacy") or {}).get("secret_patterns") or []:
        if any(re.search(pat, t["text"]) for t in turns):
            raise ValueError("secret_detected_refused")
    root = Path(_primary(cfg)["path"]).expanduser()
    base = (base_commit or "").strip()
    if not base and when:  # 任务发生之前的最后一个提交
        base = _git(str(root), "rev-list", "-1", "--abbrev-commit", "--before=" + when.isoformat(), "HEAD").stdout.strip()
        if not base:
            raise ValueError("task_at_before_first_commit")
    base = base or _git(str(root), "rev-parse", "--short", "HEAD").stdout.strip()
    if _git(str(root), "cat-file", "-e", base + "^{commit}").returncode != 0:
        raise ValueError("base_commit_not_found")
    cid = "c-" + hashlib.sha1((prompt + _now()).encode()).hexdigest()[:8]
    row = {"id": cid, "at": _now(), "prompt": prompt, "check": {"type": check["type"], "value": str(check["value"]).strip()[:600]},
           "rules": [str(r).strip() for r in (rules or []) if str(r).strip()][:8], "note_id": note_id or "",
           "base_commit": base, "host": host, "mode": mode}
    if kind != "origin":
        row["kind"] = kind
    if when:
        row["task_at"] = when.isoformat()
    if turns:
        row["context"] = turns
    f = root / REPLAY_LOG
    f.parent.mkdir(parents=True, exist_ok=True)
    with f.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    ok, commit, log = _commit(root, [REPLAY_LOG], f"kb(replay): {cid} {prompt[:30]}", host=host)
    if not ok:
        lines = f.read_text(encoding="utf-8").splitlines()
        f.write_text("\n".join(l for l in lines if cid not in l) + ("\n" if len(lines) > 1 else ""), encoding="utf-8")
        return {"ok": False, "error": "pre_commit_refused", "log": log[-2000:]}
    audit("write", "replay_case", host=host, id=cid, rules=row["rules"])
    return {"ok": True, "id": cid, "commit": commit}


PAIRED_OUTCOMES = {"both_pass": "两边都对", "both_fail": "两边都错", "kb_helps": "带了才对", "kb_hurts": "带了反而错",
                   "inconclusive": "判不出"}
PAIRED_WINDOW_DAYS = 90


def _paired_tally(passes: list) -> dict:
    return {"pass": sum(1 for p in passes if p is True), "fail": sum(1 for p in passes if p is False),
            "invalid": sum(1 for p in passes if p is None)}


def paired_disagree(without_kb: list, with_kb: list) -> bool:
    """两边到目前为止的结果是否不一致（或有没判出来的），需要继续补跑。每项是 True / False / None。"""
    seen = list(without_kb) + list(with_kb)
    return not without_kb or not with_kb or None in seen or len(set(seen)) != 1


def paired_outcome(without_kb: list, with_kb: list) -> dict:
    """同一个任务不带 / 带知识库的配对结果。每边按有效运行的多数判对错；
    stable = 两边各自的有效运行全部一致且没有无效运行（“稳定做对”比“做对过一次”更能说明问题）。
    任一边没有有效运行或对错打平 → inconclusive。"""
    a, b = _paired_tally(without_kb), _paired_tally(with_kb)
    if a["pass"] == a["fail"] or b["pass"] == b["fail"]:
        outcome = "inconclusive"
    else:
        a_ok, b_ok = a["pass"] > a["fail"], b["pass"] > b["fail"]
        outcome = ("both_pass" if b_ok else "kb_hurts") if a_ok else ("kb_helps" if b_ok else "both_fail")
    stable = outcome != "inconclusive" and all(not t["invalid"] and not (t["pass"] and t["fail"]) for t in (a, b))
    return {"outcome": outcome, "label": PAIRED_OUTCOMES[outcome], "stable": stable, "without_kb": a, "with_kb": b}


def paired_suspects(runs: list[dict]) -> list[dict]:
    """带知识库那一边做错的运行里读过哪些文档（嫌疑清单，只是线索）。runs: [{pass, reads: ["Read: 路径", ...]}]。
    passed_runs 是同一篇在做对的运行里也被读到的次数：做对做错都读了的，嫌疑更小。"""
    bad: dict[str, int] = {}
    good: dict[str, int] = {}
    for run in runs or []:
        docs = {str(r)[5:].strip() for r in run.get("reads") or [] if str(r).startswith("Read:") and str(r)[5:].strip()}
        bucket = bad if run.get("pass") is False else good if run.get("pass") is True else None
        for d in docs if bucket is not None else ():
            bucket[d] = bucket.get(d, 0) + 1
    return sorted(({"path": d, "failed_runs": n, "passed_runs": good.get(d, 0)} for d, n in bad.items()),
                  key=lambda x: (x["passed_runs"] - x["failed_runs"], x["path"]))


def paired_summary(days: int = PAIRED_WINDOW_DAYS) -> dict:
    """近 N 天任务级配对回放的汇总（每个案例只取最近一次）。只读，只做提示。"""
    since = _since(int(days))
    latest: dict[str, dict] = {}
    for row in _read_jsonl(REPLAY_RESULTS_PATH, 2000):
        if row.get("kind") != "paired" or not row.get("case") or row.get("outcome") not in PAIRED_OUTCOMES:
            continue
        at = _parse_at(row.get("at"))
        if at and at >= since:
            latest[row["case"]] = row
    arms = lambda r, k: {f: ((r.get("arms") or {}).get(k) or {}).get(f, 0) for f in ("pass", "fail", "invalid")}  # noqa: E731
    items = [{"case": r["case"], "at": r.get("at"), "model": r.get("model"), "outcome": r["outcome"],
              "label": PAIRED_OUTCOMES[r["outcome"]], "stable": bool(r.get("stable")), "base": r.get("base"),
              "prompt_head": r.get("prompt_head") or "", "check_kb_bound": bool(r.get("check_kb_bound")),
              "without_kb": arms(r, "without_kb"), "with_kb": arms(r, "with_kb")}
             for r in sorted(latest.values(), key=lambda r: str(r.get("at") or ""))]
    flips, docs = [], {}
    for r in latest.values():
        if r["outcome"] != "kb_hurts":
            continue
        flips.append({"case": r["case"], "at": r.get("at"), "stable": bool(r.get("stable")),
                      "prompt_head": r.get("prompt_head") or "", "suspects": (r.get("suspects") or [])[:12]})
        for s in r.get("suspects") or []:
            d = docs.setdefault(s.get("path"), {"path": s.get("path"), "cases": [], "failed_runs": 0, "passed_runs": 0})
            d["cases"].append(r["case"])
            d["failed_runs"] += int(s.get("failed_runs") or 0)
            d["passed_runs"] += int(s.get("passed_runs") or 0)
    return {"window_days": int(days), "cases": len(items),
            "counts": {k: sum(1 for i in items if i["outcome"] == k) for k in PAIRED_OUTCOMES},
            "items": items, "negative_flips": flips,
            "suspect_docs": sorted(docs.values(), key=lambda d: (-len(d["cases"]), d["passed_runs"] - d["failed_runs"], str(d["path"])))[:20],
            "note": "配对回放只比同一任务带与不带知识库的差值；案例只有十来个时不下平均结论，嫌疑文档只是线索，不自动改任何文档。"}


FREEZE_MIN_TRIGGERS = 20      # 单库触发少于此数时冻结触发词调参（样本太少，调了也测不出好坏）
OBSERVE_MIN_DAYS = 90         # 冷门文档观察期（冷启动期不淘汰冷门文档）
OBSERVE_MIN_SEARCHES = 150
TRIAGE_MIN_DAYS = 180
TRIAGE_MIN_SEARCHES = 300
# 修订依据（证据文档）不再写死：按角色解析，见 evidence_docs() 与 lib/kb_roles.py。


def _observation_phase(conn) -> dict:
    """系统处于冷门文档观察的哪个阶段：按上线天数 + 累计 Agent 检索次数（不只看日历）。"""
    import datetime as _dt
    rows = _read_jsonl(AUDIT_PATH)
    first = min((t for t in (_parse_at(r.get("at")) for r in rows) if t), default=None)
    days = (_dt.datetime.now().astimezone() - first).days if first else 0
    searches = sum(1 for r in rows if r.get("kind") == "search"
                   and str(r.get("host") or "") not in ("console", "test", "schedule", "hook", "golden"))
    if days < OBSERVE_MIN_DAYS or searches < OBSERVE_MIN_SEARCHES:
        stage = "cold_start"
    elif days < TRIAGE_MIN_DAYS or searches < TRIAGE_MIN_SEARCHES:
        stage = "draft_only"
    else:
        stage = "triage"
    return {"stage": stage, "days": days, "searches": searches,
            "thresholds": {"observe": [OBSERVE_MIN_DAYS, OBSERVE_MIN_SEARCHES], "triage": [TRIAGE_MIN_DAYS, TRIAGE_MIN_SEARCHES]}}


def _classify_unused_probes(noisy: list[dict], rows: list[dict]) -> dict:
    """“钩子点名了但 Agent 没用”按行为代理初分：
    - redundant：点名前 60 分钟内 Agent 已查过 / 读过同一个库 → 合法冗余，不惩罚钩子；
    - missed_lookup：点名后 30 分钟内 Agent 又去查了同一个库 → 疑似 AI 漏查，改提示而不是收紧触发；
    - undetermined：其余，真误报与漏查都有可能，留待样本够了再判。"""
    import datetime as _dt
    uses = []
    for r in rows:
        if r.get("kind") in ("search", "read") and str(r.get("host") or "") not in ("console", "test", "schedule", "hook", "golden"):
            t = _parse_at(r.get("at"))
            if not t:
                continue
            mounts = set(r.get("mounts") or ([r["mount"]] if r.get("mount") else []))
            mounts |= {h.split(":", 1)[0] for h in (r.get("top") or []) if ":" in h}
            uses.append((t, mounts))
    out = {"redundant": [], "missed_lookup": [], "undetermined": []}
    for p in noisy:
        t = _parse_at(p.get("at"))
        trig = set(p.get("triggered") or [])
        if not t:
            out["undetermined"].append(p)
            continue
        before = any(t - _dt.timedelta(minutes=60) <= ut < t and (m & trig) for ut, m in uses)
        after = any(t < ut <= t + _dt.timedelta(minutes=30) and (m & trig) for ut, m in uses)
        out["redundant" if before else "missed_lookup" if after else "undetermined"].append(p)
    return out


def meta_review(days: int = 30) -> dict:
    """元认知复盘：把散落的使用信号汇成一份摘要，供 Agent 据此修订说明书等元认知文档。只读。"""
    import datetime as _dt
    cfg = load_config()
    conn = _db()
    now = _dt.datetime.now().astimezone()
    since = now - _dt.timedelta(days=int(days))
    rows = [r for r in _read_jsonl(AUDIT_PATH) if (_parse_at(r.get("at")) or since) >= since]
    agent = lambda r: str(r.get("host") or "") not in ("console", "test", "schedule", "hook")  # noqa: E731

    # 1) 沉淀质量：采纳 / 拒绝及拒绝原因（暴露“值不值得”的判断标准哪里松了）
    proposals = [r for r in rows if r.get("action") == "propose"]
    accepts = [r for r in rows if r.get("action") == "accept"]
    rejects = [r for r in rows if r.get("action") == "reject"]
    # 2) 是否先读了说明书：提案所在 check_id 有没有读说明书（按角色解析；没有说明书时不统计）
    rl = roles(cfg)
    g = rl.get("guide")
    guide_reads = {r.get("check_id") for r in rows if g and r.get("action") == "kb_read" and _is_guide_read(r, g) and r.get("check_id")}
    prop_with_cid = [r for r in proposals if r.get("check_id")] if g else []
    guide_compliance = (sum(1 for r in prop_with_cid if r["check_id"] in guide_reads) / len(prop_with_cid)) if prop_with_cid else None
    # 3) 读取质量：零结果查询（内容缺口）
    searches = [r for r in rows if r.get("kind") == "search" and agent(r)]
    zero = {}
    for r in searches:
        if r.get("zero") and r.get("query"):
            zero[r["query"]] = zero.get(r["query"], 0) + 1
    low_conf = {}
    for r in searches:
        if r.get("low_conf") and r.get("query"):
            low_conf[r["query"]] = r.get("vec_top")
    repairs = _repair_requeries(searches, rows)
    # 3b) 疑似用户纠正（钩子按句式抓的候选）：同一轮已经有人记过 kb_note 的不再列
    noted = {r.get("check_id") for r in rows if r.get("action") == "meta_note" and r.get("check_id")}
    cand = [c for c in _read_jsonl(CORRECTION_CANDIDATES_PATH, 500)
            if str(c.get("at", "")) >= since.isoformat() and c.get("check_id") not in noted
            and (not c.get("text") or _correction_in(c["text"]))]
    cand = _unique_corrections(cand)
    # 4) 钩子点名质量：Agent 用了知识库、但钩子当轮没点名任何库 → 触发词漏了
    probes = {r.get("check_id"): r for r in rows if r.get("action") == "hook_probe" and r.get("check_id")}
    missed = []
    for r in searches:
        cid = r.get("check_id")
        if cid and not (probes.get(cid) or {}).get("triggered"):
            missed.append(r.get("query"))
    noisy = [p for cid, p in probes.items() if p.get("triggered") and not any(x.get("check_id") == cid and x.get("kind") in ("search", "read") for x in rows)]
    noisy_split = _classify_unused_probes(noisy, rows)
    trigger_counts: dict = {}
    for p in probes.values():
        for mt in p.get("triggered") or []:
            trigger_counts[mt] = trigger_counts.get(mt, 0) + 1
    # 5) 检索回归：黄金题集
    golden = _read_jsonl(GOLDEN_RESULTS_PATH, 50)
    trend = [{"at": g.get("at"), "hit_at_1": g.get("hit_at_1"), "mrr": g.get("mrr")} for g in golden[-5:]]
    # 6) 元认知文档本身：存在吗、多久没更新
    metas = []
    for d in rl.get("meta_docs") or []:
        m = next((x for x in cfg["mounts"] if x["id"] == d["mount"]), None)
        if not m:
            continue
        rel = d.get("path")
        full = Path(m["path"]).expanduser() / rel if rel else None
        age = int((time.time() - full.stat().st_mtime) / 86400) if full and full.exists() else None
        metas.append({**d, "path": rel, "exists": bool(full and full.exists()), "days_since_change": age})
    # 7) 用不到的内容：冷门文档
    use = usage(days=days, limit=0)
    suggestions = []
    if rejects:
        suggestions.append(f"近 {days} 天有 {len(rejects)} 个提案被拒：把反复出现的拒绝原因提炼成说明书「二、值不值得沉淀」里的反例。")
    if guide_compliance is not None and guide_compliance < 1:
        suggestions.append(f"只有 {round(guide_compliance * 100)}% 的提案在同一轮先读了说明书：考虑把说明书要点前移到钩子或工具说明。")
    if low_conf:
        suggestions.append(f"{len(low_conf)} 个查询低置信（前几条语义相似度都偏低，多半是库里没有）：逐条看是知识缺口还是说法问题；"
                           "确认库里其实有答案的，把那句口语补进文档别名并收进黄金题。")
    if repairs:
        suggestions.append(f"{len(repairs)} 次换说法重查（短时间内改词再查、中间没读文档）：这是最可信的检索失败信号，"
                           "把第一次的问法和最后读的文档配成黄金题；不要因此调全局参数。")
    if cand:
        suggestions.append(f"{len(cand)} 条疑似用户纠正还没人确认（见 correction_candidates）：复盘时逐条念给用户，"
                           "用户确认与知识库的规则有关的，用 kb_note（kind=correction）记下并填涉及条目；无关的忽略。候选本身不计分。")
    if zero:
        suggestions.append(f"{len(zero)} 个查询零结果：要么是知识缺口（值得沉淀），要么是查询写法问题（补进说明书的“怎么查”）。")
    if missed:
        if len(missed) < FREEZE_MIN_TRIGGERS:
            suggestions.append(f"{len(missed)} 次 Agent 查了知识库但钩子没点名。样本不足 {FREEZE_MIN_TRIGGERS} 次：先收集，"
                               "只有在多次查询里反复出现的词才考虑补进触发词，不要按单条查询加词（单条加词是典型过拟合）。")
        else:
            suggestions.append(f"{len(missed)} 次 Agent 查了知识库但钩子没点名：从这些查询里挑反复出现的词补进对应库的触发词，补完回放历史查询确认没有新增误报。")
    if noisy:
        n_red, n_lazy, n_open = (len(noisy_split[k]) for k in ("redundant", "missed_lookup", "undetermined"))
        frozen = [mt for mt, n in trigger_counts.items() if n < FREEZE_MIN_TRIGGERS]
        msg = (f"{len(noisy)} 次钩子点名了库但 Agent 没用。按行为初分：合法冗余 {n_red} 次（之前刚查过同库，不算误报；健康系统占 15–30% 正常）、"
               f"疑似 AI 漏查 {n_lazy} 次（随后又去查了同库：应改提示措辞或工具说明，严禁因此收紧触发词）、待判定 {n_open} 次。")
        if frozen:
            msg += (f"其中 {', '.join(frozen)} 的触发次数不足 {FREEZE_MIN_TRIGGERS} 次：冻结调参，只把待判定样本收进评测集；"
                    "达到次数后再逐条判断是否真误报，只有确诊真误报才收紧（加负例或把宽词降级）。")
        else:
            msg += "只有逐条确诊为真误报的，才收紧对应触发词（加负例或把宽词降级）。"
        suggestions.append(msg)
    # 草稿晋升候选：主库里仍是 draft、但已被真实任务反复用到的文档。只列候选，是否改成 active 由用户定
    # （r-02：多源互证或实战复盘后再升）。门槛是保守的起点：全文被读 ≥2 次，且来自不同宿主或不同日期。
    promo = []
    try:
        prim = _primary(cfg)["id"]
        drafts = {rel: kid for rel, kid in conn.execute("SELECT rel, kb_id FROM docs WHERE mount=? AND lower(status)='draft'", (prim,))}
        flagged = {x for n in _meta_signals(Path(_primary(cfg)["path"]).expanduser(), since.isoformat())["notes"]
                   if n.get("kind") in ("correction", "conflict") for x in (n.get("rules") or [])}
        for x in usage(days=PROMOTE_WINDOW_DAYS, mount_id=prim, limit=1000)["items"]:
            if x["path"] not in drafts or x.get("reads", 0) < PROMOTE_MIN_READS or drafts[x["path"]] in flagged:
                continue
            days_used = {str(x.get("first_at") or "")[:10], str(x.get("last_at") or "")[:10]} - {""}
            if len(x.get("hosts") or {}) < 2 and len(days_used) < 2:
                continue
            promo.append({"kb_id": drafts[x["path"]], "path": x["path"], "reads": x.get("reads"), "hits": x.get("hits"),
                          "hosts": sorted(x.get("hosts") or {}), "first_at": x.get("first_at"), "last_at": x.get("last_at")})
    except Exception as quiet_exc:  # noqa: BLE001  候选清单算不出来不影响复盘
        _note_quiet("knowledge_plane.meta_review", quiet_exc)
        promo = []
    if promo:
        suggestions.append(f"{len(promo)} 篇草稿已被真实任务反复读到（见 promotion_candidates）：被用到只说明它有用，不等于内容已核实。"
                           "转正前先做两件事：二手调研用 kb_ledger 的 verify_sources 核对出处是否存在；要据以行动的关键结论打开原文核对。核对过的用融合提案把 status 改成 active 并在 sources 里写明核对了什么；没核对的保持草稿。")
    stale_golden = []
    if golden:
        last_at = str(golden[-1].get("at") or "")
        stale_golden = [r for r in rows if r.get("action") in ("accept", "apply_config_proposal", "config_set") and str(r.get("at") or "") > last_at]
        if stale_golden:
            suggestions.append(f"上次黄金题回归之后又有 {len(stale_golden)} 次生效或配置改动没有回归：先跑一次 golden_run 再做别的修订。")
    if golden:
        last = golden[-1]
        na = last.get("no_answer") or {}
        if na.get("cases") and na.get("blocked", 0) < na["cases"]:
            suggestions.append(f"库外题只拦住 {na['blocked']}/{na['cases']} 道：没拦住的说明检索会给库里没有的问题硬凑结果，看 no_answer_detail 决定是否调低置信阈值。")
        broken = (last.get("flips") or {}).get("broken") or 0
        if broken:
            suggestions.append(f"最近一次黄金题运行有 {broken} 道题由对变错（见控制台「检索质量」逐题翻转）：逐题看原因，"
                               "确认是检索退化再回退最近的索引、参数或元认知改动；题少时总分在 95% 区间内的波动不算退化。")
        elif len(golden) >= 2 and (last.get("mrr") or 0) < (golden[-2].get("mrr") or 0) and "flips" not in last:
            suggestions.append("黄金题集 MRR 比上次下降：先查最近的索引、参数或元认知改动，再继续改。")
    regress = [r for r in _read_jsonl(REGRESSION_CANDIDATES_PATH, 200) if str(r.get("at", "")) >= since.isoformat()]
    if regress:
        suggestions.append(f"近 {days} 天撤销过 {len(regress)} 次生效（见 regression_candidates）：每一次撤销都说明有一类错误漏过了门禁。"
                           "请为每条想一道能暴露这类错误的检索问题，用 kb_propose 的 config_changes（golden_upsert）加入黄金题；不要原样照抄撤销的内容。")
    phase = _observation_phase(conn)
    if use["totals"]["coverage"] is not None and use["totals"]["coverage"] < 0.2:
        cov = round(use["totals"]["coverage"] * 100)
        if phase["stage"] == "cold_start":
            suggestions.append(f"窗口内只有 {cov}% 的文档被用到，这在冷启动期完全正常（幂律长尾：月均用 1 次的核心文档 30 天零命中的概率也有 37%）。"
                               f"当前处于观察期（上线 {phase['days']} 天、累计 Agent 检索 {phase['searches']} 次，需满 90 天且 ≥150 次）："
                               "只采集零结果与换词重查日志，严禁按零命中删除、合并或归档。")
        elif phase["stage"] == "draft_only":
            suggestions.append(f"窗口内只有 {cov}% 的文档被用到。当前只允许清理长期未完善、未被用到的草稿；正式文档在满 180 天且累计检索 ≥300 次前不按访问量淘汰。")
        else:
            suggestions.append(f"窗口内只有 {cov}% 的文档被用到。已满观察期，可对零命中文档做五信号分诊（失败日志对齐、口语探针、孤儿邻近、真相源碰撞、保险价值），"
                               "确诊“检索不到”的补别名/入口/黄金题，确诊冗余过时的才合并或归档；应急手册、决策记录、核心原理永久豁免。")
    sig = _meta_signals(Path(_primary(load_config())["path"]).expanduser(), since.isoformat())
    if sig["tool_defects"]:
        suggestions.insert(0, f"{len(sig['tool_defects'])} 条工具缺陷还没修（{'、'.join(str(n['id']) for n in sig['tool_defects'][:6])}）："
                              "按 evidence 复现后直接改代码并加测试，不需要等用户纠正，也不要改说明书去绕开；修好后引用 note:<id> 关闭。")
    open_notes = [n for n in sig["notes"] if not n["resolved"] and not is_tool_defect(n)]
    if open_notes:
        corr = sum(1 for n in open_notes if n["kind"] == "correction")
        ripe = [r for r, w in sig["open_by_rule"].items() if w >= 2]
        marked = sum(1 for n in open_notes if n.get("source") == "user_marker")
        gate = ((load_config().get("write") or {}).get("evidence_gate") or {})
        suggestions.append(f"有 {len(open_notes)} 条未处理的元认知信号（其中用户纠正 {corr} 条、用户显式标记 {marked} 条）。"
                           "收窄、合并、停用：同一条目累计 ≥2 分即可提（用户显式标记与用户纠正记 2 分，生效后被大幅改写记 1 分，AI 自检只记 0.5 分）"
                           + (f"，已够分的条目：{'、'.join(ripe[:6])}" if ripe else "，目前还没有条目够分，继续积累")
                           + f"。新增条目门槛更高：独立证据（同一宿主同一天只算一次）合计 ≥{gate.get('add_min_score', 3):g} 分且跨 ≥{gate.get('add_min_days', 2)} 天，"
                             f"或跨 2 个宿主 ≥{gate.get('cross_host_min_score', 2):g} 分，不够会被直接拒绝；补丁的 sources 写 note:<id> 关闭对应信号。")
        dg: dict[str, int] = {}
        for n in open_notes:
            dg[n.get("diagnosis") or "unspecified"] = dg.get(n.get("diagnosis") or "unspecified", 0) + 1
        if dg.get("not_followed"):
            suggestions.append(f"{dg['not_followed']} 条信号的诊断是“规则对但没照做”：不要为它们加新规则。把对应规则挪到动作发生的地方"
                               "（钩子点名要读的文档、工具返回值里的一句提醒、能机械判定的代码检查），或收窄成更可执行的一句。")
        if dg.get("rule_wrong"):
            suggestions.append(f"{dg['rule_wrong']} 条信号的诊断是“规则有错或过时”：优先处理。过时的规则会被照做并压过眼前的事实，提 NARROW 补适用前提，或直接 DEPRECATE。")
        if dg.get("unspecified", 0) > len(open_notes) / 2:
            suggestions.append("多数未处理信号没有诊断。归并时先给每条判一下：规则对但没照做 / 规则有错 / 没有规则 / 不是规则的问题——四种的下一步完全不同，"
                               "以后记信号时带上 kb_note 的 diagnosis。")
    if sig.get("post_edits"):
        pe = sig["post_edits"]
        suggestions.append(f"近 {days} 天有 {len(pe)} 处自动生效的内容在 24 小时内被改写 ≥30%（{'、'.join(p['file'].split('/')[-1] for p in pe[:4])}）："
                           "逐条看改了什么——是“值不值得写 / 融合还是新建 / 写到哪”判断错了，就用 kb_note（kind=conflict，rules 填条目编号）记下；只是措辞润色则忽略。")
    rej = [a for a in sig["archive"] if a["outcome"] == "rejected"]
    if rej:
        suggestions.append(f"提案档案里近 {days} 天被你拒绝 {len(rej)} 条：拒绝理由是最直接的“不想要什么”，反复出现的理由提炼成说明书第二节的反例。")
    no_exp = [a for a in sig["archive"] if not a["has_explain"]]
    if sig["archive"] and len(no_exp) / len(sig["archive"]) > 0.5:
        suggestions.append(f"已决提案里 {len(no_exp)}/{len(sig['archive'])} 条没有采纳前讲解：普通提案也建议写，便于事后复盘为什么采纳。")
    cases = _read_replay_cases(Path(_primary(load_config())["path"]).expanduser())
    cased = {c.get("note_id") for c in cases if c.get("note_id")}
    replay_todo = [n for n in sig["notes"] if n["kind"] == "correction" and n["id"] not in cased]
    if replay_todo:
        suggestions.append(f"{len(replay_todo)} 条用户纠正还没有起源案例：从当时会话找出用户原话，用 replay_case_add 存成回放案例"
                           "（附一条能机器判定的检查）。以后修订这些条目时，用 meta-replay.py 做“无补丁 / 有补丁”各 3 次对照，"
                           "原来的失败消失且没有新弄坏别的才算通过——这比黄金题集更能说明元认知判断有没有变好（黄金题只测检索）。")
    try:
        ledger = rule_ledger(max(int(days), 90))
    except Exception as quiet_exc:
        _note_quiet("knowledge_plane.meta_review", quiet_exc)
        ledger = {"items": [], "counts": {}, "workarounds": []}
    for k in ("retire_candidates", "budget"):
        ledger.setdefault(k, [] if k == "retire_candidates" else {"limit": None, "live": {}, "full": []})
    if ledger["retire_candidates"]:
        suggestions.append(f"回放显示 {len(ledger['retire_candidates'])} 条规则去掉后也不再出错（{'、'.join(ledger['retire_candidates'][:6])}）："
                           "当前模型下可能已经不需要。把回放补到 5 次，仍然零复发就提 DEPRECATE；涉及数据安全和事实底线的条目不按这条退役。")
    if ledger["budget"]["full"]:
        suggestions.append(f"元认知文档条目已到上限（{ledger['budget']['limit']} 条）：{'、'.join(ledger['budget']['full'])}。"
                           "再新增必须同批合并或停用一条；先看长期没有信号、已由工具层承担、或回放不再复现的条目。")
    try:
        paired = paired_summary(max(int(days), PAIRED_WINDOW_DAYS))
    except Exception as quiet_exc:  # noqa: BLE001  汇总算不出来不影响复盘
        _note_quiet("knowledge_plane.meta_review", quiet_exc)
        paired = {"window_days": PAIRED_WINDOW_DAYS, "cases": 0, "counts": {}, "items": [], "negative_flips": [], "suspect_docs": []}
    if paired["negative_flips"]:
        shaky = [f["case"] for f in paired["negative_flips"] if not f["stable"]]
        names = "、".join(str(d["path"]).split("/")[-1] for d in paired["suspect_docs"][:4]) or "带知识库时没有读任何文档"
        suggestions.append(f"任务级配对回放里有 {len(paired['negative_flips'])} 个任务“不带知识库能做对、带了反而做错”"
                           f"（{'、'.join(f['case'] for f in paired['negative_flips'][:6])}）。嫌疑文档（做错的那几次读过的）：{names}，"
                           "完整清单见 paired_replay.suspect_docs。这只是提示，不要据此自动改文档："
                           + (f"其中 {'、'.join(shaky[:4])} 两边结果还不稳定，先重跑确认；" if shaky else "")
                           + "逐篇看是过期、互相矛盾，还是高度相关但不含答案，确诊后再按条修订或用融合提案改。")
    try:
        stale = stale_refs()["stale"]
    except Exception as quiet_exc:
        _note_quiet("knowledge_plane.meta_review", quiet_exc)
        stale = []
    if stale:
        suggestions.append(f"规则文件里有 {len(stale)} 处指路已经失效（{'、'.join(x['ref'] for x in stale[:4])}）：过时的指路比没有更糟，会被照着做。用 NARROW 改掉或删掉。")
    unverified = [{"doc": k, **{f: v.get(f) for f in ("missing", "unknown", "missing_ids", "at")}} for k, v in _source_checks().items() if v.get("missing")]
    if unverified:
        suggestions.append(f"{len(unverified)} 篇调研里有查不到的出处（见 source_checks）：引用它们的结论按未核实对待，不要据此新增规则。")
    if ledger["counts"].get("unlabeled"):
        suggestions.append(f"规则台账里有 {ledger['counts']['unlabeled']} 条元认知条目还没标类别：用 ledger_label 标成 domain_invariant（你的私有约定）"
                           "或 model_workaround（弥补模型短板），换主力模型时只对后者做成组关闭回放。")
    if not suggestions:
        suggestions.append("信号不足以支持修订元认知：保持现状，继续积累（单源不升格）。")
    return {
        "signals": {"notes_open": open_notes[:30], "notes_resolved": sum(1 for n in sig["notes"] if n["resolved"]),
                    "post_edits": sig.get("post_edits") or [],
                    "open_by_rule": sig["open_by_rule"], "archive": sig["archive"][-30:],
                    "archive_counts": {"accepted": sum(1 for a in sig["archive"] if a["outcome"] == "accepted"), "rejected": len(rej)}},
        "plane": PLANE, "window_days": days, "since": since.isoformat(),
        "meta_docs": metas,
        "sediment": {"proposals": len(proposals), "accepted": len(accepts), "rejected": len(rejects),
                     "reject_reasons": [r.get("reason") for r in rejects if r.get("reason")][:20],
                     "guide_read_before_propose": guide_compliance},
        "promotion_candidates": promo[:20],
        "correction_candidates": [{k: c.get(k) for k in ("at", "host", "check_id", "text", "match", "times")} for c in cand[-15:]],
        "reading": {"agent_searches": len(searches), "zero_hit_queries": sorted(({"query": q, "count": n} for q, n in zero.items()), key=lambda x: -x["count"])[:15],
                    "low_confidence_queries": [{"query": q, "vector_top": v} for q, v in list(low_conf.items())[:15]],
                    "repair_requeries": repairs[:15], "golden_stale_changes": len(stale_golden),
                    "hot_docs": [{"mount": x["mount"], "path": x["path"], "score": x["score"]} for x in usage(days=days, limit=5)["items"]],
                    "coverage": use["totals"]["coverage"], "cold_docs": use["totals"]["indexed_docs"] - use["totals"]["used_docs"]},
        "hook": {"probes": len(probes), "missed_trigger_queries": [q for q in missed if q][:15], "noisy_probes": len(noisy),
                 "noisy_breakdown": {k: len(v) for k, v in noisy_split.items()}, "trigger_counts": trigger_counts,
                 "freeze_min_triggers": FREEZE_MIN_TRIGGERS},
        "observation": phase,
        "golden_trend": trend,
        "suggestions": suggestions,
        "regression_candidates": regress[-10:],
        "ledger": {"counts": ledger["counts"], "workarounds": ledger["workarounds"],
                   "top_harmful": [r for r in ledger["items"] if r["harmful"]][:8],
                   "retire_candidates": ledger["retire_candidates"], "budget": ledger["budget"]},
        "stale_refs": stale, "source_checks": unverified,
        "replay": {"cases": len(cases), "corrections_without_case": [n["id"] for n in replay_todo][:20]},
        "paired_replay": paired,
        "doc_usage": _gov_signals(days),
        "zero_triage": _gov_zero_triage(days),
        "roles": rl,
        "missing_roles": rl.get("missing") or [],
        "evidence_docs": [{"kb_id": e["kb_id"], "topic": e["topic"]} for e in rl.get("evidence_docs") or []],
        "how_to_revise": ("据此修订元认知时：先 kb_read 目标文档"
                          + (f"和《{rl['anti_regression']['title']}》（{rl['anti_regression'].get('kb_id') or rl['anti_regression']['path']}），"
                             if rl.get("anti_regression") else "（主库里还没有防退化通则，见 missing_roles），")
                          + 
                          "信号攒够门槛时系统会自动复盘（lib/kb_auto_reflect.py）：自动起草按条补丁、交另一家模型互审、过机械闸门后直接生效，人只保留撤销；"
                          "你在对话里按用户要求复盘时同样直接用 kb_propose 提，不需要等人审，也可以改为让系统立即跑一次（kb-auto-reflect.py run --force，同一套起草、异家族互审、闸门）；"
                          "有起源案例的条目再用 meta-replay.py 做“无补丁 / 有补丁”各 3 次对照；"
                          "并按议题读 evidence_docs 里对应的调研依据（每项带 topic）；"
                          "已编号的元认知文档（[g-..]/[r-..]）只能用 kb_propose 的 ops 按条修订（ADD/NARROW/MERGE/DEPRECATE，每批 ≤3 条；新增要过证据闸门，条目到上限后进一条必须退一条），body 写修订理由，target_kb_id 填目标 kb_id，sources 写明依据的信号；只基于单一信号的修改标为候选、不升格；"
                          "不放宽已有门禁；改完重跑黄金题集，命中率不得下降。"
                          + "".join(f"《{d['title']}》属于 {d['mount']}，按该库自己的流程修订。" for d in rl.get("meta_docs") or [] if d.get("revise") == "own_process")),
    }


def inbox_autoapply(host: str = "auto") -> dict:
    """把 inbox 里的提案自动生效（新建进 wiki/，或融合修订目标文档）。被安全拦截的留在 inbox 并记原因。"""
    background = host in ("auto", "schedule")  # 检索、轮询顺带来的：别人正在写就让它做完，不排队
    try:
        with _write_lock(0 if background else None):
            res = _inbox_autoapply(host)
    except WriteBusy as error:
        res = {"ok": True, "applied": [], "blocked": [], "skipped": str(error)}
    if background and res.get("ok") and res.get("skipped") != "auto_accept_off":
        _auto_reflect_tick(host)  # 检索前的新鲜度检查、控制台轮询、每晚刷新：顺带看一眼要不要自动复盘
        _revision_watch_tick(host)
    if host == "schedule":
        _golden_nightly()  # 与“自动生效”开没开无关
    return res


def _golden_nightly() -> dict | None:
    """每晚回归一次。提案生效时会自动回归，但在控制台改权重、归档原文、改文档都不会：2026-12-20 改了三个排序权重，两天没人重测。"""
    last = _parse_at((_read_jsonl(GOLDEN_RESULTS_PATH, 1) or [{}])[-1].get("at"))
    if last and time.time() - last.timestamp() < 20 * 3600:
        return None
    return _golden_after("auto:每晚回归")


def _inbox_autoapply(host: str) -> dict:
    cfg = load_config()
    w = cfg.get("write") or {}
    if not w.get("auto_accept", True):
        return {"ok": True, "applied": [], "skipped": "auto_accept_off"}
    m = _primary(cfg)
    root = Path(m["path"]).expanduser()
    try:
        state = _review_state(for_update=True)  # 里面有“已撤销，不再自动生效”的名单：读不出来就整轮不跑
    except _state_json.StateUnreadable as error:
        return {"ok": False, "applied": [], "error": str(error)}
    applied, blocked = [], []
    for it in _inbox_items(cfg):
        rel = it["path"]
        st = state.get(rel) or {}
        if st.get("held") or (st.get("deferred_until") and str(st["deferred_until"]) >= _ep_time.today().isoformat()):
            continue
        mtime = (root / rel).stat().st_mtime if (root / rel).exists() else 0
        if st.get("auto_error") and st.get("auto_error_mtime") == mtime:
            continue  # 上次被拦且文件没改过，不重复尝试
        if (it.get("frontmatter") or {}).get("kind") == "config" and _human_gate(cfg):
            continue  # 开着人工闸门时，配置类提案只能人工采纳
        try:
            res = review_accept(rel, host=host)
        except ValueError as error:
            res = {"ok": False, "error": str(error)}
        if res.get("ok"):
            applied.append({"path": rel, "target": res.get("target"), "mode": res.get("mode", "new"), "commit": res.get("commit")})
        else:
            reason = res.get("error") or "unknown"
            if res.get("log"):
                reason += "：" + res["log"].strip().splitlines()[-1][:300]
            if _git_busy(res.get("log") or ""):
                blocked.append({"path": rel, "reason": "git_busy", "retry": True})  # 一时占用，不记成被拦，下轮再试
                continue
            state = _review_state(for_update=True)
            state[rel] = {"auto_error": reason, "auto_error_mtime": mtime}
            _state_json.write(REVIEW_STATE_PATH, state)
            blocked.append({"path": rel, "reason": reason})
    if applied or blocked:
        audit("write", "auto_apply", host=host, applied=applied, blocked=blocked)
    return {"ok": True, "applied": applied, "blocked": blocked}


def _ar():
    """自动复盘（lib/kb_auto_reflect.py）：懒加载，加载失败时知识平面照常工作。"""
    try:
        from . import kb_auto_reflect as ar
    except ImportError:
        try:
            import kb_auto_reflect as ar  # type: ignore
        except ImportError:
            return None
    return ar


def _auto_reflect_tick(trigger: str) -> dict | None:
    ar = _ar()
    if not ar:
        return None
    try:
        result = ar.maybe_trigger(sys.modules[__name__], trigger=trigger)
        _fire("kb_auto_reflect")
        return result
    except Exception as error:  # noqa: BLE001  检查失败不能挡住检索或自动生效
        audit("write", "auto_reflect_check_error", host=trigger, error=f"{type(error).__name__}:{str(error)[:200]}")
        return None


def _rev():
    """修订血缘（lib/revision_lineage.py）：懒加载，加载失败时知识平面照常工作。"""
    try:
        from . import revision_lineage as rv
    except ImportError:
        try:
            import revision_lineage as rv  # type: ignore
        except ImportError:
            return None
    return rv


def _rev_watch():
    try:
        from . import revision_watch as rw
    except ImportError:
        try:
            import revision_watch as rw  # type: ignore
        except ImportError:
            return None
    return rw


def _rev_after_undo(commits: list, host: str) -> None:
    rv = _rev()
    if not rv:
        return
    try:
        rv.on_undone(sys.modules[__name__], list(commits), host=host)
    except Exception as error:  # noqa: BLE001  撤销已经成功，血缘处理失败只记一笔
        audit("write", "revision_lineage_error", host=host, commits=list(commits)[:5], error=str(error)[:300])


def _revision_watch_tick(trigger: str) -> dict | None:
    rw = _rev_watch()
    if not rw:
        return None
    try:
        return rw.maybe_tick(sys.modules[__name__])
    except Exception as error:  # noqa: BLE001  巡检失败不能挡住检索或自动生效
        audit("write", "revision_watch_error", host=trigger, error=f"{type(error).__name__}:{str(error)[:200]}")
        return None


def auto_reflect_status() -> dict:
    """自动复盘的状态与最近记录（控制台「飞轮与元认知」用）。只读。"""
    ar = _ar()
    if not ar:
        return {"enabled": False, "next": {"state": "unavailable", "text": "自动复盘模块不可用"}, "runs": []}
    return ar.status_summary(sys.modules[__name__])


def auto_reflect_run(dry_run: bool = True, force: bool = False, trigger: str = "manual") -> dict:
    """手动跑一次自动复盘（默认 dry-run：只起草与互审、不写入）。正式运行用 dry_run=false。"""
    ar = _ar()
    if not ar:
        return {"ok": False, "error": "auto_reflect_unavailable"}
    return ar.run(sys.modules[__name__], trigger=trigger, dry_run=bool(dry_run), force=bool(force))


def _gov_zero_triage(days: int) -> dict | None:
    """I6：零结果分流（缺别名 / 缺内容 / 软零结果），复盘里随 reading 一起看。只读，开关 governance.reports_enabled。"""
    gov = _gov()
    try:
        if gov and gov.gcfg(sys.modules[__name__])["reports_enabled"]:
            _fire("kb_reports")
            z = gov.zero_triage(sys.modules[__name__], days=int(days))
            return {"counts": z["counts"], **{k: z[k][:10] for k in ("missing_alias", "missing_content", "soft_zero")}}
    except Exception as error:
        return {"error": str(error)[:200]}
    return None


def governance(what: str = "summary", **kw) -> dict:
    """治理层统一入口：merge_ledger / merge_undo / review_ack / dependencies / drift / zero_triage / signals / cadence / contradictions / method_quality / full_report。"""
    gov = _gov()
    if not gov:
        return {"ok": False, "error": "governance_unavailable"}
    return gov.dispatch(sys.modules[__name__], what, **kw)


ACTIONS = {
    "governance": governance,
    "inbox_autoapply": inbox_autoapply,
    "verify_sources": verify_sources, "stale_refs": stale_refs,
    "meta_note": meta_note,
    "rule_ledger": rule_ledger,
    "lag_metrics": lag_metrics,
    "friction_summary": friction_summary,
    "auto_reflect_status": auto_reflect_status, "auto_reflect_run": auto_reflect_run,
    "ledger_label": ledger_label,
    "replay_case_add": replay_case_add,
    "sediment_example_add": sediment_example_add, "sediment_examples": sediment_examples,
    "paired_summary": paired_summary,
    "review_pending": review_pending,
    "meta_review": meta_review,
    "hook_probe": hook_probe,
    "usage": usage, "prompt_activity": prompt_activity,
    "qmd_compare": qmd_compare, "reveal": reveal, "schedule_apply": schedule_apply, "vectors_reset": vectors_reset,
    "status": status, "overview": overview, "search": search, "read": read, "browse": browse, "graph": graph, "commit_detail": commit_detail, "doc": doc, "doc_at": doc_at,
    "mount_test": mount_test, "health": health, "index_status": index_status, "index_build": index_build,
    "schedule_status": schedule_status, "quality": quality, "golden_save": golden_save, "golden_delete": golden_delete,
    "golden_run": golden_run, "coverage": coverage, "flywheel": flywheel, "links": links, "review_list": review_list, "review_accept": review_accept,
    "review_reject": review_reject, "review_restore": review_restore, "review_defer": review_defer, "review_undo": review_undo,
    "propose": propose, "logs": logs, "logs_clear": logs_clear, "config_get": config_get, "config_set": config_set,
    "config_reset": config_reset,
}


# --------------------------------------------------------------------------- 起步主库（新用户从零开始）

STARTER_DIR = Path(__file__).resolve().parent.parent / "kb-starter"
STARTER_LANGS = ("zh", "en")
STARTER_EXCLUDE = [".git/**", ".obsidian/**", "node_modules/**", "**/.DS_Store"]


def _starter_files(lang: str) -> list[str]:
    base = STARTER_DIR / lang
    return sorted(str(p.relative_to(base)) for p in base.rglob("*") if p.is_file() and p.name != ".DS_Store")


def _slug_mount_id(name: str, taken: set) -> str:
    base = re.sub(r"[^a-z0-9_-]+", "-", name.lower()).strip("-_")[:30]
    if len(base) < 2 or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{1,40}", base):
        base = "my-kb"
    mid, n = base, 2
    while mid in taken:
        mid, n = f"{base}-{n}", n + 1
    return mid


def init_starter(path: str, lang: str = "zh", mount_id: str | None = None, name: str | None = None,
                 host: str = "console", index: bool = True) -> dict:
    """在指定目录生成起步主库并登记为挂载点。幂等：已有的文件一个不覆盖，只补缺并报告。

    生成：目录骨架（meta/ wiki/ raw/ inbox/）、AGENTS.md、总索引、起步版《沉淀与提炼说明书》与《防退化通则》
    （frontmatter 带 kb_role，角色解析靠它找到这两份）、git init 与一次提交；配置里登记挂载点（已有主库时登记为参考库），
    回归题集为空时补起步样例题，最后建一次索引。
    """
    if lang not in STARTER_LANGS:
        return {"ok": False, "error": f"bad_lang:{lang}（只支持 {' / '.join(STARTER_LANGS)}）"}
    if not str(path or "").strip():
        return {"ok": False, "error": "path_required:请给出主库目录"}
    if not (STARTER_DIR / lang).is_dir():
        return {"ok": False, "error": f"starter_missing:找不到起步模板 {STARTER_DIR / lang}"}
    target = Path(str(path)).expanduser().resolve()
    if target == STATE_ROOT.resolve() or STATE_ROOT.resolve() in target.parents:
        return {"ok": False, "error": "path_inside_state_root:主库不能放在 EP 状态目录里"}
    if target.exists() and not target.is_dir():
        return {"ok": False, "error": f"not_a_directory:{target}"}
    target.mkdir(parents=True, exist_ok=True)
    created, skipped = [], []
    for rel in _starter_files(lang):
        dst = target / rel
        if dst.exists():
            skipped.append(rel)
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(STARTER_DIR / lang / rel, dst)
        created.append(rel)
    git_note = ""
    if not (target / ".git").exists():
        res = _git(str(target), "init", "-q")
        git_note = "git init" if res.returncode == 0 else f"git init 失败：{res.stderr.strip()[:200]}"
    commit = ""
    if created and (target / ".git").exists():
        ident = {}
        if not _git(str(target), "config", "user.name").stdout.strip():
            ident = {"GIT_AUTHOR_NAME": "EP", "GIT_AUTHOR_EMAIL": "ep@localhost", "GIT_COMMITTER_NAME": "EP", "GIT_COMMITTER_EMAIL": "ep@localhost"}
        _git(str(target), "add", "--", *created)
        res = _git(str(target), "commit", "-q", "-m", "kb(init): starter skeleton (curation guide, anti-regression rules)",
                   "--", *created, env_extra={**ident, CONTROL_UNLOCK_ENV: "1"})
        commit = _git(str(target), "rev-parse", "--short", "HEAD").stdout.strip() if res.returncode == 0 else ""
        if res.returncode != 0:
            git_note = (git_note + "；" if git_note else "") + f"提交失败：{(res.stdout + res.stderr).strip()[:200]}"
    cfg = load_config()
    existing = next((m for m in cfg.get("mounts") or [] if Path(str(m.get("path") or "")).expanduser().resolve() == target), None)
    config_changed = False
    if existing:
        mid = existing["id"]
    else:
        taken = {m.get("id") for m in cfg.get("mounts") or []}
        mid = mount_id or _slug_mount_id(target.name, taken)
        if mid in taken:
            return {"ok": False, "error": f"mount_id_taken:{mid}", "created": created, "skipped": skipped}
        has_primary = any(m.get("role") == "primary" for m in cfg.get("mounts") or [])
        guide_rel = next((r for r in _starter_files(lang) if r.startswith("meta/") and "kb_role: guide" in (STARTER_DIR / lang / r).read_text(encoding="utf-8", errors="ignore")[:600]), "")
        mount = {"id": mid, "name": name or target.name, "path": str(target), "role": "reference" if has_primary else "primary",
                 "enabled": True, "include": ["**/*.md"], "exclude": list(STARTER_EXCLUDE), "readonly_dirs": [], "health_cmd": "",
                 "rules_docs": [r for r in ("AGENTS.md", guide_rel) if r], "skill": "", "native_search": "",
                 "write_mode": "inbox_review", "triggers": [], "write_note": ""}
        res = config_set({"mounts": list(cfg.get("mounts") or []) + [mount]}, host=host)
        if not res.get("ok"):
            return {"ok": False, "error": "config_invalid:" + "；".join(res.get("errors") or []), "created": created, "skipped": skipped}
        config_changed = True
    golden_added = 0
    if not _golden(for_update=True):
        try:
            cases = json.loads((STARTER_DIR / "golden-starter.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cases = []
        for c in cases:
            if c.get("lang") != lang or not all((target / e).is_file() for e in c.get("expect") or []):
                continue
            golden_save(c["query"], [{"mount": mid, "path": e} for e in c["expect"]], note=c.get("note") or "",
                        split=c.get("split") or "dev", stratum=c.get("stratum") or "")
            golden_added += 1
    _kb_roles.clear_cache()
    idx = None
    if index:
        try:
            idx = index_build(mid)
        except Exception as error:  # 索引失败不影响建库：下次检索会自动刷新
            idx = {"error": str(error)}
    audit("config", "init_starter", host=host, mount=mid, path=str(target), lang=lang, created=len(created), skipped=len(skipped))
    rl = roles()
    return {"ok": True, "path": str(target), "mount": mid, "lang": lang, "created": created, "skipped": skipped,
            "git": git_note or "已是 Git 仓库", "commit": commit or None, "config_changed": config_changed,
            "golden_added": golden_added, "index": idx, "missing_roles": rl.get("missing") or [],
            "next": ["在任意 AI 对话里说“把这个沉淀进知识库”，AI 会先读说明书再用 kb_propose 写入（自动生效、可撤销）。",
                     "控制台「知识库」页可以浏览、搜索、撤销；「飞轮与元认知」页看摩擦信号与自动复盘。",
                     "想挂更多已有的 Markdown 库，在控制台「知识库 → 设置」里添加参考库。"]}


ACTIONS.update({"roles": lambda: roles(), "onboarding": onboarding, "init_starter": init_starter})

NO_MOUNT_HINT = "还没有挂载任何知识库。运行 `ep kb-init <目录>` 生成起步主库，或在控制台「知识库 → 设置」里添加挂载点。"


def dispatch(action: str, args: dict | None = None) -> dict:
    fn = ACTIONS.get(action)
    if not fn:
        return {"ok": False, "error": f"unknown_action:{action}"}
    try:
        return fn(**(args or {}))
    except TypeError as error:
        return {"ok": False, "error": f"bad_arguments:{error}"}
    except ValueError as error:
        if str(error) == "no_mount_configured":  # 空库：给出起步指引，而不是一个让人看不懂的错误
            return {"ok": False, "error": "no_mount_configured", "empty": True, "hint": NO_MOUNT_HINT}
        return {"ok": False, "error": str(error)}


if __name__ == "__main__":
    import sys
    action = sys.argv[1] if len(sys.argv) > 1 else "status"
    payload = json.loads(sys.argv[2]) if len(sys.argv) > 2 else {}
    print(json.dumps(dispatch(action, payload), ensure_ascii=False, default=str))
