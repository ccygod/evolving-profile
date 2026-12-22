"""Record failures the bridge survives, through the shared host-adapter/lib/quiet_failures.py.

This directory is installed apart from host-adapter, so the module is loaded by path; without it nothing is recorded."""
import importlib.util
from pathlib import Path


def _load():
    here = Path(__file__).resolve().parent
    for path in (here.parent / 'host-adapter' / 'lib' / 'quiet_failures.py',
                 here.parent / 'runtime' / 'host-adapter' / 'lib' / 'quiet_failures.py'):
        if path.is_file():
            try:
                spec = importlib.util.spec_from_file_location('ep_quiet_failures', path)
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                return module.note
            except Exception:  # ratchet: the recorder itself is broken, and the hook must still run
                continue
    return lambda where, exc, expected=(): None


note = _load()
