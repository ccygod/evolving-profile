"""机制级登记（EP 7.0 J14）与规则/机制日落（J12）。

登记表 config/mechanism-registry.json 逐个记录"替模型做判断或限制它怎么做"的机制：位置、做什么、补哪个模型短板、
关掉它的开关、哪些能力档默认开、起源、上次复验与到期日。本模块只读登记表与源码：

- check()：找三类问题——代码里有开关但没登记 / 登记了但开关不存在 / 已过到期日未复验；另报位置失效与无开关提示。
- export_delivery_mechanisms()：输出 recall-policy.json delivery.mechanisms 同形状的字典（原有 4 项逐字兼容）。
- sunset_report()：model_workaround 类机制 review_days（默认 90）天未续验 -> 休眠建议；auto_dormant 默认关，只出清单。
  auto_dormant 打开时只对 class=crutch（拐杖）真正转休眠；wall（承重墙）与 fuse（保险丝）豁免，仍只列在清单里。
- check() 另校验三分类：每项必须有 class（wall/fuse/crutch），wall 必须写 class_why（为什么是硬边界）。
  续验依据是分档对照结果（evaluate_renewal 吃 model_tiers.passive_stats 的"同一模型在不同投递档下"的事后信号）。

验证状态与休眠状态写 <状态根>/mechanisms/（verification.json、dormant.json），不改登记表本身。
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import re
from pathlib import Path
from typing import Any

REGISTRY_PATH = Path(__file__).resolve().parents[2] / "config" / "mechanism-registry.json"
REPO_ROOT = REGISTRY_PATH.parents[1]
KINDS = ("model_workaround", "safety_invariant", "resource_limit", "data_contract", "product_feature")
SWITCH_TYPES = ("env", "config", "code", "none")
TIERS = ("strong", "medium", "weak")
PROBLEM_KINDS = ("unregistered_switch", "missing_switch", "expired", "location_stale", "class_invalid")
CLASSES = ("wall", "fuse", "crutch")  # 三分类，定义见 lib/mechanism_class.py
_ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]{3,}$")


def load_registry(path: Path | str | None = None) -> dict:
    return json.loads(Path(path or REGISTRY_PATH).read_text(encoding="utf-8"))


def state_dir(root: Path | str | None = None) -> Path:
    base = Path(root) if root else Path(os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or Path.home() / ".evolving-profile")
    return base / "mechanisms"


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def _today(today=None) -> _dt.date:
    if isinstance(today, _dt.datetime):
        return today.date()
    if isinstance(today, _dt.date):
        return today
    if today:
        return _dt.date.fromisoformat(str(today)[:10])
    return _dt.date.today()


# ---------------------------------------------------------------- 状态（复验与休眠）

def verification_state(root=None) -> dict:
    return _read_json(state_dir(root) / "verification.json", {}) or {}


def dormant_state(root=None) -> dict:
    return _read_json(state_dir(root) / "dormant.json", {}) or {}


def is_dormant(mechanism_id: str, root=None) -> bool:
    """调用方（读路径/注入路径）可用它判断某机制是否已转休眠；状态文件不存在即未休眠。"""
    return mechanism_id in dormant_state(root)


def effective_verification(mech: dict, state: dict | None = None) -> dict:
    over = (state or {}).get(mech["id"]) or {}
    ver = (over.get("last_verified") or over.get("last_verified_at") or mech.get("last_verified") or mech.get("last_verified_at"))
    return {"last_verified": ver, "last_verified_at": ver,
            "basis": over.get("basis") or mech.get("verified_basis"), "result": over.get("result")}


def review_days(mech: dict, registry: dict) -> int | None:
    if "review_days" in mech:
        return mech["review_days"]
    if mech.get("kind") == "model_workaround":
        return int((registry.get("sunset") or {}).get("review_days", 90))
    return None


def expiry_date(mech: dict, registry: dict, state: dict | None = None) -> _dt.date | None:
    days = review_days(mech, registry)
    ver = effective_verification(mech, state)["last_verified"]
    if days is None or not ver:
        return None
    return _dt.date.fromisoformat(str(ver)[:10]) + _dt.timedelta(days=int(days))


# ---------------------------------------------------------------- 兼容导出

def export_delivery_mechanisms(registry: dict | None = None) -> dict:
    """recall-policy.json delivery.mechanisms 同形状：{id: {compensates, kind, switch}}，只含带 legacy_delivery 的 4 项。"""
    registry = registry or load_registry()
    return {m["id"]: dict(m["legacy_delivery"]) for m in registry["mechanisms"] if m.get("legacy_delivery")}


def status_of(mech: dict, registry: dict, *, root=None, today=None, state: dict | None = None) -> str:
    """统一状态名（与规则日落一致）：active / dormant_suggested / dormant。"""
    if mech["id"] in dormant_state(root):
        return "dormant"
    exp = expiry_date(mech, registry, state if state is not None else verification_state(root))
    return "dormant_suggested" if mech.get("kind") == "model_workaround" and exp and exp < _today(today) else "active"


def export_utility_mechanisms(registry: dict | None = None) -> list[dict]:
    """config/utility.json mechanisms 段同形状的列表（只含带 legacy_utility 的项，保持原顺序）。"""
    registry = registry or load_registry()
    return [dict(m["legacy_utility"]) for m in registry["mechanisms"] if m.get("legacy_utility")]


def list_rows(registry: dict | None = None, *, root=None, today=None) -> list[dict]:
    registry = registry or load_registry()
    state = verification_state(root)
    dormant = dormant_state(root)
    try:
        from .mechanism_retire import load as _retired
        retired = _retired()
    except Exception:  # noqa: BLE001
        retired = {}
    rows = []
    for m in registry["mechanisms"]:
        exp = expiry_date(m, registry, state)
        rows.append({"id": m["id"], "name": m["name"], "kind": m["kind"], "class": m.get("class"), "judgement": m.get("judgement"),
                     "switch": (m.get("switch") or {}).get("type"), "switch_key": (m.get("switch") or {}).get("key") or (m.get("switch") or {}).get("marker"),
                     "default_on_tiers": m.get("default_on_tiers", []), "last_verified": effective_verification(m, state)["last_verified"],
                     "expires": exp.isoformat() if exp else None, "expires_at": exp.isoformat() if exp else None,
                     "last_verified_at": effective_verification(m, state)["last_verified"],
                     "status": status_of(m, registry, root=root, today=today, state=state),
                     "expired": bool(exp and exp < _today(today)), "dormant": m["id"] in dormant, "retired_on_strong": m["id"] in retired,
                     "files": [loc["file"] for loc in m.get("locations", [])]})
    return rows


# ---------------------------------------------------------------- check

def _iter_files(repo: Path, scan: dict):
    for root in scan.get("roots", []):
        base = repo / root
        if not base.is_dir():
            continue
        for path in base.rglob("*.py"):
            rel = path.relative_to(repo)
            if any(rel.match(g) or Path(str(rel)).match(g.replace("**/", "")) for g in scan.get("exclude_globs", [])):
                continue
            yield path


class _Source:
    def __init__(self, repo: Path, scan: dict):
        self.repo, self.scan = repo, scan
        self._text: dict[Path, str] = {}

    def text(self, path: Path) -> str:
        if path not in self._text:
            try:
                self._text[path] = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                self._text[path] = ""
        return self._text[path]

    def files(self):
        return list(_iter_files(self.repo, self.scan))

    def contains_anywhere(self, needle: str) -> bool:
        return any(needle in self.text(p) for p in self.files())


def scan_switches(repo: Path, registry: dict) -> dict[str, list[str]]:
    """代码里'名字像开关'且不属于基础设施的环境变量 -> 出现的文件。"""
    scan = registry["scan"]
    key_re = re.compile(scan["key_regex"])
    suffix = re.compile(scan["switch_suffix"])
    infra = [re.compile(i["pattern"]) for i in [*scan.get("infra_patterns", []), *scan.get("config_key_ignore", [])]]
    src = _Source(repo, scan)
    found: dict[str, list[str]] = {}
    for path in src.files():
        for key in set(key_re.findall(src.text(path))):
            if suffix.search(key) and not any(p.search(key) for p in infra):
                found.setdefault(key, []).append(str(path.relative_to(repo)))
    return found


def family_prefixes(registry: dict) -> set[str]:
    """前缀型环境变量（如 EP_PREF_<名>、EP_UTILITY_*）：按家族登记一次，前缀下的键都算已登记。"""
    return {m["switch"]["family_prefix"] for m in registry["mechanisms"] if (m.get("switch") or {}).get("family_prefix")}


def registered_keys(registry: dict) -> set[str]:
    keys = set()
    for m in registry["mechanisms"]:
        sw = m.get("switch") or {}
        # related 是相关但独立的键（复审 A2）：它们仍是代码里真实存在的开关，要算已登记，但不当作本开关的同义名
        for value in [sw.get("key"), *(sw.get("aliases") or []), *(sw.get("related") or [])]:
            if value and _ENV_NAME.match(str(value)):
                keys.add(str(value))
        for loc in m.get("locations", []):
            if _ENV_NAME.match(str(loc.get("symbol", ""))):
                keys.add(loc["symbol"])
    return keys


def _dotted(obj: Any, path: str) -> bool:
    for part in path.split("."):
        if not isinstance(obj, dict) or part not in obj:
            return False
        obj = obj[part]
    return True


def _switch_exists(m: dict, repo: Path, src: _Source) -> tuple[bool, str]:
    sw = m.get("switch") or {}
    typ = sw.get("type")
    if typ == "none":
        return True, "none"
    if typ == "env":
        key = sw.get("key", "")
        return (bool(key) and src.contains_anywhere(key)), f"环境变量 {key} 在代码里找不到"
    if typ == "config":
        file = repo / sw.get("file", "")
        key = sw.get("key", "")
        if file.suffix == ".json":
            data = _read_json(file, None)
            return (isinstance(data, dict) and _dotted(data, key)), f"{sw.get('file')} 里没有配置键 {key}"
        marker = sw.get("marker") or key
        return (file.is_file() and marker in src.text(file)), f"{sw.get('file')} 里找不到标记 {marker}"
    if typ == "code":
        file = repo / sw.get("file", "")
        marker = sw.get("marker", "")
        return (file.is_file() and bool(marker) and marker in src.text(file)), f"{sw.get('file')} 里找不到标记 {marker}"
    return False, f"未知开关类型 {typ}"


def check(registry: dict | None = None, *, repo: Path | str | None = None, root=None, today=None) -> dict:
    """返回 {problems:{三类+位置失效}, info:{no_switch,...}, counts}。problems 非空表示登记表与代码对不上。"""
    registry = registry or load_registry()
    repo = Path(repo) if repo else REPO_ROOT
    src = _Source(repo, registry["scan"])
    problems: dict[str, list[dict]] = {k: [] for k in PROBLEM_KINDS}
    info: dict[str, list] = {"no_switch": [], "schema": []}
    seen_ids = set()
    state = verification_state(root)
    for m in registry["mechanisms"]:
        if m["id"] in seen_ids:
            info["schema"].append({"id": m["id"], "issue": "重复的 id"})
        seen_ids.add(m["id"])
        if m.get("kind") not in KINDS or (m.get("switch") or {}).get("type") not in SWITCH_TYPES or not set(m.get("default_on_tiers", [])) <= set(TIERS):
            info["schema"].append({"id": m["id"], "issue": "kind/switch.type/default_on_tiers 取值不合法"})
        for loc in m.get("locations", []):
            path = repo / loc["file"]
            if not path.is_file() or loc.get("symbol", "") not in src.text(path):
                problems["location_stale"].append({"id": m["id"], "file": loc["file"], "symbol": loc.get("symbol")})
        if m.get("class") not in CLASSES:
            problems["class_invalid"].append({"id": m["id"], "issue": "缺少 class 或取值不是 wall/fuse/crutch"})
        elif m["class"] == "wall" and not str(m.get("class_why") or "").strip():
            problems["class_invalid"].append({"id": m["id"], "issue": "wall（承重墙）必须写 class_why：一句话说明为什么是硬边界"})
        ok, why = _switch_exists(m, repo, src)
        if not ok:
            problems["missing_switch"].append({"id": m["id"], "switch": m.get("switch"), "reason": why})
        if (m.get("switch") or {}).get("type") == "none":
            info["no_switch"].append({"id": m["id"], "planned": (m["switch"]).get("planned"), "note": (m["switch"]).get("note")})
        exp = expiry_date(m, registry, state)
        if exp and exp < _today(today):
            problems["expired"].append({"id": m["id"], "expired_on": exp.isoformat(), "last_verified": effective_verification(m, state)["last_verified"]})
    keys = registered_keys(registry)
    prefixes = family_prefixes(registry)
    for key, files in sorted(scan_switches(repo, registry).items()):
        if key not in keys and not any(key.startswith(pre) and key != pre for pre in prefixes):
            problems["unregistered_switch"].append({"key": key, "files": sorted(set(files))[:3]})
    counts = {k: len(v) for k, v in problems.items()}
    return {"problems": problems, "info": info, "counts": counts, "ok": not any(counts.values()), "mechanisms": len(registry["mechanisms"])}


# ---------------------------------------------------------------- J12 日落

def evaluate_renewal(mech: dict, tier_stats: dict, cal_cfg: dict | None = None) -> dict:
    """用分档对照判断一个机制是否值得续：把该机制'开'的档（default_on_tiers）与'关'的档的事后纠正/重问率比较。

    tier_stats：{档: {turns, bad}}（把 model_tiers.passive_stats 各模型同一档汇总）。样本不足 -> insufficient，不下结论。
    关着的档并不比开着的差 -> no_gain（建议休眠）；关着的档显著更差 -> gain（建议续验）。"""
    from . import model_tiers as mt  # 延迟导入，登记表本身不依赖分档模块
    cal = {**(mt.load_config().get("calibration") or {}), **(cal_cfg or {})}
    on = set(mech.get("default_on_tiers", []))
    pooled = {"on": {"turns": 0, "bad": 0}, "off": {"turns": 0, "bad": 0}}
    for tier, cell in (tier_stats or {}).items():
        if tier not in TIERS:
            continue
        key = "on" if tier in on else "off"
        pooled[key]["turns"] += cell.get("turns", 0)
        pooled[key]["bad"] += cell.get("bad", 0)
    need = int(cal.get("min_turns_per_arm", 30))
    if not on or on == set(TIERS) or pooled["on"]["turns"] < need or pooled["off"]["turns"] < need:
        reason = "该机制在所有档都开或都关，没有可比的对照" if (not on or on == set(TIERS)) else f"开/关两侧各需至少 {need} 回合"
        return {"result": "insufficient", "reason": reason, "pooled": pooled}
    rate = {k: v["bad"] / v["turns"] for k, v in pooled.items()}
    z = mt._z(rate["off"], pooled["off"]["turns"], rate["on"], pooled["on"]["turns"])
    margin = float(cal.get("min_margin", 0.05))
    if z >= float(cal.get("z_threshold", 1.64)) and rate["off"] - rate["on"] >= margin:
        return {"result": "gain", "reason": "关掉该机制的档纠正/重问率显著更高", "rates": rate, "pooled": pooled}
    return {"result": "no_gain", "reason": "关掉该机制的档没有更差", "rates": rate, "pooled": pooled}


def tier_cells_from_stats(passive: dict) -> dict:
    """把 model_tiers.passive_stats() 的 {模型:{arms:{档:{turns,bad}}}} 汇成 {档:{turns,bad}}（baseline 档归入 medium）。"""
    out: dict[str, dict] = {}
    for info in (passive.get("models") or {}).values():
        for arm, cell in (info.get("arms") or {}).items():
            tier = "medium" if arm == "baseline" else arm
            c = out.setdefault(tier, {"turns": 0, "bad": 0})
            c["turns"] += cell["turns"]
            c["bad"] += cell["bad"]
    return out


def sunset_report(registry: dict | None = None, *, today=None, root=None, passive: dict | None = None, write: bool = False) -> dict:
    """到期未续验的 model_workaround -> 休眠建议。有对照证据且显示 gain 的建议续验，no_gain 或 insufficient 的建议休眠。
    sunset.auto_dormant 默认 false：只出清单；为 true 且 write=True 时才把建议休眠的写进 dormant.json。"""
    registry = registry or load_registry()
    state = verification_state(root)
    cells = tier_cells_from_stats(passive) if passive else {}
    day = _today(today)
    items = []
    for m in registry["mechanisms"]:
        if m.get("kind") != "model_workaround" or m["id"] in dormant_state(root):
            continue
        exp = expiry_date(m, registry, state)
        if not exp or exp >= day:
            continue
        ev = evaluate_renewal(m, cells) if passive is not None else {"result": "insufficient", "reason": "未提供对照数据"}
        action = "renew" if ev["result"] == "gain" else "dormant"
        items.append({"id": m["id"], "status": "dormant_suggested", "expires_at": exp.isoformat(), "expired_on": exp.isoformat(), "evidence": ev, "suggested_action": action,
                      "reason": "到期且有对照证据支持续验" if action == "renew" else "到期未续验：" + ev["reason"]})
    auto = bool((registry.get("sunset") or {}).get("auto_dormant"))
    report = {"day": day.isoformat(), "auto_dormant": auto, "items": items, "applied": []}
    if auto:
        # 只对拐杖自动休眠：承重墙不自动退场，保险丝要先过主动故障探针（不靠“到期没人复查”）。
        # 开关关着时报告不加这个字段，与原来逐字一致。
        cls = {m["id"]: m.get("class") for m in registry["mechanisms"]}
        report["exempt"] = [{"id": it["id"], "class": cls.get(it["id"])} for it in items if cls.get(it["id"]) != "crutch"]
    exempt = {e["id"] for e in report.get("exempt", [])}
    if auto and write:
        dormant = dormant_state(root)
        for it in items:
            if it["suggested_action"] == "dormant" and it["id"] not in exempt:
                dormant[it["id"]] = {"since": day.isoformat(), "reason": it["reason"]}
                report["applied"].append(it["id"])
        if report["applied"]:
            _write_json(state_dir(root) / "dormant.json", dormant)
    if write:
        _write_json(state_dir(root) / "sunset" / f"{day.isoformat()}.json", report)
    return report


def renew(mechanism_id: str, *, basis: str, result: str = "manual", today=None, root=None, registry: dict | None = None) -> dict:
    """记录一次续验（写状态目录，不改登记表）；同时把该机制从 dormant.json 移除。"""
    registry = registry or load_registry()
    if mechanism_id not in {m["id"] for m in registry["mechanisms"]}:
        raise KeyError(mechanism_id)
    state = verification_state(root)
    state[mechanism_id] = {"last_verified": _today(today).isoformat(), "basis": basis, "result": result}
    _write_json(state_dir(root) / "verification.json", state)
    dormant = dormant_state(root)
    if dormant.pop(mechanism_id, None) is not None:
        _write_json(state_dir(root) / "dormant.json", dormant)
    return state[mechanism_id]
