"""整份读改写的 JSON 状态文件：读不出来时不许当成空再写回去。

很多地方是“读 → 改 → 整份写回”，而读失败时返回空值。文件一旦损坏（写到一半断电、手工改漏一个逗号）
或一时读不出来，下一次保存就会用空底子覆盖掉全部内容，且没有任何报错。
- 只读场景用 read：照旧返回默认值，另外留一条记录。
- 要写回的场景用 read_for_update：文件不存在才用默认值；存在但读不出来就留一份副本并抛 StateUnreadable。
- write：先写临时文件再改名，读的一方不会看到半份。
"""
from __future__ import annotations

import copy
import datetime as _dt
import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any


class StateUnreadable(ValueError):
    """文件在、但读不出来。ValueError 的子类：现有接口会把它当成业务错误返回给调用方。"""


def _log(path: Path, error: Exception, action: str) -> None:
    try:
        root = Path(os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or Path.home() / ".evolving-profile") / "audit"
        root.mkdir(parents=True, exist_ok=True)
        row = {"at": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"), "file": str(path),
               "error": type(error).__name__, "action": action}
        with (root / "state-read-errors.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _load(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def read(path: Path, default: Any) -> Any:
    try:
        return _load(Path(path))
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as error:
        _log(Path(path), error, "default_used")
    return copy.deepcopy(default)


def read_for_update(path: Path, default: Any) -> Any:
    path = Path(path)
    try:
        return _load(path)
    except FileNotFoundError:
        return copy.deepcopy(default)
    except (OSError, ValueError) as error:
        kept = path.with_name(path.name + ".unreadable")
        try:
            if not kept.exists():
                shutil.copy2(path, kept)
        except OSError:
            pass
        _log(path, error, "write_refused")
        raise StateUnreadable(f"state_unreadable:{path.name} 读不出来（{type(error).__name__}），已停止写入以免覆盖；"
                              f"修好该文件或从备份还原后再试") from error


def write(path: Path, value: Any, *, indent: int | None = 2) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(value, fh, ensure_ascii=False, indent=indent)
            fh.flush()
            os.fsync(fh.fileno())
        if path.exists():
            shutil.copymode(path, tmp)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
