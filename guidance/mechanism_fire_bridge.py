"""机制触发计数的小桥：给不在 host-adapter/ 里的代码（events/、guidance/）用。

实现只有一份：host-adapter/lib/mechanism_fires.py。这两个目录与 host-adapter/ 分开安装，所以按路径加载
（做法同 ep_switch_loader.py）；进程里已经导入过就直接用那一份。加载不到、出错都静默：
记触发次数永远不能影响被记的那段逻辑。events/ 与 guidance/ 各有一份相同的本文件。
"""
from __future__ import annotations

import os
import sys

_MODULE = None


def _load():
    global _MODULE
    if _MODULE is not None:
        return _MODULE
    for name in ("lib.mechanism_fires", "mechanism_fires"):
        found = sys.modules.get(name)
        if found is not None and hasattr(found, "fire"):
            _MODULE = found
            return found
    here = os.path.dirname(os.path.abspath(__file__))
    root = os.path.expanduser(os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or "~/.evolving-profile")
    tail = ("host-adapter", "lib", "mechanism_fires.py")
    for path in (os.path.join(here, "..", *tail), os.path.join(here, "..", "runtime", *tail), os.path.join(root, "runtime", *tail)):
        if os.path.isfile(path):
            import importlib.util
            spec = importlib.util.spec_from_file_location("mechanism_fires_bridge", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            if hasattr(module, "fire"):  # 旧版没有 fire：当作没有
                _MODULE = module
                return module
    _MODULE = False
    return False


def fire(mechanism_id: str, changed: bool | None = None, *, host: str | None = None) -> None:
    try:
        module = _load()
        if module:
            module.fire(mechanism_id, changed, host=host)
    except Exception as exc:  # noqa: BLE001
        note = getattr(_MODULE, "_note_quiet", None)
        if note:
            note("mechanism_fire_bridge.fire", exc)
