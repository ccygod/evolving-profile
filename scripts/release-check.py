#!/usr/bin/env python3
"""发版总检查（EP 7.0 L4）：一条命令跑完发版前全部机械检查，给出一页汇总（JSON 加人读文本）。

  release-check.py [--repo DIR] [--only 步骤,步骤] [--skip 步骤,步骤] [--list] [--json] [--out 文件]
                   [--with-eval --eval-baseline 结果.json] [--jobs N] [--base-ref 引用]

步骤（--list 列出；--only/--skip 用步骤号，单元测试可用 unit 代表全部 unit:*）：
  parity            release-parity.py：源码与运行副本对齐
  secrets           scan-release-secrets.py：密钥与个人信息扫描
  mechanisms        host-adapter/mechanism-registry.py check：机制登记
  llm-single-entry  guidance/test_llm_single_entry.py：统一模型入口守门（禁止直连）
  unit:<目录>       host-adapter、guidance、controller、status、events、scripts、api（api 用改动过的测试子集，带 xdist 替身）
  eval-gate         scripts/eval-gate.py run --full：记忆侧评测全量并与指定基线比（耗时约 25 分钟，默认不跑，--with-eval 才跑）
  placeholders      文档占位 `[[待发版补：…]]` 与 `[[TBD-AT-RELEASE: …]]` 是否清零
  version           VERSION 与 CHANGELOG-<主.次>.md 版本头、config/release-manifest.json 的 product_version 是否一致
  migrations        仓库 alembic head 与只读查到的库内版本是否一致（不一致只报告，不处理）
  services          五个常驻服务（API、worker、controller、status、console）的 /health 只读探测
  freshness         process-freshness.py：常驻进程与 MCP 适配器是否已加载最新代码与配置（未生效只报 warn）
  backup-coverage   7.0 新状态是否都在备份清单或"有意不备份"登记里（ep7_state_paths.py）
  ops-config        ops-config-check.py：定时任务指向的路径、环境文件重复键、模型地址是不是网页、配置文档里的死键（只给 warn）

每步结果为 pass / fail / warn / skip 之一，并带原因。warn 是"不阻塞但要知道"（例如库内迁移落后于仓库 head，上线时要迁移）。
已知既有失败（KNOWN_FAILURES）列在白名单里并在明细里显示，不算 fail。退出码：0 没有 fail；1 有 fail；2 用法错误。

只读：不写运行目录、不改数据库、不重启服务、不调模型。单元测试用 PYTHONDONTWRITEBYTECODE 与 -p no:cacheprovider；
api 测试连的是独立测试库实例，不是生产库；eval-gate 的结果写进临时目录并在结束后删除。
"""
from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_REPO = HERE.parent
SCHEMA = "ep.release-check.v1"

# 占位记号拼接而成：本文件与自己的测试不会被占位检查扫到。
PLACEHOLDER_TOKENS = ("[[待发版补" + "：", "[[TBD-AT-" + "RELEASE:")
PLACEHOLDER_SKIP = {"scripts/release-check.py", "scripts/test_release_check.py"}

UNIT_DIRS = ("host-adapter", "guidance", "controller", "status", "events", "scripts", "api")
PYTEST_ARGS = ["-q", "-p", "no:cacheprovider", "-o", "asyncio_default_fixture_loop_scope=function", "-rfE", "--no-header"]

# 已知既有失败（通用约定列出的，与 7.0 改动无关）。(目录, 节点号片段, 原因)
KNOWN_FAILURES = (
    ("host-adapter", "test_runtime_recovery_tool_is_listed_and_callable", "既有：MCP 工具目录测试期望与目录不符"),
    ("controller", "test_short_two_character_chinese_subjects_are_valid_graph_anchors", "既有：两字中文主体图谱锚点"),
    ("api", "tests/test_retain.py", "既有：本机没配模型密钥"),
    ("api", "tests/test_mental_models.py", "既有：本机没配模型密钥"),
    ("api", "tests/test_llm_trace.py::test_real_llm_retain_and_consolidation_traced", "既有：真实模型调用测试，本机没配模型密钥"),
    ("host-adapter", "test_rollback_drill.py", "既有：运行副本里的旧版硬编码了已被清理的 Codex 日期目录，源码仓版本已改为可选跳过"),
)
API_FALLBACK_TESTS = ("tests/test_alembic_dag.py", "tests/test_m3_retrieval.py")

DEFAULT_SERVICES = (
    # (名称, URL, 接受的状态码；console 返回重定向也算活着)
    ("api", "http://127.0.0.1:12088/health", range(200, 300)),
    ("worker", "http://127.0.0.1:12089/health", range(200, 300)),
    ("controller", "http://127.0.0.1:12079/health", range(200, 300)),
    ("status", "http://127.0.0.1:12098/api/status", range(200, 300)),
    ("console", "http://127.0.0.1:9999/", range(200, 400)),
)

STEP_ORDER = ["parity", "secrets", "mechanisms", "llm-single-entry", *[f"unit:{d}" for d in UNIT_DIRS],
              "eval-gate", "placeholders", "version", "migrations", "services", "freshness", "backup-coverage", "ops-config"]
STEP_TITLES = {
    "parity": "源码与运行副本对齐", "secrets": "密钥与个人信息扫描", "mechanisms": "机制登记检查",
    "llm-single-entry": "统一模型入口守门", "eval-gate": "记忆侧评测门禁（发版全量）", "placeholders": "文档占位清零",
    "version": "版本一致", "migrations": "数据库迁移链", "services": "常驻服务健康", "freshness": "进程生效（代码与配置）", "backup-coverage": "7.0 状态备份覆盖", "ops-config": "运维与配置一致性",
    **{f"unit:{d}": f"{d} 单元测试" for d in UNIT_DIRS},
}


def result(step_id, status, reason, detail=None, started=None):
    return {"id": step_id, "name": STEP_TITLES.get(step_id, step_id), "status": status, "reason": reason,
            "detail": detail or {}, "seconds": round(time.monotonic() - started, 1) if started else None}


# ---------------------------------------------------------------- 运行环境（可被测试替换）

class Env:
    """所有对外部世界的访问都从这里走：子进程、HTTP、数据库、文件系统。测试里换成假对象。"""

    def __init__(self, repo: Path, state_root: Path | None = None):
        self.repo = Path(repo)
        self.state_root = Path(state_root) if state_root else Path(os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or Path.home() / ".evolving-profile")
        venv = self.state_root / ".venv-test" / "bin" / "python"
        self.python = os.environ.get("EP_TEST_PYTHON") or (str(venv) if venv.exists() else sys.executable)

    def run(self, cmd, cwd=None, env_extra=None, timeout=1800, unset=()):
        env = {k: v for k, v in os.environ.items() if k not in unset}
        env.update(PYTHONDONTWRITEBYTECODE="1")
        env.update(env_extra or {})
        try:
            done = subprocess.run(cmd, cwd=str(cwd or self.repo), env=env, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return 124, "", f"超时 {timeout} 秒"
        except OSError as exc:
            return 127, "", f"{type(exc).__name__}: {exc}"
        return done.returncode, done.stdout or "", done.stderr or ""

    def http_status(self, url, timeout=15):
        """只做 GET，不跟随重定向；返回 (状态码或 None, 错误说明)。"""
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None
        opener = urllib.request.build_opener(NoRedirect)
        try:
            with opener.open(urllib.request.Request(url, method="GET"), timeout=timeout) as resp:
                return resp.status, ""
        except urllib.error.HTTPError as exc:
            return exc.code, ""
        except Exception as exc:
            return None, type(exc).__name__

    def db_version(self):
        """只读查库内 alembic 版本；返回 (库名, 版本列表)，失败抛 RuntimeError。"""
        env_file = self.state_root / "profiles" / "evolving-profile-api.env"
        url = None
        for line in env_file.read_text(errors="replace").splitlines():
            m = re.match(r"\s*(?:export\s+)?EVOLVING_PROFILE_API_DATABASE_URL\s*=\s*(.*)$", line)
            if m:
                url = m.group(1).strip().strip("'\"")
        if not url:
            raise RuntimeError("profile env 里没有数据库地址")
        import urllib.parse
        u = urllib.parse.urlparse(url.replace("postgresql+asyncpg", "postgresql", 1))
        env = dict(os.environ, PGCONNECT_TIMEOUT="10", PGOPTIONS="-c statement_timeout=20000 -c default_transaction_read_only=on",
                   PGHOST=u.hostname or "127.0.0.1", PGPORT=str(u.port or 5432), PGDATABASE=(u.path or "/postgres").lstrip("/"))
        if u.username:
            env["PGUSER"] = urllib.parse.unquote(u.username)
        if u.password:
            env["PGPASSWORD"] = urllib.parse.unquote(u.password)
        psql = os.environ.get("EVOLVING_PROFILE_PSQL") or shutil.which("psql") or str(Path.home() / ".pg0/installation/18.1.0/bin/psql")
        done = subprocess.run([psql, "-X", "-At", "-c", "select current_database()", "-c", "select version_num from alembic_version"],
                              env=env, capture_output=True, text=True, timeout=40)
        if done.returncode != 0:
            raise RuntimeError("psql 失败：" + (done.stderr.strip().splitlines() or ["?"])[0][:120])
        lines = [x for x in done.stdout.splitlines() if x.strip()]
        return (lines[0] if lines else ""), lines[1:]

    def git_files(self):
        """已跟踪加未跟踪但未忽略的文件（相对路径）；不在 git 里时遍历目录。"""
        done = subprocess.run(["git", "-C", str(self.repo), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                              capture_output=True)
        if done.returncode == 0:
            return [p.decode("utf-8", "replace") for p in done.stdout.split(b"\0") if p]
        out = []
        for d, dirs, names in os.walk(self.repo):
            dirs[:] = [x for x in dirs if x not in {".git", "node_modules", "__pycache__", ".venv"}]
            out += [str((Path(d) / n).relative_to(self.repo)) for n in names]
        return out

    def changed_api_tests(self, base_ref):
        done = subprocess.run(["git", "-C", str(self.repo), "diff", "--name-only", "--diff-filter=AM", base_ref, "--", "api/tests"],
                              capture_output=True, text=True)
        if done.returncode != 0:
            return []
        return sorted(p[len("api/"):] for p in done.stdout.split() if re.search(r"/test_[^/]+\.py$", p))


# ---------------------------------------------------------------- 各步骤

def step_parity(env: Env, opts):
    t = time.monotonic()
    code, out, err = env.run([env.python, str(env.repo / "scripts" / "release-parity.py"), "--json"])
    if code == 2:
        return result("parity", "skip", "没有运行副本对照配置（~/.evolving-profile/config/release-parity.json 不可读）", started=t)
    try:
        report = json.loads(out)
    except ValueError:
        return result("parity", "fail", f"无法解析输出（退出码 {code}）：{(err or out)[:160]}", started=t)
    unaccepted, syntax = report.get("unaccepted") or [], report.get("syntax_errors") or []
    detail = {"unaccepted": unaccepted[:20], "syntax_errors": syntax[:10],
              "modules": {m: {k: (len(v) if isinstance(v, list) else v) for k, v in c.items()} for m, c in (report.get("modules") or {}).items()}}
    if unaccepted or syntax:
        return result("parity", "fail", f"{len(unaccepted)} 项未接受的差异，{len(syntax)} 个文件语法错误", detail, t)
    return result("parity", "pass", "全部模块一致（差异均在已接受清单内）", detail, t)


def step_secrets(env: Env, opts):
    t = time.monotonic()
    # 扫描按同一状态目录解析个人库编号（没显式设 EP_SCAN_PERSONAL_BANK 时）
    code, out, err = env.run([env.python, str(env.repo / "scripts" / "scan-release-secrets.py"), "--root", str(env.repo)],
                             env_extra={"EVOLVING_PROFILE_STATE_ROOT": str(env.state_root)})
    first = (out.splitlines() or [""])[0]
    try:
        report = json.loads(first)
    except ValueError:
        return result("secrets", "fail", f"无法解析扫描输出（退出码 {code}）", {"stderr": err[:200]}, t)
    findings = report.get("findings") or []
    detail = {"scanned_text_files": report.get("scanned_text_files"), "findings": findings[:20],
              "personal_bank_check": report.get("personal_bank_check")}
    if findings or report.get("status") != "passed":
        return result("secrets", "fail", f"{len(findings)} 处命中（只列路径与类别，不列内容）", detail, t)
    if report.get("personal_bank_check") != "checked":
        return result("secrets", "warn", f"扫描 {report.get('scanned_text_files')} 个文本文件无命中，但未检查个人库编号"
                      "（没有 EP_SCAN_PERSONAL_BANK，也读不到状态目录 guidance-v1.json 的 bank_id）", detail, t)
    return result("secrets", "pass", f"扫描 {report.get('scanned_text_files')} 个文本文件，无命中", detail, t)


def step_mechanisms(env: Env, opts):
    t = time.monotonic()
    script = env.repo / "host-adapter" / "mechanism-registry.py"
    if not script.is_file():
        return result("mechanisms", "skip", "仓库里没有 host-adapter/mechanism-registry.py", started=t)
    code, out, err = env.run([env.python, str(script), "check", "--json"])
    try:
        report = json.loads(out)
    except ValueError:
        report = None
    if code == 0:
        return result("mechanisms", "pass", "机制登记与代码里的开关一致、无到期未复验", {"report": report if isinstance(report, dict) else None}, t)
    return result("mechanisms", "fail", f"机制登记检查未通过（退出码 {code}）", {"report": report, "stderr": err[:200]}, t)


def parse_pytest(output: str):
    failures = []
    for line in output.splitlines():
        m = re.match(r"(FAILED|ERROR) (\S+)", line)
        if m:
            failures.append(m.group(2))
    counts = {}
    last = [x for x in output.splitlines() if re.search(r"\b(passed|failed|error|errors|skipped|no tests ran)\b", x) and re.search(r"\d", x)]
    for number, word in re.findall(r"(\d+) (passed|failed|errors?|skipped|deselected|xfailed|xpassed)", last[-1] if last else ""):
        counts[word.rstrip("s") if word == "errors" else word] = int(number)
    return failures, counts


def classify_failures(directory: str, failures: list[str]):
    known, new = [], []
    for node in failures:
        why = next((reason for d, frag, reason in KNOWN_FAILURES if d == directory and frag in node), None)
        (known if why else new).append({"test": node, "reason": why} if why else node)
    return known, new


def pytest_step(env: Env, step_id: str, directory: str, args: list[str], *, cwd=None, extra_env=None, unset=(), timeout=2400):
    t = time.monotonic()
    code, out, err = env.run([env.python, "-m", "pytest", *PYTEST_ARGS, *args], cwd=cwd or env.repo / directory,
                             env_extra=extra_env, unset=unset, timeout=timeout)
    failures, counts = parse_pytest(out)
    known, new = classify_failures(directory, failures)
    detail = {"counts": counts, "known_failures": known, "new_failures": new[:30]}
    if code == 124:
        return result(step_id, "fail", err, detail, t)
    if code == 5:
        return result(step_id, "skip", "没有收集到测试", detail, t)
    if code == 0:
        return result(step_id, "pass", f"{counts.get('passed', 0)} 通过" + (f"，{counts.get('skipped', 0)} 跳过" if counts.get("skipped") else ""), detail, t)
    if not failures:
        return result(step_id, "fail", f"pytest 退出码 {code}，没有解析到失败用例（可能是收集或环境错误）：{(err or out)[-200:]}", detail, t)
    if not new:
        return result(step_id, "pass", f"{counts.get('passed', 0)} 通过；{len(known)} 个已知既有失败（白名单）", detail, t)
    return result(step_id, "fail", f"{len(new)} 个新失败" + (f"，另有 {len(known)} 个已知既有失败" if known else ""), detail, t)


def step_llm_single_entry(env: Env, opts):
    test = env.repo / "guidance" / "test_llm_single_entry.py"
    if not test.is_file():
        return result("llm-single-entry", "skip", "仓库里没有 guidance/test_llm_single_entry.py")
    return pytest_step(env, "llm-single-entry", "guidance", [str(test)])


def step_unit(env: Env, opts, directory: str):
    sid = f"unit:{directory}"
    if not (env.repo / directory).is_dir():
        return result(sid, "skip", f"没有 {directory}/ 目录")
    if directory != "api":
        return pytest_step(env, sid, directory, [])
    tests = env.changed_api_tests(opts.get("base_ref")) or list(API_FALLBACK_TESTS)
    tests = [x for x in tests if (env.repo / "api" / x).is_file()]
    if not tests:
        return result(sid, "skip", "没有可跑的 api 测试子集")
    shim = Path(tempfile.mkdtemp(prefix="ep-xdist-shim-"))
    try:
        (shim / "xdist_shim.py").write_text('import pytest\n\n\n@pytest.fixture(scope="session")\ndef worker_id():\n    return "master"\n')
        res = pytest_step(env, sid, "api", [*tests, "-p", "xdist_shim", "-o", "addopts="], extra_env={"PYTHONPATH": str(shim)},
                          unset=("EVOLVING_PROFILE_API_DATABASE_URL",))
        res["detail"]["tests"] = tests
        return res
    finally:
        shutil.rmtree(shim, ignore_errors=True)


def step_eval_gate(env: Env, opts):
    t = time.monotonic()
    if not opts.get("with_eval"):
        return result("eval-gate", "skip", "默认不跑（全量约 25 分钟）；发版时加 --with-eval --eval-baseline <基线结果.json>", started=t)
    baseline = opts.get("eval_baseline")
    if not baseline:
        return result("eval-gate", "fail", "发版模式必须指定基线：--eval-baseline <结果.json>", started=t)
    gate_dir = Path(tempfile.mkdtemp(prefix="ep-eval-gate-"))
    try:
        cmd = [env.python, str(env.repo / "scripts" / "eval-gate.py"), "--repo", str(env.repo), "--json", "run", "--full",
               "--baseline", str(baseline), "--gate-dir", str(gate_dir), "--quiet"]
        if opts.get("eval_repeats"):
            cmd += ["--repeats", str(opts["eval_repeats"])]
        code, out, err = env.run(cmd, timeout=int(opts.get("eval_timeout") or 4800), env_extra={"EP_SYNTHETIC_TYPE": "eval"})
        try:
            verdict = json.loads(out)
        except ValueError:
            return result("eval-gate", "fail", f"无法解析评测门禁输出（退出码 {code}）：{(err or out)[-200:]}", started=t)
        detail = {k: verdict.get(k) for k in ("decision", "reasons", "warnings", "comparison", "questions")}
        decision = verdict.get("decision")
        if decision == "ALLOW":
            return result("eval-gate", "pass", "全量评测相对基线没有改坏的题", detail, t)
        if decision == "INSUFFICIENT" and opts.get("eval_insufficient_ok"):
            return result("eval-gate", "warn", "证据不足（已按 --eval-insufficient-ok 放行）：" + "；".join(verdict.get("reasons") or []), detail, t)
        return result("eval-gate", "fail", f"{decision}：" + "；".join(verdict.get("reasons") or [])[:300], detail, t)
    finally:
        shutil.rmtree(gate_dir, ignore_errors=True)


def step_placeholders(env: Env, opts):
    t = time.monotonic()
    hits: dict[str, int] = {}
    for rel in env.git_files():
        if rel in PLACEHOLDER_SKIP or not rel.endswith((".md", ".json", ".html", ".txt", ".py", ".ts", ".tsx", ".zsh", ".sh", ".toml")):
            continue
        path = env.repo / rel
        try:
            if path.stat().st_size > 4 * 1024 * 1024:
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        n = sum(text.count(tok) for tok in PLACEHOLDER_TOKENS)
        if n:
            hits[rel] = n
    detail = {"files": hits, "total": sum(hits.values())}
    if hits:
        return result("placeholders", "fail", f"还有 {detail['total']} 处占位，分布在 {len(hits)} 个文件", detail, t)
    return result("placeholders", "pass", "占位已清零", detail, t)


def step_version(env: Env, opts):
    t = time.monotonic()
    vfile = env.repo / "VERSION"
    if not vfile.is_file():
        return result("version", "fail", "没有 VERSION 文件", started=t)
    version = vfile.read_text().strip()
    problems, detail = [], {"VERSION": version}
    if not re.fullmatch(r"\d+\.\d+\.\d+(?:[-.][0-9A-Za-z.]+)?", version):
        problems.append(f"VERSION 不是版本号格式：{version!r}")
    major_minor = ".".join(version.split(".")[:2])
    newer = sorted((p.name for p in env.repo.glob("CHANGELOG-*.md") if re.fullmatch(r"CHANGELOG-(\d+)\.(\d+)\.md", p.name)
                    and tuple(map(int, re.findall(r"\d+", p.name))) > tuple(map(int, major_minor.split(".")[:2]))))
    if newer:
        problems.append(f"VERSION 还是 {version}，但仓库里已有更新的 {newer[-1]}（发版时要把 VERSION 升上去）")
    changelog = env.repo / f"CHANGELOG-{major_minor}.md"
    if not changelog.is_file():
        problems.append(f"没有 {changelog.name}")
    else:
        head = "\n".join(changelog.read_text(encoding="utf-8").splitlines()[:12])
        m = re.search(r"版本[：:]\s*`([^`]*)`", head) or re.search(r"(?i)version[：:]\s*`([^`]*)`", head)
        detail["changelog_version"] = m.group(1) if m else None
        if not m:
            problems.append(f"{changelog.name} 的版本头缺失")
        elif m.group(1) != version:
            problems.append(f"{changelog.name} 写的是 {m.group(1)}，VERSION 是 {version}")
    manifest = env.repo / "config" / "release-manifest.json"
    if manifest.is_file():
        try:
            declared = json.loads(manifest.read_text(encoding="utf-8")).get("product_version")
        except ValueError:
            declared = None
        detail["release_manifest_product_version"] = declared
        if declared != version:
            problems.append(f"config/release-manifest.json 的 product_version 是 {declared}，VERSION 是 {version}")
    if problems:
        return result("version", "fail", "；".join(problems), detail, t)
    return result("version", "pass", f"VERSION、{changelog.name}、release-manifest 都是 {version}", detail, t)


def alembic_graph(versions_dir: Path):
    """从迁移文件里读 (revision, down_revision...)，返回 (图, heads)。"""
    graph = {}
    for path in sorted(versions_dir.glob("*.py")):
        text = path.read_text(encoding="utf-8", errors="ignore")
        rev = re.search(r'^revision(?:\s*:\s*[^=]+)?\s*=\s*["\']([^"\']+)["\']', text, re.M)
        down = re.search(r'^down_revision(?:\s*:\s*[^=]+)?\s*=\s*(.+)$', text, re.M)
        if not rev:
            continue
        parents = re.findall(r'["\']([^"\']+)["\']', down.group(1)) if down else []
        graph[rev.group(1)] = parents
    referenced = {p for ps in graph.values() for p in ps}
    return graph, sorted(set(graph) - referenced)


def step_migrations(env: Env, opts):
    t = time.monotonic()
    versions = env.repo / "api" / "evolving_profile_api" / "alembic" / "versions"
    if not versions.is_dir():
        return result("migrations", "skip", "仓库里没有 alembic 迁移目录", started=t)
    graph, heads = alembic_graph(versions)
    detail = {"repo_heads": heads, "migrations": len(graph)}
    if len(heads) != 1:
        return result("migrations", "fail", f"仓库迁移链有 {len(heads)} 个 head：{heads}", detail, t)
    try:
        dbname, rows = env.db_version()
    except Exception as exc:
        return result("migrations", "skip", f"查不到库内版本（只读查询失败）：{type(exc).__name__}: {str(exc)[:120]}", detail, t)
    detail.update(database=dbname, db_versions=rows)
    if dbname != "evolving_profile":
        return result("migrations", "fail", f"连到的库名不是 evolving_profile：{dbname!r}，已停止比较", detail, t)
    if len(rows) != 1:
        return result("migrations", "fail", f"库内 alembic_version 有 {len(rows)} 行：{rows}", detail, t)
    current, head = rows[0], heads[0]
    if current == head:
        return result("migrations", "pass", f"库内版本与仓库 head 一致（{head}）", detail, t)
    if current not in graph:
        return result("migrations", "fail", f"库内版本 {current} 不在仓库迁移链里（库比仓库新或来自别的分支）；只报告，不处理", detail, t)
    ahead, node, seen = 0, head, set()
    while node and node != current and node not in seen:
        seen.add(node)
        ahead += 1
        node = (graph.get(node) or [None])[0]
    detail["pending_migrations"] = ahead
    return result("migrations", "warn", f"库内版本 {current} 落后仓库 head {head} 共 {ahead} 个迁移；上线时需要按迁移方案执行（本检查不处理）", detail, t)


def step_services(env: Env, opts):
    t = time.monotonic()
    rows, bad = {}, []
    for name, url, ok in opts.get("services") or DEFAULT_SERVICES:
        code, err = env.http_status(url)
        if code is None:                      # 冷启动的健康接口可能第一次很慢（worker 实测 13 秒），失败后再试一次
            code, err = env.http_status(url)
        rows[name] = {"url": url, "status": code, "error": err or None}
        if code is None or code not in ok:
            bad.append(f"{name}（{err or code}）")
    if bad:
        return result("services", "fail", "不健康：" + "、".join(bad), {"services": rows}, t)
    return result("services", "pass", f"{len(rows)} 个常驻服务全部响应正常", {"services": rows}, t)


def step_freshness(env: Env, opts):
    t = time.monotonic()
    script = env.repo / "scripts" / "process-freshness.py"
    if not script.is_file():
        return result("freshness", "skip", "仓库里没有 scripts/process-freshness.py", started=t)
    code, out, err = env.run([env.python, str(script), "--json"], timeout=120)
    try:
        report = json.loads(out)
    except ValueError:
        return result("freshness", "fail", f"无法解析进程生效检查输出（退出码 {code}）：{(err or out)[:160]}", started=t)
    if not report.get("checked"):
        return result("freshness", "skip", "没有找到运行中的常驻进程（非本机部署，或 LaunchAgents 不可读）", started=t)
    rows = [{"name": p["name"], "pid": p["pid"], "status": p["status"], "fix": p.get("fix"),
             "findings": [{k: f[k] for k in ("kind", "scope", "file", "newer_by")} for f in p["findings"]]}
            for p in report.get("processes", []) if p["status"] in ("stale", "possible")]
    detail = {"checked": report["checked"], "stale": report["stale"], "possible": report["possible"],
              "pending_hot_reload": report.get("pending_hot_reload", 0), "processes": rows[:20]}
    if report["stale"] or report["possible"]:
        names = "、".join(r["name"] for r in rows[:6])
        return result("freshness", "warn", f"{report['stale']} 个进程未加载最新代码或配置，{report['possible']} 个可能未加载（{names}）；"
                      "按 detail 里的 fix 让它生效（本检查不重启任何进程）", detail, t)
    return result("freshness", "pass", f"{report['checked']} 个进程都已加载最新代码与配置", detail, t)


def step_backup_coverage(env: Env, opts):
    t = time.monotonic()
    sys.path.insert(0, str(HERE))
    try:
        import ep7_state_paths
    except Exception as exc:
        return result("backup-coverage", "fail", f"ep7_state_paths 不可用：{type(exc).__name__}", started=t)
    if not env.state_root.is_dir():
        return result("backup-coverage", "skip", "没有状态目录", started=t)
    existing = ep7_state_paths.existing_ep7_paths(env.state_root)
    missing = ep7_state_paths.uncovered(env.state_root)
    detail = {"existing_ep7_files": len(existing), "uncovered": missing[:30]}
    if missing:
        return result("backup-coverage", "fail", f"{len(missing)} 个 7.0 状态文件既不在备份清单也没登记为有意不备份", detail, t)
    return result("backup-coverage", "pass", f"{len(existing)} 个 7.0 状态文件全部有去处（备份或有意不备份）", detail, t)


def step_ops_config(env: Env, opts):
    t = time.monotonic()
    script = env.repo / "scripts" / "ops-config-check.py"
    if not script.is_file():
        return result("ops-config", "skip", "仓库里没有 scripts/ops-config-check.py", started=t)
    code, out, err = env.run([sys.executable, str(script), "--json", "--repo", str(env.repo), "--state-root", str(env.state_root)], timeout=120)
    try:
        report = json.loads(out)
    except ValueError:
        return result("ops-config", "fail", f"无法解析运维配置检查输出（退出码 {code}）：{(err or out)[:160]}", started=t)
    rows = [f for f in report.get("findings", []) if f.get("level") in ("warn", "critical")]
    detail = {"findings": report.get("findings", [])[:40]}
    if rows:
        names = "；".join(f["id"] for f in rows[:5])
        return result("ops-config", "warn", f"{len(rows)} 条运维或配置问题（{names}）；明细里每条带处理办法，本检查不改任何东西", detail, t)
    return result("ops-config", "pass", "定时任务路径、环境文件、模型地址与配置文档一致", detail, t)


STEPS = {
    "parity": step_parity, "secrets": step_secrets, "mechanisms": step_mechanisms, "llm-single-entry": step_llm_single_entry,
    **{f"unit:{d}": (lambda env, opts, d=d: step_unit(env, opts, d)) for d in UNIT_DIRS},
    "eval-gate": step_eval_gate, "placeholders": step_placeholders, "version": step_version,
    "migrations": step_migrations, "services": step_services, "freshness": step_freshness, "backup-coverage": step_backup_coverage,
    "ops-config": step_ops_config,
}


# ---------------------------------------------------------------- 编排与输出

def select_steps(only: str | None, skip: str | None) -> list[str]:
    def expand(spec):
        out = []
        for item in [x.strip() for x in (spec or "").split(",") if x.strip()]:
            if item == "unit":
                out += [f"unit:{d}" for d in UNIT_DIRS]
            elif item in STEPS:
                out.append(item)
            else:
                raise ValueError(f"未知步骤：{item}")
        return out
    chosen = expand(only) if only else list(STEP_ORDER)
    skipped = set(expand(skip))
    return [s for s in STEP_ORDER if s in chosen and s not in skipped]


def run_checks(env: Env, ids: list[str], opts: dict, skipped: dict | None = None, jobs: int = 1) -> dict:
    started = time.monotonic()
    outcome: dict[str, dict] = {}

    def one(step_id):
        try:
            return STEPS[step_id](env, opts)
        except Exception as exc:  # 一步自己出错不能拖垮整页汇总
            return result(step_id, "fail", f"检查本身出错：{type(exc).__name__}: {str(exc)[:160]}")

    if jobs > 1:
        with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as pool:
            for step_id, res in zip(ids, pool.map(one, ids)):
                outcome[step_id] = res
    else:
        for step_id in ids:
            outcome[step_id] = one(step_id)
    steps = [outcome[s] for s in STEP_ORDER if s in outcome]
    for step_id, why in (skipped or {}).items():
        steps.append(result(step_id, "skip", why))
    steps.sort(key=lambda r: STEP_ORDER.index(r["id"]) if r["id"] in STEP_ORDER else 99)
    counts = {k: sum(1 for s in steps if s["status"] == k) for k in ("pass", "fail", "warn", "skip")}
    version = ""
    try:
        version = (env.repo / "VERSION").read_text().strip()
    except OSError:
        pass
    return {"schema": SCHEMA, "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "version": version, "verdict": "fail" if counts["fail"] else "pass", "counts": counts,
            "seconds": round(time.monotonic() - started, 1), "known_failures_whitelist":
            [{"dir": d, "test": frag, "reason": why} for d, frag, why in KNOWN_FAILURES], "steps": steps}


MARK = {"pass": "通过", "fail": "不通过", "warn": "注意", "skip": "跳过"}


def render_text(doc: dict) -> str:
    lines = [f"EP 发版总检查  版本 {doc['version'] or '?'}  {doc['generated_at']}  用时 {doc['seconds']} 秒", "=" * 72]
    for s in doc["steps"]:
        lines.append(f"[{MARK[s['status']]:　<3}] {s['id']:<18} {s['name']}")
        lines.append(f"        {s['reason']}")
        d = s["detail"] or {}
        for item in (d.get("known_failures") or [])[:6]:
            lines.append(f"        已知既有失败（白名单）：{item['test']}（{item['reason']}）")
        for item in (d.get("new_failures") or [])[:6]:
            lines.append(f"        新失败：{item}")
        for key in ("unaccepted", "findings"):
            for item in (d.get(key) or [])[:5]:
                lines.append(f"        {key}: {json.dumps(item, ensure_ascii=False)}")
        if d.get("files") and s["id"] == "placeholders":
            for rel, n in list(d["files"].items())[:8]:
                lines.append(f"        {rel}: {n} 处")
        if d.get("uncovered"):
            for rel in d["uncovered"][:8]:
                lines.append(f"        未覆盖：{rel}")
    lines.append("=" * 72)
    c = doc["counts"]
    lines.append(f"结论：{'通过' if doc['verdict'] == 'pass' else '不通过'}   通过 {c['pass']}  不通过 {c['fail']}  注意 {c['warn']}  跳过 {c['skip']}")
    return "\n".join(lines)


def main(argv=None, env: Env | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0], formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo", default=str(DEFAULT_REPO))
    ap.add_argument("--only")
    ap.add_argument("--skip")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--json", action="store_true", help="只输出 JSON")
    ap.add_argument("--out", help="把 JSON 另存到这个文件（默认不写任何文件）")
    ap.add_argument("--with-eval", action="store_true")
    ap.add_argument("--eval-baseline")
    ap.add_argument("--eval-repeats", type=int)
    ap.add_argument("--eval-insufficient-ok", action="store_true")
    ap.add_argument("--jobs", type=int, default=1, help="并行跑几个步骤（单元测试目录之间互不依赖，默认 1）")
    ap.add_argument("--base-ref", default="release/6.2.11", help="api 测试子集 = 相对这个引用有改动的测试文件")
    args = ap.parse_args(argv)
    if args.list:
        for sid in STEP_ORDER:
            print(f"{sid:<18} {STEP_TITLES[sid]}")
        return 0
    try:
        ids = select_steps(args.only, args.skip)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    skipped = {}
    for sid in STEP_ORDER:
        if sid not in ids:
            skipped[sid] = "按 --only/--skip 跳过"
    env = env or Env(Path(args.repo).resolve())
    opts = {"with_eval": args.with_eval, "eval_baseline": args.eval_baseline, "eval_repeats": args.eval_repeats,
            "eval_insufficient_ok": args.eval_insufficient_ok, "base_ref": args.base_ref}
    doc = run_checks(env, ids, opts, skipped if args.only or args.skip else None, jobs=max(1, args.jobs))
    if args.json:
        print(json.dumps(doc, ensure_ascii=False, indent=1))
    else:
        print(render_text(doc))
    if args.out:
        Path(args.out).write_text(json.dumps(doc, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return 1 if doc["verdict"] == "fail" else 0


if __name__ == "__main__":
    sys.exit(main())
