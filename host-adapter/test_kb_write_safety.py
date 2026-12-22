"""知识库写入：两个进程同时提案、采纳到一半被杀、Git 锁残留，都不能丢修订或永久卡住。"""
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
RULES = "meta/规则.md"


def git(root, *args):
    return subprocess.run(["git", "-c", "core.quotePath=false", "-C", str(root), *args], capture_output=True, text=True, check=True).stdout


@pytest.fixture
def vault(tmp_path):
    root = tmp_path / "vault"
    for d in ("wiki", "inbox/rejected", "meta"):
        (root / d).mkdir(parents=True)
    (root / RULES).write_text("---\nid: kb-meta-900\ntype: rule\nstatus: active\nsources: []\n---\n# 规则\n\n## 条目\n\n"
                              + "".join(f"- [r-{i:02d}] 第 {i} 条规则的原始内容写在这里。\n" for i in range(1, 9)), encoding="utf-8")
    git(root, "init", "-q")
    git(root, "config", "user.email", "t@example.invalid")
    git(root, "config", "user.name", "t")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "init")
    run(tmp_path, "cfg = kp.load_config()\n"
        "cfg['mounts'] = [{'id': 'tv', 'name': 'tv', 'path': sys.argv[1], 'role': 'primary', 'enabled': True,"
        " 'include': ['**/*.md'], 'exclude': [], 'readonly_dirs': ['raw/'], 'health_cmd': ''}]\n"
        "cfg['retrieval']['vector_enabled'] = False\n"
        "cfg['governance']['dedupe_enabled'] = False\n"
        "assert kp.config_set(cfg)['ok']\nkp.index_build(full=True, vectors=False)", root)
    return root


def spawn(tmp_path, code, *args):
    head = f"import json, os, signal, sys, time\nsys.path.insert(0, {str(HERE)!r})\nimport lib.knowledge_plane as kp\n"
    return subprocess.Popen([sys.executable, "-c", head + code, *map(str, args)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            env={**os.environ, "EVOLVING_PROFILE_STATE_ROOT": str(tmp_path / "state")})


def run(tmp_path, code, *args):
    p = spawn(tmp_path, code, *args)
    out, err = p.communicate(timeout=90)
    assert p.returncode == 0, err[-2000:]
    return out


NARROW = ("r = kp.dispatch('propose', dict(title='修订 '+sys.argv[1], body='收窄这一条的理由写在这里，足够长。', host='claude', target_kb_id='kb-meta-900',"
          " explain='讲解'*200, ops=[{'op':'NARROW','id':sys.argv[1],'text':'改后的 '+sys.argv[1]+' 内容。'}]))\n"
          "print(json.dumps(r, ensure_ascii=False))")
NEW = ("r = kp.dispatch('propose', dict(title='新知识 '+sys.argv[1], body='这是一条足够长的新知识正文，编号 '+sys.argv[1], host='claude'))\n"
       "print(json.dumps(r, ensure_ascii=False))")


def test_parallel_rule_patches_all_survive(tmp_path, vault):
    ids = [f"r-0{i}" for i in range(1, 6)]
    procs = [spawn(tmp_path, NARROW, i) for i in ids]
    outs = [p.communicate(timeout=120) for p in procs]
    results = [json.loads(o) for o, e in outs if o.strip()]
    assert len(results) == len(ids), [e[-600:] for _, e in outs]
    text = (vault / RULES).read_text(encoding="utf-8").split("## 历史")[0]
    print(results)
    assert [i for i in ids if f"改后的 {i} 内容" not in text] == []
    assert all(r.get("ok") and r.get("applied") for r in results), results
    assert git(vault, "status", "--short") == ""


def test_parallel_new_documents_get_distinct_ids(tmp_path, vault):
    procs = [spawn(tmp_path, NEW, i) for i in range(5)]
    outs = [p.communicate(timeout=120) for p in procs]
    results = [json.loads(o) for o, e in outs if o.strip()]
    assert len(results) == 5, [e[-600:] for _, e in outs]
    found = [next(l for l in f.read_text(encoding="utf-8").splitlines() if l.startswith("id:")) for f in (vault / "wiki").glob("*.md")]
    assert len(found) == 5 and len(set(found)) == 5, (found, results)
    assert all(r.get("ok") and r.get("applied") for r in results), results
    assert git(vault, "status", "--short") == ""


def test_patch_held_back_by_a_busy_repo_is_replayed_on_the_current_text(tmp_path, vault):
    """提案先进了 inbox、没能立刻生效，期间别的修订已合入：再生效时不能用旧底稿盖掉它。"""
    run(tmp_path, "c = kp.load_config(); c['write']['auto_accept'] = False; assert kp.config_set(c)['ok']\n" + NARROW, "r-01")
    run(tmp_path, NARROW, "r-02")
    out = run(tmp_path, "c = kp.load_config(); c['write']['auto_accept'] = True; assert kp.config_set(c)['ok']\n"
                        "print(json.dumps(kp.inbox_autoapply()))")
    assert len(json.loads(out)["applied"]) == 2, out
    text = (vault / RULES).read_text(encoding="utf-8").split("## 历史")[0]
    assert "改后的 r-01 内容" in text and "改后的 r-02 内容" in text


@pytest.mark.parametrize("kind,arg,point", [("NEW", "7", "archive"), ("NARROW", "r-03", "archive"), ("NARROW", "r-03", "write"),
                                            ("NEW", "7", "write"), ("NARROW", "r-03", "committed")])
def test_killed_halfway_through_accepting_finishes_later(tmp_path, vault, kind, arg, point):
    """archive：原件已删、还没提交；write：目标已写、原件还在；committed：提交完、收尾前。"""
    patch = {"archive": "orig = kp._archive_note\nkp._archive_note = lambda *a, **k: (orig(*a, **k), os.kill(os.getpid(), signal.SIGKILL))\n",
             "write": "import pathlib\norig = pathlib.Path.unlink\n"
                      "def die(self, *a, **k):\n    if self.parent.name == 'inbox': os.kill(os.getpid(), signal.SIGKILL)\n    return orig(self, *a, **k)\n"
                      "pathlib.Path.unlink = die\n",
             "committed": "kp._clear_review_state = lambda *a: os.kill(os.getpid(), signal.SIGKILL)\n"}[point]
    p = spawn(tmp_path, patch + {"NEW": NEW, "NARROW": NARROW}[kind], arg)
    p.communicate(timeout=90)
    assert p.returncode == -signal.SIGKILL
    out = run(tmp_path, "print(json.dumps(kp.inbox_autoapply(), ensure_ascii=False))")
    assert git(vault, "status", "--short") == "", out
    if kind == "NEW":
        assert "编号 7" in "".join(f.read_text(encoding="utf-8") for f in (vault / "wiki").glob("*.md")), out
    else:
        assert "改后的 r-03 内容" in git(vault, "show", f"HEAD:{RULES}"), out
    assert not list((vault / "inbox").glob("*.md")), out


def test_interrupted_accept_keeps_edits_made_since(tmp_path, vault):
    p = spawn(tmp_path, "orig = kp._archive_note\nkp._archive_note = lambda *a, **k: (orig(*a, **k), os.kill(os.getpid(), signal.SIGKILL))\n" + NARROW, "r-03")
    p.communicate(timeout=90)
    doc = vault / RULES
    doc.write_text(doc.read_text(encoding="utf-8") + "\n用户后来手写的一行。\n", encoding="utf-8")
    later = time.time() + 3600
    os.utime(doc, (later, later))
    run(tmp_path, "kp.inbox_autoapply()")
    assert "用户后来手写的一行" in doc.read_text(encoding="utf-8")


def test_git_lock_left_by_a_crash_is_cleared_but_a_fresh_one_is_not(tmp_path, vault):
    lock = vault / ".git/index.lock"
    lock.write_text("")
    code = "kp.GIT_BUSY_WAITS = (0.01,)\n" + NEW
    assert json.loads(run(tmp_path, code, "a"))["ok"] is False
    assert lock.exists()
    old = time.time() - 7200
    os.utime(lock, (old, old))
    assert json.loads(run(tmp_path, code, "b"))["applied"] is True
    assert not lock.exists()
