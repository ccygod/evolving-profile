import json, os, sys, tempfile, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import recall


# 宿主识别用到的全部环境变量；测试要和"跑测试的这台机器是不是在 Claude / Codex 里"无关
HOST_ENV = ("HINDSIGHT_AGENT_NAME", "EVOLVING_PROFILE_HOST_ID", "EVOLVING_PROFILE_AGENT_NAME", "CLAUDE_CODE_ENTRYPOINT",
            "CLAUDE_CODE_IS_COWORK", "CLAUDECODE", "CODEX_HOME", "CODEX_THREAD_ID", "CODEX_SANDBOX", "CODEX_CI")


class HostIdTest(unittest.TestCase):
    def row(self, env):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "ingress.jsonl"
            saved = {k: os.environ.pop(k) for k in HOST_ENV if k in os.environ}
            if env is not None:
                os.environ["HINDSIGHT_AGENT_NAME"] = env
            try:
                ok = recall.record_prompt_ingress({"promptIngressAuditPath": str(path)}, "测试提示词", "s-1", "/work", turn_id="t-1")
            finally:
                for k in HOST_ENV:
                    os.environ.pop(k, None)
                os.environ.update(saved)
            self.assertTrue(ok)
            return json.loads(path.read_text(encoding="utf-8").splitlines()[-1])

    def test_unset_env_is_unidentified_not_codex(self):        # 7.0 A6：拿不到标识就如实记，不再冒充 codex
        r = self.row(None)
        self.assertTrue(r["host_id"].startswith("unidentified:"), r["host_id"])
        self.assertNotEqual(r["host_id"], "codex")

    def test_desktop_env_is_recorded(self):
        r = self.row("claude-desktop")
        self.assertEqual(r["host_id"], "claude-desktop")

    def test_empty_env_is_unidentified_not_codex(self):
        self.assertTrue(self.row("")["host_id"].startswith("unidentified:"))

    def test_nothing_else_in_the_receipt_changed(self):
        r = self.row("claude-desktop")
        self.assertEqual(r["source"], "claude-desktop-userpromptsubmit")      # 来源标签随宿主走
        self.assertEqual((r["event"], r["session_id"], r["turn_id"], r["cwd"], r["prompt_origin"]),
                         ("prompt_ingress", "s-1", "t-1", "/work", "user_direct"))


if __name__ == "__main__":
    unittest.main()
