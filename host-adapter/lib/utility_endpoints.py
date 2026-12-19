"""K1 夜间重放用哪两个模型：执行模型走 EP 已有的主模型通道，裁判取一个不同家族的已配置供应商。

来源（按顺序去重）：
  1. 运行设置 <状态根>/config/runtime-settings.json 的 providers.primary 与 providers.fallbacks[]
  2. API 环境文件 <状态根>/profiles/evolving-profile-api.env 的 EVOLVING_PROFILE_API_LLM_*（主）与 _LLM_<n>_*（备用）
环境变量 EP_UTILITY_REPLAY_* / EP_UTILITY_JUDGE_*（名字见 config/utility.json）三项齐全时优先。

不经 12095 本机路由：路由会在失败时静默切到链上下一个供应商，可能换成与裁判同家族的模型，破坏异源盲评。
直连各供应商，调用仍走 lib.llm_entry（每日护栏、后台优先级、用量记录）。

密钥只在内存里：public() 给出的视图只有槽位、名字、模型与家族，不含地址和密钥。
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

from .utility_config import family_of_model

_ENV_FILE = Path("profiles") / "evolving-profile-api.env"
_SETTINGS = Path("config") / "runtime-settings.json"
_FALLBACK_MODEL = re.compile(r"^EVOLVING_PROFILE_API_LLM_(\d+)_MODEL$")


def _parse_env(path: Path) -> dict:
    out: dict = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        out[key.strip()] = value.strip().strip('"').strip("'")
    return out


def _spec(slot: str, name, base_url, model, api_key) -> dict | None:
    base_url, model, api_key = str(base_url or "").strip(), str(model or "").strip(), str(api_key or "").strip()
    if not (base_url.startswith(("http://", "https://")) and model and api_key):
        return None
    return {"slot": slot, "name": str(name or "").strip() or slot, "base_url": base_url, "model": model,
            "api_key": api_key, "family": family_of_model(model)}


def candidates(state_root: Path | str) -> list[dict]:
    """已配置、带密钥的供应商，主通道在前。读不到或格式不对的来源跳过，不抛错。"""
    root = Path(state_root)
    out: list[dict] = []
    try:
        settings = json.loads((root / _SETTINGS).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        settings = {}
    providers = (settings or {}).get("providers") if isinstance(settings, dict) else None
    providers = providers if isinstance(providers, dict) else {}
    primary = providers.get("primary")
    if isinstance(primary, dict):
        s = _spec("settings.primary", primary.get("name"), primary.get("base_url"), primary.get("model"), primary.get("api_key"))
        if s:
            out.append(s)
    fallbacks = providers.get("fallbacks")
    for i, fb in enumerate(fallbacks if isinstance(fallbacks, list) else []):
        if isinstance(fb, dict):
            s = _spec(f"settings.fallbacks[{i}]", fb.get("name"), fb.get("base_url"), fb.get("model"), fb.get("api_key"))
            if s:
                out.append(s)
    env = _parse_env(root / _ENV_FILE)
    url = env.get("EVOLVING_PROFILE_API_LLM_BASE_URL") or env.get("HINDSIGHT_API_LLM_BASE_URL")
    key = env.get("EVOLVING_PROFILE_API_LLM_API_KEY") or env.get("HINDSIGHT_API_LLM_API_KEY")
    model = env.get("EVOLVING_PROFILE_API_LLM_MODEL") or env.get("HINDSIGHT_API_LLM_MODEL")
    s = _spec("api_env.primary", "api-env", url, model, key)
    if s:
        out.append(s)
    numbered = sorted((int(m.group(1)), k) for k in env if (m := _FALLBACK_MODEL.match(k)))
    for n, k in numbered:
        s = _spec(f"api_env.llm_{n}", f"api-env-{n}", env.get(f"EVOLVING_PROFILE_API_LLM_{n}_BASE_URL") or url, env[k],
                  env.get(f"EVOLVING_PROFILE_API_LLM_{n}_API_KEY") or key)
        if s:
            out.append(s)
    seen, uniq = set(), []
    for s in out:
        ident = (s["base_url"].rstrip("/").lower(), s["model"])
        if ident not in seen:
            seen.add(ident)
            uniq.append(s)
    return uniq


def _from_env(names: dict, environ, slot: str) -> tuple[dict | None, bool]:
    """(spec, 是否部分设置)。三项齐全才算覆写；只设了一部分时忽略并报告。"""
    vals = {k: str(environ.get(v) or "") for k, v in names.items()}
    present = [k for k, v in vals.items() if v]
    if len(present) == 3:
        return _spec(slot, slot, vals["base_url"], vals["model"], vals["api_key"]), False
    return None, bool(present)


def resolve(cfg: dict, state_root: Path | str, environ=None) -> dict:
    """{executor, judge, reason, notes}。reason 非空表示这一晚不能跑（no_executor / no_cross_family_judge）。"""
    environ = os.environ if environ is None else environ
    notes: list[str] = []
    cands = candidates(state_root)
    executor, partial = _from_env(cfg["replay"]["model_env"], environ, "env.EP_UTILITY_REPLAY")
    if partial:
        notes.append("replay_env_incomplete_ignored")
    executor = executor or (cands[0] if cands else None)
    if executor is None:
        return {"executor": None, "judge": None, "reason": "no_executor", "notes": notes}
    judge, partial = _from_env(cfg["replay"]["judge_env"], environ, "env.EP_UTILITY_JUDGE")
    if partial:
        notes.append("judge_env_incomplete_ignored")
    ef = executor["family"]
    if judge is not None and (judge["family"] == ef or "unknown" in (judge["family"], ef)):
        notes.append(f"judge_env_same_or_unknown_family:{judge['family']}/{ef}")
        judge = None
    if judge is None and ef != "unknown":
        judge = next((c for c in cands if c["family"] not in (ef, "unknown")), None)
    # J7：裁判体检连续失守后轮换到异家族候选里的下一个（只在 flywheel.judge_checkup_gate 打开且已轮换过时生效；
    # 关着时 _checkup_judge_index 返回 None，上面的选择原样保留）
    rot = _checkup_judge_index(state_root) if ef != "unknown" else None
    if rot:
        cross = cross_family_judges(cands, executor, judge)
        if cross:
            judge = cross[rot % len(cross)]
            notes.append(f"judge_rotated_by_checkup:{rot % len(cross)}")
    if judge is None:
        families = sorted({c["family"] for c in cands} | {ef})
        return {"executor": executor, "judge": None, "reason": "no_cross_family_judge", "notes": notes,
                "families_seen": families}
    return {"executor": executor, "judge": judge, "reason": None, "notes": notes}


def _ident(spec: dict) -> tuple:
    return (spec["base_url"].rstrip("/").lower(), spec["model"])


def cross_family_judges(cands: list[dict], executor: dict, first: dict | None = None) -> list[dict]:
    """异家族裁判候选（有序）：first（环境变量覆写的裁判，若异家族）在前，其余已配置供应商按配置顺序。"""
    ef = executor["family"]
    out: list[dict] = []
    for c in ([first] if first else []) + list(cands):
        if c and c["family"] not in (ef, "unknown") and all(_ident(c) != _ident(o) for o in out):
            out.append(c)
    return out


def _checkup_judge_index(state_root) -> int | None:
    try:
        from .judge_checkup import preferred_judge_index
    except ImportError:
        from judge_checkup import preferred_judge_index  # type: ignore
    return preferred_judge_index(state_root)


def public(spec: dict | None) -> dict | None:
    """可写进状态文件的视图：不含地址与密钥。"""
    return None if not spec else {k: spec.get(k) for k in ("slot", "name", "model", "family")}
