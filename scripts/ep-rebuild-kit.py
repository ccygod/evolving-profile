#!/usr/bin/env python3
"""把“数据备份里没有、丢了又重建不出来”的本机件收成一个小包：启动脚本、环境与开关、launchd、宿主钩子、
没推送的提交、Python 依赖清单、模型文件清单（只记名称、大小、哈希）。

里面有密钥原文：输出只应交给备份流程加密（见 evolving-profile-backup.zsh 的 openssl 步骤），不要单独留在盘上。
    ep-rebuild-kit.py --list            只列清单与大小，不写文件
    ep-rebuild-kit.py --output -        写到标准输出，直接接加密，明文不落盘
"""
import argparse, hashlib, io, json, os, subprocess, sys, tarfile, time
from importlib.metadata import distributions
from pathlib import Path

HOME = Path(os.environ.get("EP_KIT_HOME") or Path.home())
STATE = HOME / ".evolving-profile"
REPO = Path(os.environ.get("EP_CODE_ROOT") or HOME / "Projects/ep-v6")
if not (REPO / ".git").exists():  # EP_CODE_ROOT 可能指向运行副本；git 会往上找到状态目录的仓库，打错包
    REPO = HOME / "Projects/ep-v6"
GLOBS = [(STATE, p) for p in ("profiles/*.env", "config/*.json", "config/*.env", "config/*.txt", "codex.json", "bin/*.py", "bin/*.zsh",
                              "memory-contract-v5.json", "memory-access-policy-v3.json", "entity-resolution-v2.json",
                              "runtime/config/*.json", "host-integrations/*.json", "claude-code/*.json", "runtime/postgres/data/*.conf")]
GLOBS += [(HOME, p) for p in ("Library/LaunchAgents/com.evolving-profile.*.plist", ".claude/settings.json", ".claude/CLAUDE.md",
                              ".claude/hooks/*.py", ".codex/hooks.json", ".codex/config.toml", ".codex/AGENTS.md")]


# pg_dump 用普通角色导出时读不到个别序列的当前值，会写成从头编号；还原后先跑这段，否则一插入就撞号。
POST_RESTORE_SQL = """-- 还原后用管理员角色在 evolving_profile 库里执行：把每个自增编号校准到现有最大值
DO $$
DECLARE r record; top bigint;
BEGIN
  FOR r IN SELECT format('%I.%I', sn.nspname, s.relname) AS seq, format('%I.%I', tn.nspname, t.relname) AS tab, a.attname AS col
    FROM pg_class s JOIN pg_namespace sn ON sn.oid = s.relnamespace
    JOIN pg_depend d ON d.objid = s.oid AND d.classid = 'pg_class'::regclass AND d.refclassid = 'pg_class'::regclass AND d.deptype IN ('a', 'i')
    JOIN pg_class t ON t.oid = d.refobjid JOIN pg_namespace tn ON tn.oid = t.relnamespace
    JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = d.refobjsubid
    WHERE s.relkind = 'S' AND sn.nspname IN ('public', 'ep_events')
  LOOP
    EXECUTE format('SELECT max(%I) FROM %s', r.col, r.tab) INTO top;
    PERFORM setval(r.seq::regclass, greatest(coalesce(top, 1), 1), top IS NOT NULL);
  END LOOP;
END $$;
"""

RESTORE_STEPS = """整机恢复步骤（2026-12-22 实际演练过第 5、6、7 步；其余未演练）
1. 装 PostgreSQL 18.1，带 pgvector 0.8.1 和 pg_trgm。
2. 从 GitHub 克隆 EP 仓库，再用本包的 ep-v6.bundle 取回没推送的提交：git fetch ep-v6.bundle '+refs/heads/*:refs/heads/*'
3. 按 api/uv.lock 与 python-freeze.txt 装 Python 3.11；按 models.json 重新下载模型。
4. 钥匙串里放回备份密钥（服务名 evolving-profile-backup-key-v1），解开数据附件与本包。
5. 建角色 evolving_profile_admin（超级用户）和 evolving_profile，建库 evolving_profile，pg_restore -j 2（约 5 分钟）。
6. 执行 post-restore.sql，校准自增编号。
7. 在仓库 api 目录执行 run_migrations（线上关了启动时自动升级，约 1 分钟），再 ANALYZE。
8. 把本包 home/ 下的文件放回用户目录，按 数据库 → API → worker → 控制器 → v6 的顺序启动。
9. 重建过程记忆视图和知识库索引，跑 bin/ep-health-watch.py。
"""


def collect():
    seen = {}
    for base, pattern in GLOBS:
        for path in sorted(base.glob(pattern)):
            if path.is_file() and ".bak" not in path.name and ".backup-" not in path.name:
                seen[str(path.relative_to(HOME))] = path
    return seen


def repo_bundle(repo: Path):
    """只装远端没有的提交；没有远端时装全部。"""
    git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], capture_output=True)
    if git("rev-parse", "HEAD").returncode:
        return None
    done = git("bundle", "create", "-", "--branches", "--tags", "--not", "--remotes")
    return done.stdout if done.returncode == 0 else None  # 没有未推送的提交时 git 返回非零


def models():
    out = []
    for path in sorted((STATE / "models").rglob("*")) if (STATE / "models").is_dir() else []:
        if path.is_file() and path.stat().st_size > 1 << 20:
            out.append({"path": str(path.relative_to(STATE)), "bytes": path.stat().st_size})
    return out


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--list", action="store_true"); ap.add_argument("--output")
    args = ap.parse_args()
    files = collect()
    extra = {"python-freeze.txt": "\n".join(sorted(f"{d.metadata['Name']}=={d.version}" for d in distributions())).encode(),
             "models.json": json.dumps(models(), indent=1).encode(),
             "post-restore.sql": POST_RESTORE_SQL.encode(), "RESTORE.txt": RESTORE_STEPS.encode()}
    for name, repo in (("ep-v6", REPO), ("state-git", STATE)):
        data = repo_bundle(repo)
        if data:
            extra[f"{name}.bundle"] = data
    if args.list or not args.output:
        for rel, path in files.items():
            print(path.stat().st_size, rel)
        for name, data in extra.items():
            print(len(data), f"[{name}]")
        print("合计", sum(p.stat().st_size for p in files.values()) + sum(map(len, extra.values())), "字节，", len(files), "个文件")
        return 0
    fd = os.dup(1) if args.output == "-" else os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as raw, tarfile.open(fileobj=raw, mode="w|gz") as tar:
        rows = {}
        for rel, path in files.items():
            extra_data = path.read_bytes(); rows[rel] = hashlib.sha256(extra_data).hexdigest()
            info = tarfile.TarInfo("home/" + rel); info.size = len(extra_data); info.mode = path.stat().st_mode & 0o777; info.mtime = int(path.stat().st_mtime)
            tar.addfile(info, io.BytesIO(extra_data))
        extra["KIT.json"] = json.dumps({"schema": "ep-rebuild-kit.v1", "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "files": rows}, indent=1).encode()
        for name, data in extra.items():
            info = tarfile.TarInfo(name); info.size = len(data); info.mode = 0o600; tar.addfile(info, io.BytesIO(data))
    return 0


if __name__ == "__main__":
    sys.exit(main())
