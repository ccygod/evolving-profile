#!/bin/sh
# One command for macOS and Linux: gets uv when it is missing, then runs scripts/install.py (see its --help).
set -eu
here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
PATH="$HOME/.local/bin:$PATH"
export PATH
if ! command -v uv >/dev/null 2>&1; then
  echo "正在安装 uv（Python 的安装工具，来自 astral.sh）"
  if ! curl -LsSf https://astral.sh/uv/install.sh | sh; then
    echo "uv 没有装上。检查网络或代理，或按 https://docs.astral.sh/uv/ 手动安装后重新运行。" >&2
    exit 1
  fi
fi
exec uv run --no-project --python 3.11 "$here/install.py" "$@"
