#!/usr/bin/env python3
"""只读：列出配置文件里"键名在代码里一次都没出现"的键（死配置候选）。

字面匹配只是线索不是证明：代码可能拼接键名、读的是别处的同名键，或读取方在仓库之外（例如状态目录 bin/）。
所以把读取方目录都传进来（可重复 --src），命中 0 次才列出。不改任何文件。

  dead-config-scan.py --config ~/.evolving-profile/memory-contract-v5.json --src controller --src host-adapter [--json]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

SUFFIXES = (".py", ".js", ".mjs", ".ts", ".tsx", ".zsh", ".sh", ".json")


def read_sources(dirs) -> str:
    chunks = []
    for directory in dirs:
        for root, names, files in os.walk(directory):
            names[:] = [n for n in names if n not in ("node_modules", "__pycache__", ".git")]
            for name in files:
                if (name.endswith(SUFFIXES) or "." not in name) and not name.startswith("test_"):
                    try:
                        chunks.append(Path(root, name).read_text(encoding="utf-8", errors="ignore"))
                    except OSError:
                        pass
    return "\n".join(chunks)


def walk(node, path=""):
    if isinstance(node, dict):
        for key, value in node.items():
            yield f"{path}/{key}", key, value
            yield from walk(value, f"{path}/{key}")


def dead_keys(config: dict, source_text: str) -> list[dict]:
    seen, out = set(), []
    for path, key, value in walk(config):
        if key in seen:
            continue
        seen.add(key)
        if not re.search(r"(?<![A-Za-z0-9_])" + re.escape(key) + r"(?![A-Za-z0-9_])", source_text):
            out.append({"key_path": path, "value_preview": json.dumps(value, ensure_ascii=False)[:60]})
    return out


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", action="append", required=True, type=Path)
    p.add_argument("--src", action="append", required=True, type=Path)
    p.add_argument("--json", action="store_true")
    a = p.parse_args(argv)
    text = read_sources(a.src)
    result = {str(c): dead_keys(json.loads(c.expanduser().read_text(encoding="utf-8")), text) for c in a.config}
    if a.json:
        print(json.dumps(result, ensure_ascii=False, indent=1))
    else:
        for config, rows in result.items():
            print(f"{config}: {len(rows)} 个键无读取方")
            for row in rows:
                print(f"  {row['key_path']}  {row['value_preview']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
