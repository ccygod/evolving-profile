#!/bin/sh
# One command for macOS and Linux: gets uv when it is missing, then runs scripts/install.py (see its --help).
set -eu
here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
own="$HOME/.local/share/evolving-profile-uv"
PATH="$HOME/.local/bin:$own/bin:$PATH"
export PATH
cn=
for option in "$@"; do
  case "$option" in cn|--mirror=cn) cn=yes ;; esac
done
if [ -n "$cn" ]; then  # uv fetches Python from GitHub otherwise; it checks the file either way
  UV_PYTHON_INSTALL_MIRROR=${UV_PYTHON_INSTALL_MIRROR:-https://registry.npmmirror.com/-/binary/python-build-standalone}
  export UV_PYTHON_INSTALL_MIRROR
fi
uv_from_pypi() {  # for computers that have a Python 3 but cannot reach astral.sh
  python3 -m venv "$own" >/dev/null 2>&1 &&
    "$own/bin/python" -m pip install -q ${cn:+-i https://pypi.tuna.tsinghua.edu.cn/simple} uv
}
if ! command -v uv >/dev/null 2>&1; then
  echo "正在安装 uv（Python 的安装工具，来自 astral.sh）"
  if [ -n "$cn" ] && uv_from_pypi; then :
  elif (curl -LsSf --connect-timeout 20 https://astral.sh/uv/install.sh | sh) && command -v uv >/dev/null 2>&1; then :
  elif uv_from_pypi; then :
  else
    echo "uv 没有装上。检查网络或代理，或按 https://docs.astral.sh/uv/ 手动安装后重新运行。" >&2
    exit 1
  fi
fi
exec uv run --no-project --python 3.11 "$here/install.py" "$@"
