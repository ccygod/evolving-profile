#!/usr/bin/env python3
"""Install a complete, running Evolving Profile on this computer (macOS / Windows / Linux) with one command.

    ./scripts/install.sh                      macOS, Linux
    .\\scripts\\install.ps1                     Windows

It needs nothing prepared: Python, the database, the embedding model and, when missing, Node.js are brought along.
Afterwards the services run and start with the computer, and the AI tools found here are connected.
Running it again repairs or updates; memories are never touched.

    --llm-base-url URL --llm-model NAME    an OpenAI-compatible model that distils memories. The key comes from the
                                           environment variable EP_LLM_API_KEY. Without a model EP still records and
                                           finds conversations; one can be added later in the console.
    --hosts claude,codex | none            which AI tools to connect (default: every one found)
    --database-url URL                     an own PostgreSQL with pgvector instead of the built-in one
    --mirror cn                            package and model mirrors that are fast in mainland China
    --no-autostart  --no-console  --yes  --dry-run
    --uninstall                            stop and disconnect everything; memories stay in ~/.evolving-profile
"""
from __future__ import annotations

import argparse
import contextlib
import getpass
import hashlib
import json
import os
import platform
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOURCE))
for _stream in (sys.stdout, sys.stderr):  # a Windows console of another language cannot print Chinese otherwise
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

from v6 import autostart, host_connect, services  # noqa: E402

ROOT = Path.home() / ".evolving-profile"
RUNTIME = ROOT / "runtime"
BANK = "personal-memory"
DOCS_URL = "https://github.com/ccygod/evolving-profile/blob/main/docs"
# The same places scripts/deploy-runtime.py keeps up to date.
LAYOUT = {"host-adapter": RUNTIME / "host-adapter", "controller": RUNTIME / "controller", "guidance": RUNTIME / "guidance",
          "status": RUNTIME / "status", "ham-os": RUNTIME / "ham-os", "config": RUNTIME / "config",
          "api": RUNTIME / "api", "v6": RUNTIME / "v6", "events": ROOT / "events", "claude-code": ROOT / "claude-code",
          "scripts": ROOT / "bin"}
SKIPPED = shutil.ignore_patterns("__pycache__", ".venv", "node_modules", "*.pyc", "test_*", "tests", ".pytest_cache")
MODEL_REVISION = "614241f622f53c4eeff9890bdc4f31cfecc418b3"
MODEL_FILES = {
    "config.json": "69137736cab8b8903a07fe8afaafdda25aac55415a12a55d1bffa9f581abf959",
    "tokenizer.json": "0b44a9d7b51c3c62626640cda0e2c2f70fdacdc25bbbd68038369d14ebdf4c39",
    "tokenizer_config.json": "a1d6bc8734a6f635dc158508bef000f8e2e5a759c7d92f984b2c86e5ff53425b",
    "special_tokens_map.json": "d05497f1da52c5e09554c0cd874037a083e1dc1b9cfd48034d1c717f1afc07a7",
    "sentencepiece.bpe.model": "cfc8146abe2a0488e9e2a0c56de7952f7c11ab059eca145a0a727afce0db2865",
    "onnx/model.onnx": "ca456c06b3a9505ddfd9131408916dd79290368331e7d76bb621f1cba6bc8665",
}
# The second is reachable from mainland China without a proxy. Whoever serves a file, its hash decides.
MODEL_HOSTS = [f"https://huggingface.co/{services.EMBEDDING_MODEL}/resolve/{MODEL_REVISION}",
               f"https://modelscope.cn/models/{services.EMBEDDING_MODEL}/resolve/master"]
CN_PYPI, CN_NPM = "https://pypi.tuna.tsinghua.edu.cn/simple", "https://registry.npmmirror.com"
NODE_MINIMUM = (20, 9)


class Stop(Exception):
    """Something the user has to know; the text says what to do."""


def say(text: str) -> None:
    print(text, flush=True)


def run(command: list[str], *, env: dict[str, str] | None = None, cwd: Path = SOURCE, hint: str = "") -> None:
    say("  + " + " ".join(str(part) for part in command)[:300])
    try:
        subprocess.run([str(part) for part in command], cwd=cwd, env={**os.environ, **(env or {})}, check=True)
    except (OSError, subprocess.CalledProcessError) as error:
        raise Stop(f"这一步没有成功：{command[0]}（{error}）。{hint}") from error


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def write(path: Path, text: str, *, private: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if private and os.name != "nt":
        path.chmod(0o600)


def write_json(path: Path, value: object, **options: bool) -> None:
    write(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n", **options)


def merge_missing(path: Path, defaults: dict) -> dict:
    """Keep every value somebody set; add only what is not there."""
    current = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    merged = {**defaults, **current}
    if merged != current:
        write_json(path, merged)
    return merged


# --- checks ---------------------------------------------------------------------------------------------------------

def check_computer() -> str:
    if (ROOT / "state" / "runtime-deploy.json").exists():
        raise Stop("这台电脑上的 EP 由 scripts/deploy-runtime.py 维护，安装器不会改动它。请用那个脚本更新。")
    uv = os.environ.get("UV") or shutil.which("uv")
    if not uv:
        raise Stop("没有找到 uv。请运行 scripts/install.sh（macOS、Linux）或 scripts/install.ps1（Windows），它们会自动装好。")
    system, machine = platform.system(), platform.machine().lower()
    if system == "Darwin" and int((platform.mac_ver()[0] or "14").split(".")[0]) < 14:
        raise Stop("自带数据库需要 macOS 14 或更新的系统。可以升级系统，或用 --database-url 指定自己的 PostgreSQL。")
    if system == "Windows" and machine not in ("amd64", "x86_64"):
        raise Stop("自带数据库目前只有 64 位 x86 的 Windows 版本。可以用 --database-url 指定自己的 PostgreSQL。")
    if system == "Linux" and platform.libc_ver()[0] != "glibc":
        raise Stop("自带数据库需要 glibc（Ubuntu 22.04 及更新的系统可用；Alpine 不行）。")
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        raise Stop("请不要用 root 或 sudo 安装：数据库拒绝以 root 运行。换成你平时的用户再执行一次。")
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    free = shutil.disk_usage(ROOT).free / 1e9
    if free < 6:
        raise Stop(f"磁盘只剩 {free:.1f} GB，安装需要约 6 GB。清理一些空间后重新运行。")
    return uv


def port_free(port: int) -> bool:
    if services.port_open(port):
        return False
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        if os.name != "nt":
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def choose_ports(before: dict[str, int]) -> dict[str, int]:
    chosen: dict[str, int] = {}
    kept = {**services.DEFAULT_PORTS, **before}  # one part that has to move does not push another off its port
    for name, default in services.DEFAULT_PORTS.items():
        wanted = before.get(name, default)
        port = next((p for p in range(wanted, wanted + 2000, 10) if (p == wanted or p not in kept.values()) and p not in chosen.values() and port_free(p)), None)
        if port is None:
            raise Stop(f"找不到给 {name} 用的空闲端口（从 {wanted} 开始）。")
        if port != wanted:
            say(f"  端口 {wanted} 已被别的程序占用，{name} 改用 {port}")
        chosen[name] = port
    return chosen


def existing_values() -> tuple[str | None, str | None]:
    """(bank, database URL) of an installation put together by hand from the former instructions."""
    bank = None
    guidance = ROOT / "guidance-v1" / "guidance-v1.json"
    if guidance.is_file():
        bank = json.loads(guidance.read_text(encoding="utf-8")).get("bank_id")
    for path in (ROOT / "profiles" / "evolving-profile-api.env", SOURCE / ".env"):
        address = services.read_env(path).get("EVOLVING_PROFILE_API_DATABASE_URL", "")
        if address.startswith("postgres"):
            return bank, address
    return bank, None


# --- parts ----------------------------------------------------------------------------------------------------------

def install_python(uv: str, mirror: bool) -> Path:
    folder = RUNTIME / "python-3.11"
    python = services.python_of(RUNTIME)
    if not python.is_file():
        run([uv, "venv", "--python", "3.11", "--clear", folder],
            hint="Python 3.11 没有下载下来，重新运行会接着装。国内可加 --mirror cn，或先设置 https_proxy 代理。")
    listing = ROOT / "state" / "requirements.txt"
    listing.parent.mkdir(parents=True, exist_ok=True)
    run([uv, "export", "--quiet", "--frozen", "--project", SOURCE / "api", "--no-dev", "--no-emit-project",
         "--extra", "embedded-db", "--extra", "local-onnx", "--extra", "topics", "--output-file", listing])
    index = ["--default-index", CN_PYPI] if mirror else []
    run([uv, "pip", "sync", "--python", python, "--require-hashes", *index, listing],
        hint="多半是网络中断，重新运行会接着装。国内可加 --mirror cn。")
    # Every process started with this Python learns this installation's addresses, whoever starts it.
    done = subprocess.run([python, "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
                          capture_output=True, text=True, check=True)
    packages = Path(done.stdout.strip())
    shutil.copy2(SOURCE / "v6" / "ep_local_settings.py", packages / "ep_local_settings.py")
    write(packages / "ep_local_settings.pth", "import ep_local_settings\n")
    return python


def install_code() -> None:
    for name, target in LAYOUT.items():
        if name == "scripts":
            target.mkdir(parents=True, exist_ok=True)
            for path in (SOURCE / name).glob("*.py"):
                if not path.name.startswith("test_"):
                    shutil.copy2(path, target / path.name)
            continue
        fresh = target.with_name(target.name + ".new")
        shutil.rmtree(fresh, ignore_errors=True)
        shutil.copytree(SOURCE / name, fresh, ignore=SKIPPED)
        if target in (ROOT / "events", ROOT / "claude-code"):
            # These two folders hold recorded data beside the code.
            shutil.copytree(fresh, target, dirs_exist_ok=True)
            shutil.rmtree(fresh)
            continue
        shutil.rmtree(target, ignore_errors=True)
        fresh.replace(target)
    shutil.copy2(SOURCE / "VERSION", RUNTIME / "VERSION")
    # The source folder may be deleted; whoever repairs this installation later, person or agent, finds the guide here.
    for name, target in (("AGENT-SETUP-中文.md", "AGENT-GUIDE.md"), ("AGENT-SETUP.md", "AGENT-GUIDE-EN.md")):
        text = (SOURCE / "docs" / name).read_text(encoding="utf-8")
        write(ROOT / target, re.sub(r"\]\((?!https?:|#)([^)]+)\)", rf"]({DOCS_URL}/\1)", text))


def download(url: str, target: Path, digest: str) -> None:
    partial = target.with_name(target.name + ".part")
    have = partial.stat().st_size if partial.is_file() else 0
    request = urllib.request.Request(url, headers={"User-Agent": "installer", **({"Range": f"bytes={have}-"} if have else {})})
    try:
        response = urllib.request.urlopen(request, timeout=60)
    except urllib.error.HTTPError as error:
        if error.code == 416:  # the kept part is not the start of this file
            partial.unlink(missing_ok=True)
        raise
    with response, partial.open("ab" if have and response.status == 206 else "wb") as stream:
        total = int(response.headers.get("Content-Length") or 0) + (have if response.status == 206 else 0)
        shown = 0.0
        while block := response.read(1 << 20):
            stream.write(block)
            if total > 50_000_000 and time.monotonic() - shown > 10:
                shown = time.monotonic()
                say(f"    {stream.tell() / 1e6:.0f} / {total / 1e6:.0f} MB")
    if sha256(partial) != digest:
        partial.unlink()
        raise OSError("下载内容校验不一致")
    partial.replace(target)


def install_models(mirror: bool, python: Path) -> None:
    folder = services.embedding_folder(ROOT)
    hosts = MODEL_HOSTS[::-1] if mirror else list(MODEL_HOSTS)
    for name, digest in MODEL_FILES.items():
        target = folder / name
        if target.is_file() and sha256(target) == digest:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        problem: Exception | None = None
        for host in hosts * 3:
            try:
                download(f"{host}/{name}", target, digest)
                hosts.sort(key=lambda other: other != host)  # the one that answered goes first from now on
                break
            except (OSError, ValueError) as error:
                problem = error
                say(f"  {host.split('/')[2]} 没有下载成功（{error}），换一个地址再试")
                time.sleep(3)
        else:
            raise Stop(f"向量模型文件 {name} 下载不下来（{problem}）。检查网络后重新运行，会从断开的地方继续。")
    # Token counting needs one table that is otherwise fetched from abroad on first use; a dependency ships it.
    script = ("import importlib.util, pathlib, shutil, sys\n"
              "found = pathlib.Path(importlib.util.find_spec('litellm').origin).parent / 'litellm_core_utils' / 'tokenizers'\n"
              "name = '9b5ad71b2ce5302211f9c61530b329a4922fc6a4'\n"
              "target = pathlib.Path(sys.argv[1]); target.mkdir(parents=True, exist_ok=True)\n"
              "shutil.copy2(found / name, target / name)\n"
              "import tiktoken; tiktoken.get_encoding('cl100k_base')\n")
    table = ROOT / "models" / "tiktoken"
    run([python, "-c", script, table], env={"TIKTOKEN_CACHE_DIR": str(table)})


def node_version(node: str | None) -> tuple[int, ...]:
    try:
        text = subprocess.run([node, "--version"], capture_output=True, text=True, check=True).stdout if node else ""
        return tuple(int(part) for part in text.strip().lstrip("v").split(".")[:2])
    except (OSError, ValueError, subprocess.CalledProcessError):
        return ()


def console_sources() -> str:
    """One hash over everything the console is built from."""
    made = {"node_modules", ".next", "standalone", "dist"}
    digest = hashlib.sha256((SOURCE / "package-lock.json").read_bytes())
    for folder in (SOURCE / "console", SOURCE / "evolving-client"):
        for current, names, files in os.walk(folder):
            names[:] = sorted(set(names) - made)
            for name in sorted(files):
                path = Path(current) / name
                if name not in ("next-env.d.ts",) and not name.endswith(".tsbuildinfo"):
                    digest.update(path.relative_to(SOURCE).as_posix().encode() + path.read_bytes())
    return digest.hexdigest()


def install_console(uv: str, mirror: bool) -> str:
    """Build the web console and return the Node.js that runs it."""
    node, npm = shutil.which("node"), shutil.which("npm")
    if not npm or node_version(node) < NODE_MINIMUM:
        say("  没有合适的 Node.js，装一份只给 EP 用的")
        folder = RUNTIME / "node"
        if not folder.is_dir():
            run([uv, "venv", "--python", "3.11", folder])
        python = folder / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        run([uv, "pip", "install", "--python", python, *(["--default-index", CN_PYPI] if mirror else []), "nodejs-wheel>=22,<25"])
        tools = python.parent
        node = str(tools / ("node.exe" if os.name == "nt" else "node"))
        npm = str(tools / ("npm.exe" if os.name == "nt" else "npm"))
        found = subprocess.run([node, "-p", "process.execPath"], capture_output=True, text=True, check=False)
        node = found.stdout.strip() or node  # the real program, not the wrapper script
    target, fresh, sources = RUNTIME / "console", RUNTIME / "console.new", console_sources()
    stamp = target / "built-from.txt"
    if stamp.is_file() and stamp.read_text(encoding="utf-8") == sources:
        say("  网页没有变化，不用重新编译")
        return str(Path(node).resolve())
    env = {"PATH": str(Path(npm).parent) + os.pathsep + str(Path(node).parent) + os.pathsep + os.environ["PATH"],
           "PORT": "", "NEXT_TELEMETRY_DISABLED": "1"}
    if mirror:
        env["npm_config_registry"] = CN_NPM
    hint = "多半是网络中断，重新运行即可；国内可加 --mirror cn，或用 --no-console 先不装网页。"
    run([npm, "ci", "--no-audit", "--no-fund"], env=env, hint=hint)
    run([npm, "run", "build", "--workspace=@evolving-profile/client"], env=env, hint=hint)
    run([npm, "run", "build", "--workspace=@evolving-profile/console"], env=env, hint=hint)
    shutil.rmtree(fresh, ignore_errors=True)
    shutil.copytree(SOURCE / "console" / "standalone", fresh, symlinks=True)
    write(fresh / "built-from.txt", sources)
    shutil.rmtree(target, ignore_errors=True)
    fresh.replace(target)
    return str(Path(node).resolve())


# --- settings -------------------------------------------------------------------------------------------------------

def ask_model(args: argparse.Namespace, saved: dict[str, str]) -> dict[str, str]:
    prefix = "EVOLVING_PROFILE_API_LLM_"
    if saved.get(prefix + "API_KEY") and not args.llm_model:
        return {}
    # ratchet: read once by the installer, not a switch
    base, model, key = args.llm_base_url, args.llm_model, os.environ.get("EP_LLM_API_KEY", "")
    if not model and not args.yes and sys.stdin.isatty():
        say("\n大模型用来把对话提炼成记忆，任何 OpenAI 兼容接口都可以。现在没有就直接回车，以后可在网页里补。")
        base = input("  接口地址（例如 https://api.openai.com/v1）：").strip()
        if base:
            model = input("  模型名：").strip()
            key = key or getpass.getpass("  API Key（输入时不显示）：").strip()
    if not (base and model):
        return {} if saved.get(prefix + "PROVIDER") else {prefix + "PROVIDER": "none"}
    if not key:
        raise Stop("给了模型但没有密钥。请把密钥放进环境变量 EP_LLM_API_KEY 再运行；本机免密钥的模型随便填一个值即可。")
    test_model(base, model, key)
    return {prefix + "PROVIDER": "openai", prefix + "BASE_URL": base.rstrip("/"), prefix + "MODEL": model, prefix + "API_KEY": key}


def test_model(base: str, model: str, key: str) -> None:
    body = json.dumps({"model": model, "messages": [{"role": "user", "content": "回复 OK"}]}).encode()
    # ratchet: one test request, sent before EP is installed
    request = urllib.request.Request(base.rstrip("/") + "/chat/completions", data=body, method="POST", headers={
        "Content-Type": "application/json", "Authorization": f"Bearer {key}", "User-Agent": "installer"})
    try:
        with urllib.request.urlopen(request, timeout=90) as response:
            json.loads(response.read())["choices"][0]
        say("  大模型测试通过")
    except urllib.error.HTTPError as error:
        reason = {401: "密钥不对", 403: "密钥没有权限", 404: "地址或模型名不对（地址通常以 /v1 结尾）", 429: "额度用完或请求太频繁"}
        raise Stop(f"大模型没有测通：{reason.get(error.code, '接口返回错误')}（HTTP {error.code}）。改好后重新运行。") from error
    except (OSError, ValueError, KeyError, IndexError, TypeError) as error:
        raise Stop(f"大模型没有测通：{type(error).__name__} {error}。检查接口地址和网络后重新运行。") from error


def write_settings(setup: dict, model: dict[str, str]) -> None:
    root, embedding = ROOT, services.embedding_folder(ROOT)
    prefix = "EVOLVING_PROFILE_API_"
    profile = root / "profiles" / "evolving-profile-api.env"
    values = {
        prefix + "EMBEDDINGS_PROVIDER": "onnx", prefix + "EMBEDDINGS_ONNX_MODEL_ID": services.EMBEDDING_MODEL,
        prefix + "EMBEDDINGS_ONNX_MODEL_PATH": str(embedding / "onnx" / "model.onnx"),
        prefix + "EMBEDDINGS_ONNX_TOKENIZER_NAME_OR_PATH": str(embedding),
        prefix + "EMBEDDINGS_ONNX_FILE": "onnx/model.onnx", prefix + "EMBEDDINGS_ONNX_DIMENSIONS": "384",
        prefix + "EMBEDDINGS_ONNX_MAX_TOKENS": "512", prefix + "EMBEDDINGS_ONNX_POOLING": "mean",
        prefix + "EMBEDDINGS_ONNX_NORMALIZE": "true", prefix + "EMBEDDINGS_ONNX_QUERY_PREFIX": "query: ",
        prefix + "EMBEDDINGS_ONNX_PASSAGE_PREFIX": "passage: ", prefix + "RERANKER_PROVIDER": "rrf",
        prefix + "WORKER_ENABLED": "false", prefix + "RUN_MIGRATIONS_ON_STARTUP": "true",
        prefix + "SKIP_LLM_VERIFICATION": "true",  # a model that is down for a moment must not stop the whole system
        prefix + "TEXT_SEARCH_EXTENSION_NATIVE_LANGUAGE": "simple", prefix + "NATIVE_CJK_BANKS": setup["bank_id"],
        prefix + "SOURCE_SEARCH_BANKS": setup["bank_id"], prefix + "RECALL_CJK_BM25": "true",
        prefix + "LLM_MAX_CONCURRENT": "4", prefix + "WORKER_MAX_SLOTS": "4",
        **services.read_env(profile), **model,
    }
    # Decided in state/setup.json; repeated here because the event ledger and the health watch read it from this file.
    values.update({name: value for name, value in services.database_env(setup).items() if name.startswith(prefix)})
    lines = [f"{key}='{value}'" if value != value.strip() else f"{key}={value}" for key, value in values.items()]
    write_json(root / "state" / "setup.json", setup, private=True)  # first: what it says about the database counts
    write(profile, "\n".join(lines) + "\n", private=True)
    write_json(root / "state" / "local-env.json", services.local_env(root, setup), private=True)
    merge_missing(root / "guidance-v1" / "guidance-v1.json", {
        "registry": str(root / "guidance-v1" / "guidance.sqlite3"), "bank_id": setup["bank_id"],
        "owner_token": secrets.token_hex(16)})
    contract = json.loads((SOURCE / "config" / "install-controller-contract.example.json").read_text(encoding="utf-8"))
    merge_missing(root / "memory-contract-v5.json", contract)
    policy = json.loads((SOURCE / "config" / "install-access-policy.example.json").read_text(encoding="utf-8"))
    policy["sharedBank"] = setup["bank_id"]
    merge_missing(root / "memory-access-policy-v3.json", policy)
    hooks = root / "codex.json"
    merge_missing(hooks, {
        "autoRecall": True, "autoRetain": True, "agentOwnedGuidance": True, "backgroundRetainWorkerEnabled": True,
        "taskHandoffEnabled": True, "retainMode": "token-batch", "retainEveryNTurns": 1, "retainOverlapTurns": 0,
        "retainTailMinAgeSeconds": 600, "recallTypes": ["observation", "world", "experience"],
        "recallPreferObservations": True, "recallContextTurns": 3, "recallMaxTokens": 1800, "recallTimeout": 20,
        "memoryRouterV4Enabled": True, "memoryRouterV4PolicyPath": str(root / "memory-access-policy-v3.json"),
        "memoryRouterV4Role": "codex", "diagnosticCwds": [str(root / "probe-workspace")],
        "retainExcludedCwds": [str(root / "probe-workspace")]})
    # Addresses follow this installation even when an older file had others.
    current = json.loads(hooks.read_text(encoding="utf-8"))
    write_json(hooks, {**current, "bankId": setup["bank_id"], "evolvingProfileApiUrl": services.url(setup, "controller"),
                       "evolvingProfileControllerUrl": services.url(setup, "controller"),
                       "memoryEffectivenessFeedbackUrl": services.url(setup, "controller") + "/v1/feedback"})
    (root / "probe-workspace").mkdir(exist_ok=True)
    # Session summaries are written only where a settings file says so. The settings page starts from the same values.
    merge_missing(root / "config" / "runtime-settings.json", {
        "schema": "evolving-profile.runtime-settings.v1",
        "routing": {"mode": "auto", "ep_enabled": True, "external_rag_enabled": False, "allow_parallel": False,
                    "conflict_policy": "show_both"},
        "modules": {"scenario_summary": {"record": True, "retrieve": True, "inject": True}}})


def retry_failed_jobs() -> None:
    """What failed with the former version is tried again now, not after its hours of waiting."""
    store = ROOT / "state" / "v6-scheduler.sqlite3"
    if store.is_file():
        with sqlite3.connect(store) as db:
            db.execute("UPDATE job_state SET next_due_at=0, consecutive_failures=0 WHERE last_status IN ('error', 'partial')")
        db.close()


def write_command(python: Path) -> Path:
    """``ep``: one short command for everything after the installation."""
    if os.name == "nt":
        path = ROOT / "bin" / "ep.cmd"
        write(path, f'@echo off\r\nset "PYTHONPATH={RUNTIME}"\r\nset "PYTHONUTF8=1"\r\n"{python}" -P -m v6.ep %*\r\n')
        return path
    path = ROOT / "bin" / "ep"
    write(path, f'#!/bin/sh\nPYTHONPATH="{RUNTIME}" exec "{python}" -P -m v6.ep "$@"\n')
    path.chmod(0o755)
    return path


def retire_former_autostart() -> None:
    """Up to 7.1.0 the installer registered two services that never found the rest of the system."""
    if platform.system() == "Darwin":
        for name in ("v6-model-router", "v6-daemon"):
            plist = Path.home() / "Library" / "LaunchAgents" / f"com.evolving-profile.{name}.plist"
            if plist.exists():
                subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/com.evolving-profile.{name}"],
                               capture_output=True, check=False)
                plist.unlink()
    elif platform.system() == "Windows":
        for name in ("v6_model_router", "v6_daemon"):
            subprocess.run(["schtasks", "/Delete", "/F", "/TN", f"EvolvingProfile_{name}"], capture_output=True, check=False)
    else:
        for name in ("v6-model-router", "v6-daemon"):
            unit = Path.home() / ".config" / "systemd" / "user" / f"evolving-profile-{name}.service"
            if unit.exists():
                subprocess.run(["systemctl", "--user", "disable", "--now", unit.name], capture_output=True, check=False)
                unit.unlink()


# --- the two commands -----------------------------------------------------------------------------------------------

def install(args: argparse.Namespace) -> int:
    version = (SOURCE / "VERSION").read_text(encoding="utf-8").strip()
    say(f"Evolving Profile {version} 安装到 {ROOT}")
    uv = check_computer()
    setup_file = ROOT / "state" / "setup.json"
    old_bank, old_database = existing_values()
    first = not setup_file.is_file()
    if first:
        setup = {"bank_id": old_bank or BANK, "database_password": secrets.token_hex(16), "database_url": old_database}
        retire_former_autostart()
    else:
        setup = services.read_setup(ROOT)
        say("  已经装过，这次是更新或修复；先停下正在运行的服务")
        if not args.dry_run and not services.request_stop(ROOT):
            raise Stop("正在运行的 EP 停不下来。重启电脑后再运行一次安装命令。")
    if args.database_url:
        setup["database_url"] = args.database_url
    if first or not args.dry_run:  # a dry run leaves EP running, on the very ports it would look at
        setup["ports"] = choose_ports(setup.get("ports", {}))
    if args.dry_run:
        say("  只预演：上面的检查通过了，没有安装任何东西。")
        say(f"  会接入的软件：{', '.join(host_connect.found()) or '没有找到'}")
        return 0
    mirror = args.mirror == "cn"

    say("\n[1/6] 大模型")
    model = ask_model(args, services.read_env(ROOT / "profiles" / "evolving-profile-api.env"))
    say("\n[2/6] Python 和依赖（约 1 GB，第一次需要几分钟）")
    python = install_python(uv, mirror)
    say("\n[3/6] 本机向量模型（约 490 MB）")
    install_models(mirror, python)
    say("\n[4/6] 程序和设置")
    install_code()
    write_settings(setup, model)
    retry_failed_jobs()
    command = write_command(python)
    say("\n[5/6] 网页控制台")
    if args.no_console:
        say("  按要求跳过")
    else:
        setup["node"] = install_console(uv, mirror)
        write_json(setup_file, setup, private=True)
    say("\n[6/6] 启动、接入软件、体检（第一次启动要建库，约 1 到 5 分钟）")
    if args.no_autostart:
        autostart._start_detached(autostart.build_service_specs(RUNTIME, ROOT)[0])
        say("  已启动；按要求没有设置开机自启")
    else:
        result = autostart.install_autostart(RUNTIME, ROOT)
        entry = result["services"][0]
        say("  已启动，并会随电脑启动" if entry["registered"]
            else f"  已启动，但这个系统不能登记开机自启（{entry['detail']}）。重启后运行：{command} start")
    if not wait_until_ready():
        run([command, "doctor"], hint=f"日志在 {ROOT / 'logs'}。")
    names = [] if args.hosts == "none" else args.hosts.split(",") if args.hosts else host_connect.found()
    for name, row in host_connect.apply(ROOT, names).items():
        say(f"  {name}：{row['detail']}" if row["ok"] else f"  {name} 没有接上：{row['detail']}")
    if not names:
        say("  没有接入任何软件。以后装了 Claude Code 或 Codex，运行：" + f"{command} connect")
    run([command, "doctor"], hint=f"上面写着没通过的项目和原因；日志在 {ROOT / 'logs'}。")
    say(f"\n装好了。网页：{services.url(setup, 'console')}/zh-CN" if setup.get("node") else "\n装好了。")
    say(f"以后要用的命令：{command} status | doctor | restart | stop | connect")
    if "none" in model.values():
        say("还没有配置大模型：对话会照常记录并能查到原文，但不会提炼成结论。可在网页的“记忆库配置”里补上。")
    return 0


def wait_until_ready(seconds: float = 900) -> bool:
    limit, waiting, started = time.monotonic() + seconds, None, time.strftime("%Y-%m-%d %H:%M:%S")
    while time.monotonic() < limit:
        rows = services.status(ROOT)["services"]
        missing = [name for name, ready in rows.items() if not ready]
        if not missing:
            return True
        if missing != waiting:
            say(f"  等待：{', '.join(missing)}")
            waiting = missing
        for name in missing:
            if ended(name, started) >= 4:
                log = ROOT / "logs" / f"{name}.log"
                raise Stop(f"{name} 一启动就退出，已经试了几次。它的日志里的关键几行：\n"
                           + "\n".join(f"    {line}" for line in services.telling_lines(log, 12))
                           + f"\n完整日志：{log}")
        time.sleep(3)
    return False


def ended(name: str, since: str) -> int:
    """How often the supervisor saw this service stop since the installer started it."""
    log = ROOT / "logs" / "services.log"
    lines = log.read_text(encoding="utf-8", errors="replace").splitlines() if log.is_file() else []
    return sum(line[:19] >= since and f" {name} ended with " in line for line in lines)


def uninstall() -> int:
    if (ROOT / "state" / "runtime-deploy.json").exists():
        raise Stop("这台电脑上的 EP 由 scripts/deploy-runtime.py 维护，安装器不会改动它。")
    if not (ROOT / "state" / "setup.json").is_file():
        raise Stop("这台电脑上没有用这个安装器装过 EP。")
    for name, row in host_connect.apply(ROOT, host_connect.found(), on=False).items():
        say(f"  {name}：{row['detail']}")
    services.request_stop(ROOT)
    autostart.uninstall_autostart(ROOT)
    say(f"已停止并断开。记忆和程序仍在 {ROOT}；确定不要了，自己删除这个文件夹即可。")
    return 0


@contextlib.contextmanager
def only_one():
    """An agent whose command was cut off by a time limit starts the installer again while the first still runs."""
    sys.path.append(str(SOURCE / "guidance"))
    import ep_platform_lock

    path = Path.home() / ".evolving-profile-install.lock"
    with path.open("a+b") as lock:
        try:
            ep_platform_lock.flock(lock, ep_platform_lock.LOCK_EX | ep_platform_lock.LOCK_NB)
        except OSError as error:
            raise Stop("另一个安装正在进行。等它结束，不要重复启动；它的进度在它自己的输出里。") from error
        yield
    path.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--llm-base-url", default="")
    parser.add_argument("--llm-model", default="")
    parser.add_argument("--hosts", default="")
    parser.add_argument("--database-url", default="")
    parser.add_argument("--mirror", choices=("cn",))
    parser.add_argument("--no-autostart", action="store_true")
    parser.add_argument("--no-console", action="store_true")
    parser.add_argument("--yes", action="store_true", help="ask nothing")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--uninstall", action="store_true")
    args = parser.parse_args()
    try:
        with only_one():
            return uninstall() if args.uninstall else install(args)
    except Stop as problem:
        say(f"\n没有完成：{problem}")
        say(f"处理办法见 {SOURCE / 'docs' / 'AGENT-SETUP-中文.md'} 的“排查表”。")
        return 1
    except KeyboardInterrupt:
        say("\n已中断。重新运行同一条命令会接着装。")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
