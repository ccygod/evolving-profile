#!/usr/bin/env python3
"""方法论质量五项度量（I11）：有它没它的差值、跨项目复用率、不误伤邻近题、规则密度、可追溯。输出 JSON，看板另做。

  kb-method-quality.py [--days 90]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--days", type=int, default=90)
    a = ap.parse_args(argv)
    from lib import knowledge_plane as kp
    from lib import kb_governance as gov
    print(json.dumps(gov.method_quality(kp, a.days), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
