#!/usr/bin/env python3
"""ep：EP 本机命令行（EP 7.0 T4）。低频管理操作从 MCP 挪到这里，内部转调现有脚本或函数。

  ep find <问题> [--kinds fact,kb] [--exhaustive] [--json]   与 MCP ep_find 相同的统一检索（调试/人工核对用）
  ep read <id> [--section S] [--cursor N] [--json]           与 MCP ep_read 相同
  ep status [topic] [--json]                                 与 MCP ep_status 相同（overview/kb/catalog/receipt…）
  ep route <问题>                                            只看路由器判定（不检索、不联网）
  ep guide [--contract]                                      记忆使用说明书（read_memory_instructions）/ 四入口契约
  ep ledger [--action read|stale_refs] [--days N]            知识库规则台账（kb_ledger）
  ep reflect [--days N]                                      知识库反思报告（kb_reflect）
  ep kb-status                                               知识库状态（kb_status）
  ep kb-roles [--json]                                       只读：按角色解析出的说明书、防退化通则、证据文档与缺什么
  ep kb-init <目录> [--lang zh|en] [--id ID] [--name 名字]     在空目录生成起步主库并登记（幂等：已有文件不覆盖，只补缺）
  ep surface                                                 当前宿主的工具暴露方式（legacy/both/facade）与来源
  ep tools [--mode legacy|both|facade] [--governed]          列出该暴露方式下的工具与占用估算
  ep switch list|get K|set K V|unset K [--json]              EP 自有开关文件（<状态根>/config/switches.env，只放功能开关）
  ep kb …          -> kb-governance.py          ep mechanisms … -> mechanism-registry.py
  ep tiers …       -> model-tiers.py            ep eval …       -> memory-eval.py
  ep utility …     -> utility-report.py         ep flywheel …   -> flywheel-report.py
  ep signals …     -> outcome-signals.py        ep kb-quality … -> kb-method-quality.py
  ep friction …    -> mine-friction.py          ep replay …     -> meta-replay.py
  ep checkup …     -> human-checkup.py（人工体检待测队列：status/prompt/start/submit/undo/complete/show/scan/estimate）
转调的子命令参数原样透传（例如 ep mechanisms check、ep eval run --label x --group dev）。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
PASSTHROUGH = {
    "kb": ("kb-governance.py", "知识库治理报告（report/deps/drift/zero/signals/cadence/ledger/contradictions/ack/undo）"),
    "mechanisms": ("mechanism-registry.py", "机制登记与退役（list/check/fires/report/retire/restore/…）"),
    "tiers": ("model-tiers.py", "模型分档（tier/normalize/section/calibrate/review/monthly…）"),
    "eval": ("memory-eval.py", "记忆侧评测（validate/run/noise/compare）"),
    "utility": ("utility-report.py", "效用报告"),
    "flywheel": ("flywheel-report.py", "飞轮体检"),
    "signals": ("outcome-signals.py", "结果信号表（extract/query/stats/root-cause）"),
    "kb-quality": ("kb-method-quality.py", "方法论质量五项度量"),
    "friction": ("mine-friction.py", "从历史对话挖摩擦信号（默认 dry-run）"),
    "replay": ("meta-replay.py", "知识库规则回放（会调用模型的选项由该脚本自己的开关控制）"),
    "checkup": ("human-checkup.py", "人工体检待测队列（EP 挑出的、需要你亲自判断的事）"),
}
# 被从 MCP 挪走（或在 facade 模式下不再列出）的工具 -> 命令行
MOVED_TOOLS = {"kb_ledger": "ep ledger", "kb_reflect": "ep reflect", "read_memory_instructions": "ep guide",
               "kb_status": "ep kb-status", "memory_check": "ep route", "catalog_list": "ep status catalog"}


def _setup_path():
    for p in (str(HERE), os.environ.get("EVOLVING_PROFILE_GUIDANCE_SRC") or str(HERE.parent / "guidance")):
        if p not in sys.path:
            sys.path.insert(0, p)


def _print(value, as_json: bool):
    if as_json or not isinstance(value, dict):
        print(json.dumps(value, ensure_ascii=False, indent=2, default=str))
        return
    print(f"outcome: {value.get('outcome')}")
    for item in value.get("items") or []:
        head = " ".join(str(item.get(k)) for k in ("n", "kind", "id") if item.get(k) is not None)
        tail = " ".join(f"{k}={item[k]}" for k in ("confidence", "time", "status") if item.get(k))
        print(f"  [{head}] {tail}")
        text = item.get("preview") or item.get("text")
        if text:
            print("     " + str(text).replace("\n", " ")[:160])
    if value.get("coverage"):
        print("coverage: " + json.dumps(value["coverage"], ensure_ascii=False, default=str)[:600])
    for hint in value.get("next") or []:
        print("next: " + json.dumps(hint, ensure_ascii=False)[:200])
    for key in ("contract", "sections"):
        if value.get(key):
            print(f"{key}: " + (value[key] if isinstance(value[key], str) else json.dumps(value[key], ensure_ascii=False, default=str)[:2000]))


def _mcp():
    _setup_path()
    import evolving_profile_controller_mcp as mcp  # noqa: E402 — 与 MCP 同一份实现
    return mcp


def _facade(entry: str, args: dict, verbose=False):
    mcp = _mcp()
    from lib import tool_facade
    from lib.tool_facade_surface import contract_text
    return tool_facade.dispatch(entry, args, mcp._facade_backend(), verbose=verbose, surface=mcp._tool_surface(),
                                contract_text=contract_text(), research_exists=mcp._research_exists)


def cmd_find(ns):
    args = {"query": " ".join(ns.query)}
    if ns.kinds:
        args["kinds"] = ns.kinds.split(",")
    if ns.exhaustive:
        args["exhaustive"] = True
    if ns.limit:
        args["limit"] = ns.limit
    _print(_facade("ep_find", args, ns.verbose), ns.json)


def cmd_read(ns):
    args = {"id": ns.id}
    if ns.section:
        args["section"] = ns.section
    if ns.cursor is not None:
        args["cursor"] = ns.cursor
    _print(_facade("ep_read", args, ns.verbose), ns.json)


def cmd_status(ns):
    args = {"topic": ns.topic or "overview"}
    if ns.check_id:
        args["check_id"] = ns.check_id
    _print(_facade("ep_status", args, ns.verbose), ns.json)


def cmd_route(ns):
    _setup_path()
    from lib.tool_router import route
    print(json.dumps(route(" ".join(ns.query)), ensure_ascii=False, indent=2))


def cmd_guide(ns):
    _setup_path()
    if ns.contract:
        from lib.tool_facade_surface import contract_text
        print(contract_text())
        return
    from mcp_runtime import read_memory_instructions
    value = read_memory_instructions()
    print(value.get("detail") or value.get("core") if not ns.json else json.dumps(value, ensure_ascii=False, indent=2))


def _kb(name, args):
    mcp = _mcp()
    return mcp._kb_call(name, args)


def cmd_ledger(ns):
    print(json.dumps(_kb("kb_ledger", {"action": ns.action, "days": ns.days}), ensure_ascii=False, indent=2, default=str))


def cmd_reflect(ns):
    print(json.dumps(_kb("kb_reflect", {"days": ns.days}), ensure_ascii=False, indent=2, default=str))


def cmd_kb_status(ns):
    print(json.dumps(_kb("kb_status", {}), ensure_ascii=False, indent=2, default=str))


def cmd_kb_roles(ns):
    _setup_path()
    from lib import knowledge_plane as kp
    rl = kp.roles()
    if ns.json:
        print(json.dumps(rl, ensure_ascii=False, indent=2, default=str))
        return 0
    prim = rl.get("primary")
    print(f"主库：{prim['name']}（{prim['id']}）" if prim else "主库：无")
    for key, label in (("guide", "说明书"), ("anti_regression", "防退化通则")):
        d = rl.get(key)
        print(f"{label}：{d['mount']}:{d['path']} {d.get('kb_id') or ''}（来源 {d['source']}）" if d else f"{label}：未解析到")
    for d in rl.get("meta_docs") or []:
        if d.get("key") not in ("guide", "anti_regression"):
            print(f"其他元认知文档：{d['mount']}:{d['path']}（{d['role']}）")
    print(f"证据文档 {len(rl.get('evidence_docs') or [])} 篇：" + "、".join(e["kb_id"] for e in rl.get("evidence_docs") or []))
    for m in rl.get("missing") or []:
        print(f"缺：{m['why']}——{m['fix']}")
    return 0


def cmd_kb_init(ns):
    _setup_path()
    from lib import knowledge_plane as kp
    res = kp.init_starter(ns.path, lang=ns.lang, mount_id=ns.id, name=ns.name, host="cli", index=not ns.no_index)
    if ns.json:
        print(json.dumps(res, ensure_ascii=False, indent=2, default=str))
        return 0 if res.get("ok") else 1
    if not res.get("ok"):
        print(f"初始化失败：{res.get('error')}")
        return 1
    print(f"主库：{res['path']}（挂载点 {res['mount']}，{'已登记进配置' if res['config_changed'] else '配置里已有，未改'}）")
    print(f"新建 {len(res['created'])} 个文件，跳过已存在的 {len(res['skipped'])} 个" + (f"：{', '.join(res['skipped'][:8])}" if res["skipped"] else ""))
    print(f"Git：{res['git']}" + (f"，提交 {res['commit']}" if res.get("commit") else ""))
    if res.get("golden_added"):
        print(f"回归题：补了 {res['golden_added']} 道起步样例")
    for m in res.get("missing_roles") or []:
        print(f"注意：{m['why']}——{m['fix']}")
    for line in res.get("next") or []:
        print(f"下一步：{line}")
    return 0


def cmd_surface(ns):
    _setup_path()
    from lib.tool_facade_surface import resolve_surface
    print(json.dumps(resolve_surface(), ensure_ascii=False, indent=2))


def cmd_tools(ns):
    mcp = _mcp()
    from lib.tool_facade_surface import apply_surface, instructions_for, surface_footprint
    from lib.host_integration.policy import READ_TOOLS, INBOX_WRITE_TOOLS
    mode = ns.mode or mcp._tool_surface()["mode"]
    tools = apply_surface(mcp._advertised_tool_list(), mode)
    if ns.governed:
        tools = [t for t in tools if t["name"] in READ_TOOLS | INBOX_WRITE_TOOLS]
    tools = mcp._with_verbose_option(tools)
    text = instructions_for(mode, mcp.GUIDANCE_INSTRUCTIONS)
    print(json.dumps({"mode": mode, "governed": ns.governed, "names": [t["name"] for t in tools],
                      "footprint": surface_footprint(tools, text)}, ensure_ascii=False, indent=2))


def _switch_mod():
    _setup_path()
    from lib import ep_switch_file
    return ep_switch_file


def cmd_switch(ns):
    """ep switch：读写 <状态根>/config/switches.env。进程环境里已有的键永远优先，这里只显示是否被覆盖。"""
    sf = _switch_mod()
    path = sf.switch_file_path()
    if path is None:
        print(f"开关文件层已被 {sf.OVERRIDE_ENV}=off 关闭")
        return 1
    if ns.action in ("set", "unset", "get") and not ns.key:
        print(f"ep switch {ns.action} 需要键名")
        return 2
    if ns.action == "set":
        if ns.value is None:
            print("ep switch set 需要键名和值")
            return 2
        try:
            res = sf.set_value(path, ns.key, ns.value)
        except ValueError as error:
            print(f"拒绝写入：{error}（只接受 EP_ / EVOLVING_PROFILE_ 开头的功能开关；密钥、连接串、地址、路径类的键或值一律不收）")
            return 2
        if ns.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(f"已写入 {res['key']}={res['value']}（原值：{res['previous'] if res['previous'] is not None else '无'}）")
            if res["backup"]:
                print(f"旧文件备份：{res['backup']}")
            if ns.key in os.environ and os.environ[ns.key] != ns.value:
                print(f"注意：当前进程环境里已有 {ns.key}={os.environ[ns.key]}，宿主或 LaunchAgent 显式设置的值优先，文件值在那些进程里不生效")
            print("新开的钩子进程与会话即读到；MCP 适配器、调度守护进程要重启后才读到")
        return 0
    if ns.action == "unset":
        res = sf.unset_value(path, ns.key)
        if ns.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(f"已删除 {ns.key}（原值 {res.get('previous')}）" if res["removed"] else f"文件里没有 {ns.key}，未改动")
            if res.get("backup"):
                print(f"旧文件备份：{res['backup']}")
        return 0
    report = sf.describe(path)
    if ns.action == "get":
        item = next((k for k in report["keys"] if k["key"] == ns.key), None)
        if ns.json:
            print(json.dumps(item, ensure_ascii=False, indent=2))
        elif item is None:
            print(f"文件里没有 {ns.key}" + (f"；进程环境里是 {os.environ[ns.key]}" if ns.key in os.environ else ""))
        else:
            print(item["file_value"] + (f"（进程环境里是 {item['env_value']}，环境优先）" if item["overridden_by_env"] else ""))
        return 0 if item is not None else 1
    if ns.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    state = {"read": "已读取", "missing": "文件不存在（该层未设置）", "unreadable": "读不了", "disabled": "已关闭"}
    print(f"开关文件：{report['path']}（{state.get(report['status'], report['status'])}）")
    for item in report["keys"]:
        note = ""
        if item["overridden_by_env"]:
            note = f"  <- 被进程环境覆盖（环境值 {item['env_value']}）"
        elif item["in_env"]:
            note = "  （环境里也是同值）"
        print(f"  {item['key']}={item['file_value']}{note}")
    if not report["keys"] and report["status"] == "read":
        print("  （没有生效的键）")
    for skip in report["skipped"]:
        print(f"  跳过第 {skip['line']} 行{(' ' + skip['key']) if skip['key'] else ''}：{skip['reason']}")
    return 0


def build_parser():
    parser = argparse.ArgumentParser(prog="ep", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", metavar="子命令")
    p = sub.add_parser("find", help="统一检索（同 ep_find）")
    p.add_argument("query", nargs="+"); p.add_argument("--kinds"); p.add_argument("--exhaustive", action="store_true")
    p.add_argument("--limit", type=int); p.add_argument("--json", action="store_true"); p.add_argument("--verbose", action="store_true")
    p.set_defaults(fn=cmd_find)
    p = sub.add_parser("read", help="按 id 读原文（同 ep_read）")
    p.add_argument("id"); p.add_argument("--section"); p.add_argument("--cursor")
    p.add_argument("--json", action="store_true"); p.add_argument("--verbose", action="store_true")
    p.set_defaults(fn=cmd_read)
    p = sub.add_parser("status", help="看现状（同 ep_status）")
    p.add_argument("topic", nargs="?"); p.add_argument("--check-id"); p.add_argument("--json", action="store_true")
    p.add_argument("--verbose", action="store_true"); p.set_defaults(fn=cmd_status)
    p = sub.add_parser("route", help="只看路由器判定"); p.add_argument("query", nargs="+"); p.set_defaults(fn=cmd_route)
    p = sub.add_parser("guide", help="记忆使用说明书 / 四入口契约（原 read_memory_instructions）")
    p.add_argument("--contract", action="store_true"); p.add_argument("--json", action="store_true"); p.set_defaults(fn=cmd_guide)
    p = sub.add_parser("ledger", help="知识库规则台账（原 kb_ledger 读）")
    p.add_argument("--action", default="read", choices=["read", "stale_refs"]); p.add_argument("--days", type=int, default=180)
    p.set_defaults(fn=cmd_ledger)
    p = sub.add_parser("reflect", help="知识库反思报告（原 kb_reflect）"); p.add_argument("--days", type=int, default=30)
    p.set_defaults(fn=cmd_reflect)
    p = sub.add_parser("kb-status", help="知识库状态（原 kb_status）"); p.set_defaults(fn=cmd_kb_status)
    p = sub.add_parser("kb-roles", help="只读：按角色解析出的元认知文档"); p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_kb_roles)
    p = sub.add_parser("kb-init", help="在空目录生成起步主库并登记为挂载点（幂等）")
    p.add_argument("path"); p.add_argument("--lang", default="zh", choices=["zh", "en"]); p.add_argument("--id"); p.add_argument("--name")
    p.add_argument("--no-index", action="store_true", help="先不建索引（下次检索时自动刷新）"); p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_kb_init)
    p = sub.add_parser("surface", help="当前宿主的工具暴露方式"); p.set_defaults(fn=cmd_surface)
    p = sub.add_parser("tools", help="列出工具与占用估算")
    p.add_argument("--mode", choices=["legacy", "both", "facade"]); p.add_argument("--governed", action="store_true")
    p.set_defaults(fn=cmd_tools)
    p = sub.add_parser("switch", help="EP 自有开关文件：list / get KEY / set KEY VALUE / unset KEY")
    p.add_argument("action", choices=["list", "get", "set", "unset"]); p.add_argument("key", nargs="?"); p.add_argument("value", nargs="?")
    p.add_argument("--json", action="store_true"); p.set_defaults(fn=cmd_switch)
    for name, (script, desc) in PASSTHROUGH.items():
        p = sub.add_parser(name, help=f"{desc}（转调 {script}）", add_help=False)
        p.add_argument("rest", nargs=argparse.REMAINDER)
        p.set_defaults(fn=None, script=script)
    return parser


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] != "switch":
        # 其他子命令走与 MCP / 钩子相同的实现，读同一份开关文件（ep switch 自己要看“环境是否覆盖”，不预先加载）
        _switch_mod().apply_once()
    if argv and argv[0] in PASSTHROUGH:
        script = HERE / PASSTHROUGH[argv[0]][0]
        return subprocess.call([sys.executable, str(script), *argv[1:]], cwd=str(HERE))
    parser = build_parser()
    ns = parser.parse_args(argv)
    if not getattr(ns, "fn", None):
        parser.print_help()
        return 0
    rc = ns.fn(ns)
    return rc if isinstance(rc, int) else 0


if __name__ == "__main__":
    sys.exit(main())
