"""沉淀入库前的程序检查，以及好坏样例的挑选。只做确定性判断，不问模型、不写盘。

为什么要有它：说明书里写了“先读说明书、留回执、对照原文”，但只写在文档里时经常没人照做。
这里在写入之前核对，缺什么一次说全，补齐再交即可。检查只能证明“交出来的核对是真的”，
证明不了“没有漏报”，所以期限和邀请另外由程序从原文里扫一遍，提醒转告用户。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

EXEMPT_HOSTS = {"console", "test", "auto", "schedule", "ep"}  # 人工操作与后台任务
# 限定词分组：原话是“可能”，成稿写成“院方认为”不算保住，要同一组的词还在。“谁说的”那组最弱，只有原话没有别的限定时才算数。
LIMIT_GROUPS = {
    "unsettled": re.compile(r"可能|也许|或许|未必|不一定|好像|似乎|疑似|疑为|推测|推断|候选|估计|预计|大概|拟|计划|设想|尚未|还没|未经?验证|未核实|未确认|初步|暂"),
    "quantity": re.compile(r"有些|有的|部分|个别|少数|多数|不完全|不全是"),
    "approx": re.compile(r"大约|大概|大致|左右|约|估计|上下"),
    "sample": re.compile(r"单次|一次|样本|只有.{0,4}[例篇组个]|\d+\s*[例篇组个]"),
    "condition": re.compile(r"除非|如果|只是|仅|的话|时才|才能"),
    "reported": re.compile(r"据说|据称|口头|口述|认为|建议|希望|说"),
}
MINE_MARK_RE = re.compile(r"推断|推测|建议|自己|我加|我方判断|整理时|整理者|未验证|没有验证|原文没")
# ratchet: 只用来发现“下周提交”这类字眼并提醒转告用户，不解析成日期
DEADLINE_RE = re.compile(r"(下周|下个?月|本周|这周|月底|年底|明天|后天|周[一二三四五六日天]|\d+[月号日]).{0,14}(提交|交|截止|报|之前|开会|答复|定)|"
                         r"截止|(希望|邀请|欢迎).{0,12}(参加|出席|过来)")
RECEIPT_RE = re.compile(r"^#{1,6}\s*沉淀回执\s*$", re.M)
CHECK_BLOCK_RE = re.compile(r"\n*```沉淀核对\s*\n(.*?)\n```[ \t]*\n?", re.S)
DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
BIG_CHANGE = 0.3
MATERIAL_MAX_BYTES = 5_000_000

HOW_TO = ("补齐后用同样的内容再交一次。核对结果写进参数 source_check；工具没有这个参数时，在正文末尾附一段 ```沉淀核对 代码块（入库时自动去掉），内容同样是 JSON："
          '{"material":"原材料的绝对路径，没有就留空","limits":[{"quote":"原文带“可能、有些”等限定的原话","kept":"成稿里对应的那句"}],'
          '"none_reason":"原文确实没有限定词时写原因","mine":["成稿里自己加的判断或建议，原样抄一句"],"deadlines":["原文里带期限或邀请的原话"]}。'
          "成稿末尾要有“## 沉淀回执”：三个会被问到的问题、什么情况算过时、沉淀日期（YYYY-MM-DD）。")


def limits_in(text: str) -> set[str]:
    hit = {k for k, rx in LIMIT_GROUPS.items() if rx.search(str(text or ""))}
    return hit - {"reported"} or hit


def norm(text: str) -> str:
    return re.sub(r"[\s*`>#|]+", "", str(text or ""))


def split_check(body: str, given: dict | None) -> tuple[str, dict | None]:
    """正文里附带的核对块取出来并从正文去掉；同时给了参数时以参数为准。"""
    m = CHECK_BLOCK_RE.search(body or "")
    if not m:
        return body, given
    clean = (body[:m.start()].rstrip() + "\n\n" + body[m.end():].lstrip()).strip()
    if given is None:
        try:
            given = json.loads(m.group(1))
        except ValueError:
            given = {"_bad_json": True}
    return clean, given


def changed_ratio(old: str, new: str, n: int = 8) -> float:
    """修订稿里有多少内容是原来没有的。"""
    a, b = norm(old), norm(new)
    grams = {b[i:i + n] for i in range(max(1, len(b) - n + 1))}
    have = {a[i:i + n] for i in range(max(1, len(a) - n + 1))}
    return len(grams - have) / len(grams) if grams else 0.0


def receipt_problems(body: str) -> list[str]:
    m = RECEIPT_RE.search(body or "")
    if not m:
        return ["缺“## 沉淀回执”一节"]
    tail = body[m.end():]
    out = []
    if len(re.findall(r"[？?]", tail)) < 3:
        out.append("回执里会被问到的问题不足三个")
    if "过时" not in tail:
        out.append("回执里没写什么情况算过时")
    if not DATE_RE.search(tail):
        out.append("回执里没写沉淀日期（YYYY-MM-DD）")
    return out


def load_material(check: dict | None, sources: list | None) -> str | None:
    """核对用的原文：优先用核对里写的路径，其次用出处里能读到的文件。读不到返回 None。"""
    for raw in [(check or {}).get("material"), *(sources or [])]:
        raw = str(raw or "").strip()
        if not raw.startswith(("/", "~")):
            continue
        p = Path(raw).expanduser()
        try:
            if p.is_file() and p.suffix.lower() in (".md", ".txt", ".json", ".jsonl", ".csv", ".srt") and p.stat().st_size <= MATERIAL_MAX_BYTES:
                return p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
    return None


def check_problems(body: str, check: dict | None, material: str | None) -> list[str]:
    if not isinstance(check, dict):
        return ["没有交原文核对（source_check）"]
    if check.get("_bad_json"):
        return ["沉淀核对代码块不是合法 JSON"]
    out = []
    flat, src = norm(body), norm(material) if material else None
    if str(check.get("material") or "").strip() and material is None:
        out.append("核对里写的原材料读不到，请改成能读到的文本文件的绝对路径，或留空")
    for key in ("limits", "mine", "deadlines"):
        if not isinstance(check.get(key), list):
            out.append(f"核对缺 {key}（没有就写空列表）")
    limits = check.get("limits") if isinstance(check.get("limits"), list) else []
    kept_any = False
    for item in limits:
        quote, kept = (str((item or {}).get(k) or "").strip() for k in ("quote", "kept")) if isinstance(item, dict) else ("", "")
        label = (quote or kept)[:24]
        if not quote or not kept:
            out.append(f"限定词核对要同时写 quote 和 kept：{label or '（空）'}")
            continue
        if not limits_in(quote):
            continue  # 多列了不带限定的原话：忽略，不为这个退回
        kept_any = True
        if src is not None and norm(quote) not in src:
            out.append(f"原文里找不到这句：{label}")
        if norm(kept) not in flat:
            out.append(f"成稿里找不到对应的句子：{kept[:24]}")
        elif not any(LIMIT_GROUPS[g].search(kept) for g in limits_in(quote)):
            out.append(f"成稿把话说满了，原文是“{label}”，成稿写成“{kept[:24]}”")
    if not kept_any and not str(check.get("none_reason") or "").strip():
        out.append("没有列出原文的限定词；确实没有时在 none_reason 写原因")
    for sentence in check.get("mine") if isinstance(check.get("mine"), list) else []:
        s = norm(sentence)
        at = flat.find(s) if s else -1
        if at < 0:
            out.append(f"成稿里找不到自己加的这句：{str(sentence)[:24]}")
        elif not MINE_MARK_RE.search(flat[max(0, at - 60):at + len(s) + 60]):
            out.append(f"这句是自己加的，成稿里要标明（如“推断”“整理时的建议”）：{str(sentence)[:24]}")
    for q in check.get("deadlines") if isinstance(check.get("deadlines"), list) else []:
        if src is not None and norm(q) not in src:
            out.append(f"原文里找不到这条期限或邀请：{str(q)[:24]}")
    return out


def tell_user(check: dict | None, material: str | None, limit: int = 8) -> list[str]:
    """要单独告诉用户的期限与邀请：核对里列的，加上程序从原文扫到、核对没列的。"""
    raw = (check or {}).get("deadlines")
    listed = [str(x).strip() for x in raw if str(x).strip()] if isinstance(raw, list) else []
    known = "".join(norm(x) for x in listed)
    found = []
    for part in re.split(r"[。！？!?\n；;]", material or ""):
        m = DEADLINE_RE.search(part)
        if m and norm(m.group(0)) not in known:
            found.append("（程序扫到，请核对）" + part[max(0, m.start() - 30):m.end() + 30].strip())
    return (listed + found)[:limit]


def example_problems(row: dict) -> list[str]:
    out = [f"缺 {k}" for k in ("bad", "good", "why", "source") if not str(row.get(k) or "").strip()]
    if norm(row.get("bad", "")) and norm(row.get("bad", "")) == norm(row.get("good", "")):
        out.append("好坏两句一样")
    return out


def pick_examples(rows: list[dict], material_type: str = "", limit: int = 8, per_type: int = 2) -> list[dict]:
    """给出要看的样例：指定了材料类型时同类在前；没指定时各类轮着来，避免一类占满。新的优先。"""
    live = [r for r in reversed(rows) if not r.get("retired")]
    same = [r for r in live if material_type and r.get("material_type") == material_type]
    count: dict = {}
    rest = []
    for r in live:
        t = r.get("material_type")
        if r in same or count.get(t, 0) >= per_type:
            continue
        count[t] = count.get(t, 0) + 1
        rest.append(r)
    keys = ("id", "material_type", "mistake", "quote", "bad", "good", "why")
    return [{k: r[k] for k in keys if r.get(k)} for r in (same + rest)[:limit]]


def repeated_mistakes(rows: list[dict]) -> list[dict]:
    """同一种毛病出现在两份以上不同材料里：可以考虑升成说明书里的判据。"""
    seen: dict = {}
    for r in rows:
        if r.get("mistake") and not r.get("retired"):
            seen.setdefault(r["mistake"], set()).add(r.get("source"))
    return [{"mistake": k, "materials": len(v)} for k, v in seen.items() if len(v) >= 2]
