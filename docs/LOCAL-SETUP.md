# Working on the source / 从源码开发

To **use** EP, run the installer: [DEPLOYMENT.md](DEPLOYMENT.md). 只想使用请看[安装说明](DEPLOYMENT-中文.md)。

Changes in a checkout take effect after running the same installer again: it replaces the programs in
`~/.evolving-profile`, keeps the data, and rebuilds the console only when its source changed.
改完源码后重新运行安装命令即可生效：只替换程序，数据保留，网页源码没变就不重编。

To try a change without touching your own installation, give it another home folder; taken ports move by themselves:
不想动自己正在用的那套，就换一个家目录试，端口会自动避开：

```bash
HOME=/tmp/ep-try ./scripts/install.sh --yes --no-autostart --hosts none
HOME=/tmp/ep-try /tmp/ep-try/.evolving-profile/bin/ep stop
```

Checks / 检查：

```bash
uv run --project api --extra test pytest v6/tests -q      # installer, supervisor, scheduler
HOME=/tmp/ep-try python3 scripts/verify-install.py --throwaway   # writes made-up memories: test HOME only
```

`.github/workflows/install.yml` does the whole installation on clean macOS, Ubuntu and Windows machines.
