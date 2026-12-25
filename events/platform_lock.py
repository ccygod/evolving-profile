"""The one file-lock implementation (guidance/ep_platform_lock.py), for the event modules.

They lie beside ``guidance`` in the repository and beside ``runtime`` in an installation.
"""
import importlib.util
from pathlib import Path

_base = Path(__file__).resolve().parents[1]
_path = next(p for p in (_base / "guidance" / "ep_platform_lock.py", _base / "runtime" / "guidance" / "ep_platform_lock.py")
             if p.is_file())
_spec = importlib.util.spec_from_file_location("ep_platform_lock", _path)
_module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_module)
LOCK_EX, LOCK_NB, LOCK_UN, flock = _module.LOCK_EX, _module.LOCK_NB, _module.LOCK_UN, _module.flock
