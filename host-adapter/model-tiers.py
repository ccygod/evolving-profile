#!/usr/bin/env python3
"""宿主模型能力分档命令行（EP 7.0 J15/J16）。

  model-tiers.py tier <模型标识>              四层裁决结果（档、依据哪一层、何时定的）与该档投递参数
  model-tiers.py normalize <模型标识>         规范化后的标识
  model-tiers.py section                      生成 recall-policy.json 的 delivery.model_tiers 段（JSON，不写文件）
  model-tiers.py refresh-prior [--from-file 名=路径 ...] [--dry-run]
                                              抓榜单并解析（默认源全关；--from-file 用本地文件代替联网，供核实解析器）
  model-tiers.py passive-stats [--since ISO]  结果信号表 + 回执轨迹的被动统计（只读），含各模型样本量
  model-tiers.py calibrate --model <id> [--offline-results f.json] [--write-variants 目录]
                                              本机对照：离线各档对比（需评测结果）+ 被动统计 + 建议
  model-tiers.py review [--no-write]          每月复测：建议调档清单；review.auto_apply 默认关，只写状态文件

状态写入 <状态根>/model-tiers/（EVOLVING_PROFILE_STATE_ROOT 可改）。本命令不改任何配置文件。

定时任务（launchd，样例，不安装）：用 `model-tiers.py plist` 打印。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
for _p in (str(HERE), str(HERE / "lib")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from lib import model_tiers as mt  # noqa: E402

PLIST = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.evolving-profile.model-tiers-monthly</string>
  <key>ProgramArguments</key><array>
    <string>/ABS/PATH/TO/python3</string>
    <string>/ABS/PATH/TO/host-adapter/model-tiers.py</string>
    <string>monthly</string>
  </array>
  <key>StartCalendarInterval</key><dict><key>Day</key><integer>1</integer><key>Hour</key><integer>4</integer><key>Minute</key><integer>30</integer></dict>
  <key>StandardOutPath</key><string>/ABS/PATH/TO/state/model-tiers/launchd.out.log</string>
  <key>StandardErrorPath</key><string>/ABS/PATH/TO/state/model-tiers/launchd.err.log</string>
  <key>RunAtLoad</key><false/>
</dict></plist>
"""


def _dump(value) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", help="model-tiers.json 路径，默认仓库 config/")
    ap.add_argument("--state-root", help="状态根，默认 EVOLVING_PROFILE_STATE_ROOT 或 ~/.evolving-profile")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("tier", "normalize"):
        sub.add_parser(name).add_argument("model")
    sub.add_parser("section")
    rp = sub.add_parser("refresh-prior")
    rp.add_argument("--from-file", action="append", default=[], help="来源名=本地文件，代替联网")
    rp.add_argument("--dry-run", action="store_true", help="只解析与比较，不写快照")
    ps = sub.add_parser("passive-stats")
    ps.add_argument("--since")
    cp = sub.add_parser("calibrate")
    cp.add_argument("--model", required=True)
    cp.add_argument("--offline-results", help='JSON：{"strong":{"hit":..,"total":..,"chars":..,"items":..},...}')
    cp.add_argument("--write-variants", help="把各档的 recall-policy 副本写到该目录，供评测运行器逐档跑")
    rv = sub.add_parser("review")
    rv.add_argument("--no-write", action="store_true")
    sub.add_parser("monthly", help="refresh-prior 然后 review（定时任务入口）")
    sub.add_parser("plist", help="打印 launchd 定时任务样例")
    args = ap.parse_args(argv)

    cfg = mt.load_config(args.config)
    root = args.state_root

    if args.cmd == "normalize":
        print(mt.normalize_model_id(args.model, cfg))
    elif args.cmd == "tier":
        _dump({"verdict": mt.tier_for(args.model, config=cfg, root=root), "delivery": mt.delivery_for_model(args.model, config=cfg, root=root)})
    elif args.cmd == "section":
        _dump(mt.model_tiers_section(cfg, root))
    elif args.cmd == "refresh-prior":
        files = dict(item.split("=", 1) for item in args.from_file)
        fetcher = (lambda source: Path(files[source["name"]]).read_text(encoding="utf-8")) if files else None
        if files:
            cfg = json.loads(json.dumps(cfg))
            cfg.setdefault("prior", {})["enabled"] = True
            for source in cfg["prior"].get("sources", []):
                source["enabled"] = source["name"] in files
        _dump(mt.refresh_prior(config=cfg, root=root, fetcher=fetcher, write=not args.dry_run))
    elif args.cmd == "passive-stats":
        _dump(mt.passive_stats(root, config=cfg, since=args.since))
    elif args.cmd == "calibrate":
        out = {"model": mt.normalize_model_id(args.model, cfg)}
        if args.write_variants:
            folder = Path(args.write_variants)
            folder.mkdir(parents=True, exist_ok=True)
            for tier, policy in mt.offline_policy_variants(cfg).items():
                (folder / f"recall-policy.{tier}.json").write_text(json.dumps(policy, ensure_ascii=False, indent=2), encoding="utf-8")
            out["variants_written"] = str(folder)
        if args.offline_results:
            out["offline"] = mt.compare_offline(json.loads(Path(args.offline_results).read_text(encoding="utf-8")))
        out["recommendation"] = mt.recommend_for_model(args.model, config=cfg, root=root)
        out["scope_note"] = "离线对照只测检索命中（不经宿主模型）；模型相关结论只来自被动统计，样本不足时一律 keep。"
        _dump(out)
    elif args.cmd == "review":
        _dump(mt.review(config=cfg, root=root, write=not args.no_write))
    elif args.cmd == "monthly":
        prior = mt.refresh_prior(config=cfg, root=root)
        _dump({"prior": prior, "review": mt.review(config=cfg, root=root)})
    elif args.cmd == "plist":
        print(PLIST)
    return 0


if __name__ == "__main__":
    sys.exit(main())
