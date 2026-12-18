#!/usr/bin/env python3
"""进程生效检查入口：常驻服务与 MCP 适配器进程是否加载了磁盘上最新的代码与配置（只读，不重启）。

  process-freshness.py [--json] [--strict] [--agents-dir DIR] [--state-root DIR]

逻辑在 status/process_freshness.py（状态服务的 /api/ep7/freshness 用同一份）。--strict：有"未生效"进程时退出码 1。
"""
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
for candidate in (HERE.parent / "status", HERE.parent.parent / "status", HERE / "status"):
    if (candidate / "process_freshness.py").is_file():
        sys.path.insert(0, str(candidate))
        break

import process_freshness  # noqa: E402

if __name__ == "__main__":
    sys.exit(process_freshness.main())
