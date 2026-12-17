"""每轮注入的排布与去重（EP 7.0 M2，PRD C1/C2/C8）。

annotate 档做三件事，legacy 档原样返回（逐字节不变）：
1. 分区排布：本轮 check_id 绑定一行在最前（锚点，宿主从尾部截断也不丢），随后是不变的固定前缀
   （使用说明标记、入口说明、目录地图、知识库导航），偏好候选、任务状态、候选记忆放中间，
   路由护栏放末尾。锚点与护栏因此落在首尾，候选在中间。
2. 固定前缀去掉逐轮变化的字段（目录地图的"距核对 N 秒"、知识库块上的 check_id 属性），
   让同一会话里它们跨轮字节不变，利于宿主侧提示缓存。
3. 本会话已送达且未变化的固定块，换成一行常量标记，不再重复整段（会话账本放在任务状态目录，
   压缩/新会话时随 reset_session_delivery 一起清掉）。

配置：config/recall-policy.json 的 delivery.injection.mode（缺省 legacy），环境变量
EVOLVING_PROFILE_INJECTION_MODE 可覆盖。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

MODES = ("legacy", "annotate")
ENV_MODE = "EVOLVING_PROFILE_INJECTION_MODE"
REDELIVER_AFTER_PROMPTS = 12

# 固定前缀里的块（按这个顺序排）；同名块内容不变时可以去重
STABLE_ORDER = ("evolving_profile_memory_use_instruction", "evolving_profile_guidance_entry:navigation",
                "evolving_profile_navigation_map", "ep_knowledge_plane")
# 使用说明也在内：Claude 桌面端的桥接层只在 SessionStart 登记"已送达"，压缩清掉登记后，
# 若宿主没有再发 SessionStart，之后每轮都会整段重发（约 2100 字符）。适配器侧自己记账兜底。
DEDUPABLE = frozenset({"evolving_profile_guidance_entry:navigation", "evolving_profile_navigation_map", "ep_knowledge_plane"})
INSTRUCTION = "evolving_profile_memory_use_instruction"
ENV_INSTRUCTION_DEDUPE = "EVOLVING_PROFILE_INSTRUCTION_DEDUPE"  # auto（默认：只对 Claude 系宿主）/ 1 / 0


def instruction_dedupe_enabled(host: str | None, env=None) -> bool:
    """说明书是否按会话去重。Claude 系宿主的 SessionStart 会整段送达一次，压缩后桥接层的登记被清、又没有新的
    SessionStart 时，之后每轮会整段重发；其他宿主没有这条送达路径，保持每轮到场。"""
    env = os.environ if env is None else env
    value = str(env.get(ENV_INSTRUCTION_DEDUPE) or "auto").strip().casefold()
    if value in {"0", "off", "false", "no"}:
        return False
    if value in {"1", "on", "true", "yes"}:
        return True
    return str(host or "").casefold().startswith("claude")
# 会话锚点（固定前缀之后、候选之前）：压缩后的交接卡（C5）
ANCHOR_ORDER = ("evolving_profile_handoff_card",)
# 末尾的护栏与锚点
TAIL_ORDER = ("evolving_profile_memory_route",)

_OPEN = re.compile(r"<([A-Za-z_][\w\-]*)((?:\s+[\w\-:]+=\"[^\"]*\")*)\s*(/?)>")


def injection_mode(env=None, manifest: dict | None = None) -> str:
    env = os.environ if env is None else env
    forced = str(env.get(ENV_MODE) or "").strip().casefold()
    if forced in MODES:
        return forced
    if manifest is None:
        try:
            from .recall_relevance import policy_manifest
            manifest = policy_manifest()
        except Exception:  # noqa: BLE001
            manifest = {}
    value = (((manifest or {}).get("delivery") or {}).get("injection") or {}).get("mode")
    return value if value in MODES else "legacy"


def split_blocks(text: str) -> list[tuple[str, str]]:
    """把注入正文切成顶层块：[(块名, 原文)]；块外的零散文字记为 ('text', 原文)。"""
    out, pos = [], 0
    while pos < len(text):
        m = _OPEN.search(text, pos)
        if not m:
            out.append(("text", text[pos:]))
            break
        if m.start() > pos:
            out.append(("text", text[pos:m.start()]))
        name = m.group(1)
        if m.group(3) == "/":
            end = m.end()
        else:
            close = text.find("</" + name + ">", m.end())
            if close < 0:
                out.append(("text", text[m.start():]))
                break
            end = close + len(name) + 3
        body = text[m.start():end]
        if name == "evolving_profile_guidance_entry":
            name += ":navigation" if 'mode="navigation_plus_get_preference_candidate_packet"' in m.group(0) else ":preferences"
        out.append((name, body))
        pos = end
    return [(n, b) for n, b in out if not (n == "text" and not b.strip())]


def normalize_stable(name: str, body: str) -> str:
    """固定前缀去掉逐轮变化的字段。"""
    if name == "evolving_profile_navigation_map":
        body = re.sub(r"；?距核对\s*\d+\s*秒", "", body)
        # 实体计数随入库逐轮增长，换成不带数字的说法（导航含义不变）
        body = re.sub(r"\d+\s*个可按名称查目录", "其余实体可按名称查目录", body)
    if name == "ep_knowledge_plane":
        body = re.sub(r'\s+check_id="[0-9a-f]{32}"', "", body, count=1)
    return body


# C8：逐轮变化的行移出固定前缀，原样放到中段（信息不丢，只是不再打破前缀缓存）
TURN_LINES = {
    # 知识平面："本轮涉及/本轮是…类请求/本轮像是…"
    "ep_knowledge_plane": (re.compile(r"^- 本轮"), "ep_knowledge_plane_turn"),
    # 导航地图：随入库变化的计数行（全库归组数、实体/主题数与核对状态、待整理条数）
    "evolving_profile_navigation_map": (re.compile(r"^(全库导航：|Bank：|domain:pending｜)"), "evolving_profile_navigation_counts"),
}
TURN_TAG = "ep_knowledge_plane_turn"
DOMAIN_COUNT = re.compile(r"^((domain:[^｜\s]+)｜.*)；(\d+条/\d+个L\d+)$")


def split_turn_lines(name: str, body: str) -> tuple[str, str]:
    """返回 (固定部分, 本轮部分)；本轮部分为空串表示没有。开关 EVOLVING_PROFILE_PREFIX_TURN_SPLIT=0 时不拆。"""
    rule = TURN_LINES.get(name)
    if not rule or os.environ.get("EVOLVING_PROFILE_PREFIX_TURN_SPLIT", "1").strip().casefold() in {"0", "off", "false", "no"}:
        return body, ""
    pattern, tag = rule
    kept, turn = [], []
    for line in body.split("\n"):
        if pattern.match(line):
            turn.append(line)
            continue
        counted = DOMAIN_COUNT.match(line) if name == "evolving_profile_navigation_map" else None
        if counted:  # 主题域行：描述留在前缀，随入库变化的"N条/M个L2"挪到中段
            kept.append(counted.group(1))
            turn.append(counted.group(2) + "：" + counted.group(3))
            continue
        kept.append(line)
    if not turn:
        return body, ""
    return "\n".join(kept), f"<{tag}>\n" + "\n".join(turn) + f"\n</{tag}>"


def _marker(name: str, body: str = "") -> str:
    tag = name.split(":", 1)[0]
    mode = ' mode="navigation_plus_get_preference_candidate_packet"' if name.endswith(":navigation") else ""
    if name == "evolving_profile_memory_use_instruction" and body:
        # 与桥接层的替身同形：保留版本与哈希，便于核对"仍是同一版说明"
        mode = "".join(" " + a for a in re.findall(r'\b(?:version|sha256)="[^"]*"', body.split(">", 1)[0]))
    return f'<{tag}{mode} deduped="与本会话此前送达的版本相同，仍然有效，不再重复"/>'


class InjectionLedger:
    """本会话已送达的固定块（只存块名与哈希，不存正文）。"""

    def __init__(self, root: Path | None, session_id: str | None, *, instruction_dedupe: bool = False):
        self.instruction_dedupe = bool(instruction_dedupe)
        self.path = None
        self.prompt_count, self.items, self.prior = 0, {}, {}
        if root is None or not session_id or session_id == "unknown":
            return
        self.path = Path(root) / (hashlib.sha256(str(session_id).encode()).hexdigest() + ".injection.json")
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
            self.prompt_count = int(value.get("prompt_count") or 0)
            self.items = dict(value.get("items") or {})
        except (OSError, ValueError, TypeError):
            pass
        self.prior = {k: dict(v) for k, v in self.items.items() if isinstance(v, dict)}
        self.prompt_count += 1

    def dedupable(self, name: str) -> bool:
        return name in DEDUPABLE or (name == INSTRUCTION and self.instruction_dedupe)

    def seen(self, name: str, digest: str) -> bool:
        entry = self.items.get(name)
        return bool(self.path and entry and entry.get("sha") == digest
                    and self.prompt_count - int(entry.get("at_prompt") or 0) < REDELIVER_AFTER_PROMPTS)

    def mark(self, name: str, digest: str) -> None:
        if self.path:
            self.items[name] = {"sha": digest, "at_prompt": self.prompt_count}

    def delivered_unchanged(self, text: str) -> set:
        """本会话此前送达过、且与这次内容相同的固定块名（不看重送间隔），供宿主限长时换成标记。"""
        out = set()
        if not self.path:
            return out
        for name, body in split_blocks(text):
            if self.dedupable(name) and 'deduped=' not in body.split('>', 1)[0]:
                digest = hashlib.sha256(split_turn_lines(name, normalize_stable(name, body))[0].encode()).hexdigest()
                if (self.prior.get(name) or {}).get("sha") == digest:
                    out.add(name)
        return out

    def keep_prior(self, names) -> None:
        """限长时换成标记的块没有真正重送，送达记录退回到上一次。"""
        for name in names or ():
            if name in self.prior:
                self.items[name] = dict(self.prior[name])

    def reconcile_after_fit(self, before: str, after: str) -> list:
        """限长降级改写、压缩或删掉的固定块并没有把完整正文送达：送达记录退回上一版，没有上一版就删掉该项，
        否则之后只给一行"已送达未变"的标记，模型却从没见过完整版。返回被退回的块名。"""
        reverted = []
        later = {}
        for name, body in split_blocks(after):
            later.setdefault(name, body)
        for name, body in split_blocks(before):
            if not self.dedupable(name) or 'deduped=' in body.split('>', 1)[0]:
                continue
            if later.get(name) == body:
                continue
            if name in self.prior:
                self.items[name] = dict(self.prior[name])
            else:
                self.items.pop(name, None)
            reverted.append(name)
        return reverted

    def save(self) -> None:
        if not self.path:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"prompt_count": self.prompt_count, "items": self.items}), encoding="utf-8")
            tmp.replace(self.path)
        except OSError:
            pass


def markers() -> dict:
    return {name: _marker(name) for name in DEDUPABLE | {INSTRUCTION}}


def reset(root: Path, session_id: str) -> None:
    try:
        (Path(root) / (hashlib.sha256(str(session_id).encode()).hexdigest() + ".injection.json")).unlink(missing_ok=True)
    except OSError:
        pass


def arrange(context: str, *, ledger: InjectionLedger | None = None) -> tuple[str, str, dict]:
    """annotate 档排布。返回 (前缀+中段, 末尾护栏与锚点, 统计)。末尾单独返回，便于宿主限长时先保它。
    账本只在内存里更新；真正写出时由调用方 ledger.save()。"""
    blocks = split_blocks(context)
    stable, middle, tail, anchor = {}, [], {}, {}
    deduped = []
    for name, body in blocks:
        if name in STABLE_ORDER and name not in stable:
            body = normalize_stable(name, body)
            body_full = body
            body, turn = split_turn_lines(name, body)
            if turn:
                middle.insert(0, turn)
            digest = hashlib.sha256(body.encode()).hexdigest()
            if ledger is not None and ledger.dedupable(name):
                if ledger.seen(name, digest):
                    body = _marker(name, body_full)
                    deduped.append(name)
                else:
                    ledger.mark(name, digest)
            stable[name] = body
        elif name in TAIL_ORDER and name not in tail:
            tail[name] = body
        elif name in ANCHOR_ORDER and name not in anchor:
            anchor[name] = body
        else:
            middle.append(body)
    head = [stable[n] for n in STABLE_ORDER if n in stable] + [anchor[n] for n in ANCHOR_ORDER if n in anchor]
    end = [tail[n] for n in TAIL_ORDER if n in tail]
    stats = {"blocks": [n for n, _ in blocks], "deduped": deduped,
             "stable_prefix_chars": sum(len(b) + 1 for b in head), "middle_chars": sum(len(b) + 1 for b in middle),
             "tail_chars": sum(len(b) + 1 for b in end)}
    return "\n".join(head + middle), "\n".join(end), stats
