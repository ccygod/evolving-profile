"""进程生效检查：伪造的进程表与文件时间，不碰真实进程。"""
import json
import os
import plistlib
import sys
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parent))
import process_freshness as pf

NOW = 1_800_000_000.0
START = NOW - 7 * 86400          # 进程七天前启动
OLD = START - 3600               # 文件在进程启动前
NEW = NOW - 3600                 # 文件在进程启动后


def touch(path: Path, mtime: float, text="x = 1\n"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    os.utime(path, (mtime, mtime))
    return path


class FakeProbe:
    def __init__(self, pids=None, procs=None):
        self.pids, self.procs = pids or {}, procs or []

    def launchctl_pids(self):
        return self.pids

    def processes(self):
        return self.procs


class Layout:
    """一套仿真的状态目录：runtime/{api,host-adapter,guidance,controller,ham-os}、bin 启动脚本、LaunchAgents。"""

    def __init__(self, tmp: Path):
        self.home = tmp
        self.state = tmp / ".evolving-profile"
        self.rt = self.state / "runtime"
        self.agents = tmp / "Library" / "LaunchAgents"
        self.agents.mkdir(parents=True)
        (self.state / "bin").mkdir(parents=True)
        for rel in ("api/evolving_profile_api/main.py", "api/evolving_profile_api/engine/search.py", "host-adapter/lib/a.py",
                    "host-adapter/lib/host_integration/policy.py", "host-adapter/evolving_profile_controller_mcp.py",
                    "guidance/mcp_runtime.py", "controller/controller.py", "ham-os/ham/adapter.py", "status/server.py"):
            touch(self.rt / rel, OLD)
        self.env_file = touch(self.state / "profiles" / "api.env", OLD, "A=1\n")
        self.api_launcher = touch(self.state / "bin" / "api.zsh", OLD, f'''#!/bin/zsh
EP_ROOT="{self.rt}"
set -a
source {self.env_file}
set +a
export PYTHONPATH="$EP_ROOT/api${{PYTHONPATH:+:$PYTHONPATH}}"
exec "$EP_ROOT/python-3.11/bin/python" -m evolving_profile_api.main --port 1
''')
        self.mcp_launcher = touch(self.state / "bin" / pf.MCP_LAUNCHER, OLD, f'''#!/bin/zsh
EP_RUNTIME="{self.rt}"
export EVOLVING_PROFILE_GUIDANCE_SRC="$EP_RUNTIME/guidance"
export PYTHONPATH="$EP_RUNTIME/host-adapter:$EP_RUNTIME/guidance:$EP_RUNTIME/controller:$EP_RUNTIME/ham-os${{PYTHONPATH:+:$PYTHONPATH}}"
exec "$EP_RUNTIME/python-3.11/bin/python" "$EP_RUNTIME/host-adapter/{pf.MCP_SCRIPT}"
''')
        self.status_launcher = touch(self.state / "bin" / "status.zsh", OLD, f'''#!/bin/zsh
EP_RUNTIME="{self.rt}"
export PYTHONPATH="$EP_RUNTIME/status:$EP_RUNTIME/host-adapter${{PYTHONPATH:+:$PYTHONPATH}}"
exec "$EP_RUNTIME/python-3.11/bin/python" "$EP_RUNTIME/status/server.py"
''')
        self.plist("api-shadow", ["/bin/zsh", str(self.api_launcher)], OLD)
        self.plist("status-shadow", ["/bin/zsh", str(self.status_launcher)], OLD)

    def plist(self, name, args, mtime, env=None, workdir=None):
        path = self.agents / f"com.evolving-profile.{name}.plist"
        data = {"Label": f"com.evolving-profile.{name}", "ProgramArguments": args}
        if env:
            data["EnvironmentVariables"] = env
        if workdir:
            data["WorkingDirectory"] = workdir
        path.write_bytes(plistlib.dumps(data))
        os.utime(path, (mtime, mtime))
        return path

    def run(self, probe):
        return pf.collect(probe, agents_dir=self.agents, state_root=self.state, home=self.home, now=NOW)


def by_name(report, name):
    return next(p for p in report["processes"] if p["name"] == name)


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.lay = Layout(Path(self._tmp.name))
        self.probe = FakeProbe({"com.evolving-profile.api-shadow": 11, "com.evolving-profile.status-shadow": 12},
                               [{"pid": 11, "start": START, "command": "x"}, {"pid": 12, "start": START, "command": "y"}])

    def test_everything_older_than_the_process_is_fine(self):
        report = self.lay.run(self.probe)
        self.assertEqual((report["checked"], report["stale"], report["possible"]), (2, 0, 0))
        self.assertTrue(all(p["status"] == "ok" and p["fix"] is None for p in report["processes"]))

    def test_newer_package_file_marks_service_stale_with_fix(self):
        touch(self.lay.rt / "api/evolving_profile_api/engine/search.py", NEW)
        api = by_name(self.lay.run(self.probe), "api-shadow")
        self.assertEqual(api["status"], "stale")
        finding = api["findings"][0]
        self.assertEqual((finding["kind"], finding["scope"]), ("code", "primary"))
        self.assertTrue(finding["file"].endswith("engine/search.py"))
        self.assertAlmostEqual(finding["newer_by_seconds"], NEW - START, delta=1)
        self.assertEqual(api["fix"], 'launchctl kickstart -k "gui/$(id -u)/com.evolving-profile.api-shadow"')

    def test_test_files_and_pycache_do_not_count(self):
        touch(self.lay.rt / "api/evolving_profile_api/test_x.py", NEW)
        touch(self.lay.rt / "api/evolving_profile_api/__pycache__/m.py", NEW)
        touch(self.lay.rt / "api/evolving_profile_api/data.json", NEW)
        self.assertEqual(self.lay.run(self.probe)["stale"], 0)

    def test_newer_env_file_launcher_and_plist_are_config_findings(self):
        touch(self.lay.env_file, NEW, "A=2\n")
        touch(self.lay.status_launcher, NEW, self.lay.status_launcher.read_text())
        api, status = by_name(self.lay.run(self.probe), "api-shadow"), by_name(self.lay.run(self.probe), "status-shadow")
        self.assertEqual([(f["kind"], f["scope"]) for f in api["findings"]], [("config", "env_file")])
        self.assertEqual([(f["kind"], f["scope"]) for f in status["findings"]], [("config", "launcher")])
        os.utime(self.lay.agents / "com.evolving-profile.api-shadow.plist", (NEW, NEW))
        self.assertIn("plist", [f["scope"] for f in by_name(self.lay.run(self.probe), "api-shadow")["findings"]])

    def test_dependency_directory_is_only_possible(self):
        touch(self.lay.rt / "host-adapter/lib/a.py", NEW)
        status = by_name(self.lay.run(self.probe), "status-shadow")
        self.assertEqual(status["status"], "possible")
        self.assertEqual(status["findings"][0]["scope"], "dependency")
        report = self.lay.run(self.probe)
        self.assertEqual((report["stale"], report["possible"]), (0, 1))

    def test_module_service_checks_package_dir_not_whole_source_root(self):
        repo = self.lay.home / "src"
        touch(repo / "v6/daemon.py", OLD)
        touch(repo / "api/other.py", NEW)             # 源码根下别的目录不算
        self.lay.plist("v6-daemon", [str(self.lay.rt / "python/bin/python"), "-m", "v6.daemon"], OLD, env={"PYTHONPATH": str(repo)}, workdir=str(repo))
        probe = FakeProbe({"com.evolving-profile.v6-daemon": 13}, [{"pid": 13, "start": START, "command": "d"}])
        self.assertEqual(self.lay.run(probe)["stale"], 0)
        touch(repo / "v6/bridge.py", NEW)
        report = self.lay.run(probe)
        self.assertEqual(by_name(report, "v6-daemon")["status"], "stale")

    def test_node_service_checks_working_directory(self):
        site = self.lay.home / "site"
        touch(site / "server.js", OLD)
        touch(site / "node_modules/x/index.js", NEW)   # node_modules 不扫
        self.lay.plist("console", ["/usr/bin/node", "server.js"], OLD, workdir=str(site))
        probe = FakeProbe({"com.evolving-profile.console": 14}, [{"pid": 14, "start": START, "command": "n"}])
        self.assertEqual(by_name(self.lay.run(probe), "console")["status"], "ok")
        touch(site / "server.js", NEW)
        self.assertEqual(by_name(self.lay.run(probe), "console")["status"], "stale")

    def test_services_without_a_pid_are_listed_not_checked(self):
        report = self.lay.run(FakeProbe({"com.evolving-profile.api-shadow": 11}, [{"pid": 11, "start": START, "command": "x"}]))
        self.assertEqual(report["checked"], 1)
        self.assertEqual(report["services_not_running"], ["status-shadow"])

    def test_service_running_straight_from_a_git_checkout_is_reported_with_branch_and_commit(self):
        """复审 B8：守护进程直接从源码仓运行时，换分支或合并就会改变它下次重启加载的代码；要把这个事实列出来。"""
        repo = self.lay.home / "src-repo"
        (repo / ".git").mkdir(parents=True)
        touch(repo / "v6" / "daemon.py", OLD)
        launcher = touch(self.lay.state / "bin" / "v6.zsh", OLD, f'#!/bin/zsh\nexport PYTHONPATH="{repo}/v6"\nexec python3 {repo}/v6/daemon.py\n')
        self.lay.plist("v6-daemon", ["/bin/zsh", str(launcher)], OLD)
        probe = FakeProbe({**self.probe.pids, "com.evolving-profile.v6-daemon": 13}, self.probe.procs + [{"pid": 13, "start": START, "command": "z"}])
        report = pf.collect(probe, agents_dir=self.lay.agents, state_root=self.lay.state, home=self.lay.home, now=NOW,
                            git_info=lambda root: {"branch": "feature-x", "commit": "abc1234", "dirty": False})
        row = by_name(report, "v6-daemon")
        self.assertEqual(row["source_checkout"]["branch"], "feature-x")
        self.assertEqual(row["source_checkout"]["commit"], "abc1234")
        self.assertTrue(row["source_checkout"]["root"].endswith("src-repo"))
        self.assertEqual([s["name"] for s in report["source_checkout_services"]], ["v6-daemon"])
        self.assertIsNone(by_name(report, "api-shadow")["source_checkout"])  # 运行副本不在 git 仓里
        self.assertIn("源码仓", pf.render_text(report))
        self.assertIn("feature-x", pf.render_text(report))

    def test_text_and_json_render(self):
        touch(self.lay.rt / "api/evolving_profile_api/main.py", NEW)
        report = self.lay.run(self.probe)
        text = pf.render_text(report)
        self.assertIn("未生效", text)
        self.assertIn("launchctl kickstart", text)
        json.dumps(report, ensure_ascii=False)
        self.assertNotIn(str(self.lay.home), json.dumps(report))     # 家目录缩成 ~


class McpTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.lay = Layout(Path(self._tmp.name))
        script = self.lay.rt / "host-adapter" / pf.MCP_SCRIPT
        self.cmd = f"{self.lay.rt}/python-3.11/bin/python {script}"
        self.proc = {"pid": 21, "start": START, "command": self.cmd}

    def mcp(self):
        report = self.lay.run(FakeProbe(procs=[self.proc]))
        self.assertEqual(report["checked"], 1)
        return report["processes"][0]

    def kinds(self, entry):
        return {(f["kind"], f["scope"], f["severity"]) for f in entry["findings"]}

    def test_clean_adapter(self):
        self.assertEqual(self.mcp()["status"], "ok")

    def test_covered_code_change_is_pending_hot_reload_not_stale(self):
        touch(self.lay.rt / "host-adapter/lib/a.py", NEW)
        entry = self.mcp()
        self.assertEqual(entry["status"], "pending_hot_reload")
        self.assertEqual(self.kinds(entry), {("code", "hot_reload_covered", "pending_hot_reload")})
        self.assertIsNone(entry["fix"])

    def test_hot_reload_after_the_change_clears_it(self):
        touch(self.lay.rt / "host-adapter/lib/a.py", NEW)
        log = self.lay.state / pf.RELOAD_LOG
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(json.dumps({"at": pf._iso(NEW + 60), "pid": 21}) + "\n", encoding="utf-8")
        entry = self.mcp()
        self.assertEqual(entry["status"], "ok")
        self.assertIsNotNone(entry["last_hot_reload_at"])

    def test_code_outside_the_fingerprint_is_stale(self):
        touch(self.lay.rt / "host-adapter/lib/host_integration/other.py", NEW)
        entry = self.mcp()
        self.assertEqual(entry["status"], "stale")
        self.assertIn(("code", "not_hot_reloaded", "stale"), self.kinds(entry))
        self.assertIn("宿主重连", entry["fix"])

    def test_launcher_change_is_env_stale_even_after_a_reload(self):
        touch(self.lay.mcp_launcher, NEW, self.lay.mcp_launcher.read_text())
        log = self.lay.state / pf.RELOAD_LOG
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(json.dumps({"at": pf._iso(NEW + 60), "pid": 21}) + "\n", encoding="utf-8")
        entry = self.mcp()
        self.assertEqual(entry["status"], "stale")
        self.assertEqual(self.kinds(entry), {("env", "launcher", "stale")})

    def test_tool_catalog_is_judged_against_process_start_not_reload(self):
        touch(self.lay.rt / "host-adapter" / pf.MCP_SCRIPT, NEW)
        log = self.lay.state / pf.RELOAD_LOG
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(json.dumps({"at": pf._iso(NEW + 60), "pid": 21}) + "\n", encoding="utf-8")
        entry = self.mcp()
        self.assertEqual(self.kinds(entry), {("tools", "tool_catalog", "stale")})   # 代码已热重载，工具清单不会

    def test_dependency_dirs_are_possible(self):
        touch(self.lay.rt / "controller/controller.py", NEW)
        entry = self.mcp()
        self.assertEqual(entry["status"], "possible")

    def test_non_adapter_python_processes_are_ignored(self):
        report = self.lay.run(FakeProbe(procs=[{"pid": 5, "start": START, "command": "/usr/bin/python3 other.py"},
                                               {"pid": 6, "start": START, "command": f"/bin/zsh {self.lay.state}/bin/{pf.MCP_LAUNCHER}"}]))
        self.assertEqual(report["checked"], 0)


class ParseTests(unittest.TestCase):
    def test_ps_lstart_parsing(self):
        rows = pf.parse_ps("  839 Fri Dec 18 03:35:00 2026     postgres: x\n 4939 Tue Dec  8 01:02:03 2026  /bin/python a b\nnoise\n")
        self.assertEqual([r["pid"] for r in rows], [839, 4939])
        self.assertEqual(rows[1]["command"], "/bin/python a b")
        self.assertEqual(time.localtime(rows[1]["start"]).tm_mday, 8)

    def test_variable_expansion(self):
        v = {"A": "/a", "PYTHONPATH": "/old"}
        self.assertEqual(pf.expand("$A/x:${A}/y${PYTHONPATH:+:$PYTHONPATH}", v), "/a/x:/a/y:/old")
        self.assertEqual(pf.expand("${NOPE:-fallback}${NOPE:+x}", v), "fallback")


if __name__ == "__main__":
    unittest.main()
