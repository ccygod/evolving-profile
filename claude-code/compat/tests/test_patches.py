import contextlib, io, os, sys, tempfile, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import desktop_compat_patches as P


class RetiredPatcherTest(unittest.TestCase):
    """EP 7.0：补丁脚本已退役，启动即报"已退役"并退出，且不改任何文件。"""

    def run_main(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = P.main(list(argv))
        return rc, out.getvalue()

    def test_check_and_apply_only_report_retirement(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(os.path.realpath(t))
            (root / "recall.py").write_text('row = {\n            "host_id": "codex",\n}\n', encoding="utf-8")
            before = (root / "recall.py").read_bytes()
            for cmd in ("check", "apply"):
                rc, out = self.run_main(cmd, "--adapter", str(root))
                self.assertEqual(rc, 0)
                self.assertIn("已退役", out)
            self.assertEqual((root / "recall.py").read_bytes(), before)
            self.assertEqual([p.name for p in root.iterdir()], ["recall.py"])     # 没有备份、没有 .new 文件

    def test_script_entry_exits_zero_without_arguments(self):
        import subprocess
        p = subprocess.run([sys.executable, "-I", str(Path(P.__file__))], capture_output=True, text=True, timeout=20)
        self.assertEqual(p.returncode, 0)
        self.assertIn("已退役", p.stdout)

    def test_no_live_caller_still_invokes_it(self):
        base = Path(P.__file__).resolve().parents[1]
        for rel in ("install.sh", "compat/run_tests.sh", "compat/ep_desktop_health.py"):
            text = (base / rel).read_text(encoding="utf-8")
            self.assertNotIn("desktop_compat_patches.py apply", text, rel)
            self.assertNotIn("desktop_compat_patches.py check", text, rel)
            self.assertNotIn("import desktop_compat_patches", text, rel)


if __name__ == "__main__":
    unittest.main()
