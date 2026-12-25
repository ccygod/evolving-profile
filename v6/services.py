"""One process that keeps a complete local EP running (macOS / Windows / Linux).

``scripts/install.py`` lays the code out under ``<state root>/runtime`` and registers this supervisor as the
only thing that starts with the computer. It starts the parts in the order they need each other, restarts one
that ends, and hands every part the same settings, so no address, bank or password is written down twice.

    python -m v6.services run       stay in the foreground and keep everything running
    python -m v6.services stop      ask the running supervisor to stop
    python -m v6.services status    what answers right now (JSON)

The ports, the bank and the database password come from ``<state root>/state/setup.json``. The same values lie in
``state/local-env.json`` for every other process that uses this installation's Python (hooks, MCP, scripts run by
hand): ``ep_local_settings`` in its site-packages reads that file at start.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass, field
from importlib.util import find_spec
from pathlib import Path
from urllib.parse import unquote, urlsplit

PG_USER = "evolving_profile_admin"
PG_DATABASE = "evolving_profile"
# Every port a complete installation listens on. The installer takes another one when a port is in use.
DEFAULT_PORTS = {"database": 15432, "api": 12088, "worker": 12089, "controller": 12079, "status": 12098,
                 "model-router": 12095, "scheduler": 12096, "console": 9999}
EMBEDDING_MODEL = "intfloat/multilingual-e5-small"
WINDOWS = os.name == "nt"


@dataclass
class Service:
    name: str
    command: list[str]
    cwd: Path
    env: dict[str, str] = field(default_factory=dict)
    ready_url: str | None = None
    ready_port: int | None = None
    ready_seconds: float = 120.0


def default_state_root() -> Path:
    return Path(os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or Path.home() / ".evolving-profile")


def embedding_folder(root: Path) -> Path:
    return root / "models" / "multilingual-e5-small"


def python_of(runtime: Path) -> Path:
    base = runtime / "python-3.11"
    return base / "Scripts" / "python.exe" if WINDOWS else base / "bin" / "python"


def read_env(path: Path) -> dict[str, str]:
    """Plain KEY=value lines; no shell expressions."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip("'\"") if value.strip()[:1] in "'\"" else value.strip()
    return values


def read_setup(root: Path) -> dict:
    return json.loads((root / "state" / "setup.json").read_text(encoding="utf-8"))


def url(setup: dict, name: str) -> str:
    return f"http://127.0.0.1:{setup['ports'][name]}"


def database_env(setup: dict) -> dict[str, str]:
    """For parts that take a URL and for parts that name only a port and leave the rest to these variables."""
    address = setup.get("database_url") or (f"postgresql://{PG_USER}:{setup['database_password']}@127.0.0.1:"
                                            f"{setup['ports']['database']}/{PG_DATABASE}")
    parsed = urlsplit(address)
    values = {"PGHOST": parsed.hostname, "PGPORT": str(parsed.port or 5432), "PGUSER": unquote(parsed.username or ""),
              "PGDATABASE": parsed.path.lstrip("/"), "PGPASSWORD": unquote(parsed.password or "")}
    return {"EVOLVING_PROFILE_API_DATABASE_URL": address, **{k: v for k, v in values.items() if v}}


def local_env(root: Path, setup: dict) -> dict[str, str]:
    """The addresses and names every EP process of this installation needs, in one place."""
    return {
        "EVOLVING_PROFILE_STATE_ROOT": str(root), "EP_DATA_ROOT": str(root), "EP_CODE_ROOT": str(root / "runtime"),
        "EVOLVING_PROFILE_RUNTIME_ROOT": str(root / "runtime"), "EVOLVING_PROFILE_BANK_ID": setup["bank_id"],
        "EVOLVING_PROFILE_GUIDANCE_BANK_ID": setup["bank_id"],
        "EVOLVING_PROFILE_API_URL": url(setup, "api"), "EVOLVING_PROFILE_SOURCE_API_URL": url(setup, "api"),
        "EP_API_BASE": url(setup, "api"), "EP_KB_ENCODER_URL": url(setup, "api"),
        "EVOLVING_PROFILE_GUIDANCE_SEMANTIC_API_BASE": url(setup, "api"),
        "EVOLVING_PROFILE_CONTROLLER_URL": url(setup, "controller"),
        # ratchet: handed to a child process, not a switch
        "EVOLVING_PROFILE_CONTROLLER_API_URL": url(setup, "controller"),
        "EVOLVING_PROFILE_STATUS_API_URL": url(setup, "status"),
        # ratchet: handed to a child process, not a switch
        "EVOLVING_PROFILE_WORKER_URL": url(setup, "worker"), "EVOLVING_PROFILE_SCHEDULER_URL": url(setup, "scheduler"),
        # ratchet: handed to a child process, not a switch
        "EVOLVING_PROFILE_ROUTER_URL": url(setup, "model-router"), "EVOLVING_PROFILE_CONSOLE_URL": url(setup, "console"),
        "TIKTOKEN_CACHE_DIR": str(root / "models" / "tiktoken"),
        "EVOLVING_PROFILE_GUIDANCE_CONFIG": str(root / "guidance-v1" / "guidance-v1.json"),
        "EVOLVING_PROFILE_GUIDANCE_SRC": str(root / "runtime" / "guidance"),
        **database_env(setup),
    }


def database_programs() -> list[str]:
    return [str(path) for path in sorted((Path.home() / ".pg0" / "installation").glob("*/bin"), reverse=True)]


def settings_files(root: Path) -> list[Path]:
    """What the settings pages write. A later file wins, as in the author's own start scripts."""
    return [root / "profiles" / "evolving-profile-api.env", root / "config" / "retrieval-models.env",
            root / "config" / "local-models.env"]


def shared_env(root: Path, setup: dict) -> dict[str, str]:
    env = dict(os.environ)
    for path in settings_files(root):
        env.update(read_env(path))
    env.update(local_env(root, setup))
    if env.get("EVOLVING_PROFILE_API_EMBEDDINGS_ONNX_MODEL_ID") != EMBEDDING_MODEL:
        # Another model was chosen later: the files the installer downloaded are not that model's.
        for name in ("EVOLVING_PROFILE_API_EMBEDDINGS_ONNX_MODEL_PATH", "EVOLVING_PROFILE_API_EMBEDDINGS_ONNX_TOKENIZER_NAME_OR_PATH"):
            if env.get(name, "").startswith(str(embedding_folder(root))):
                del env[name]
    if env.get("EVOLVING_PROFILE_API_RERANKER_PROVIDER") == "local" and not find_spec("sentence_transformers"):
        env["EVOLVING_PROFILE_API_RERANKER_PROVIDER"] = "rrf"  # the settings page's default needs a 2 GB extra
    env.update({
        # ratchet: handed to a child process, not a switch
        "EP_SUPERVISED": "1",  # settings pages: a saved change is applied by this supervisor
        "HAM_OS_STATE_ROOT": str(root / "memory-os"), "HAM_CONTRACT": str(root / "memory-contract-v5.json"),
        "HAM_CAPTURE_STATE_DIR": str(root / "memory-os" / "capture"),
        "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
        # Scripts that call `python3` get this installation's own Python.
        # Scripts that call psql or pg_dump get the database's own.
        "PATH": os.pathsep.join([str(python_of(root / "runtime").parent), env.get("PATH", ""), *database_programs()]),
    })
    return env


def has_model(root: Path) -> bool:
    return bool(read_env(root / "profiles" / "evolving-profile-api.env").get("EVOLVING_PROFILE_API_LLM_API_KEY"))


def build_services(root: Path, setup: dict) -> list[Service]:
    """Everything after the database, in starting order."""
    runtime, py, ports = root / "runtime", str(python_of(root / "runtime")), setup["ports"]

    def path(*names: str) -> dict[str, str]:
        return {"PYTHONPATH": os.pathsep.join(str(runtime / n) if n != "." else str(runtime) for n in names)}

    parts = [
        # The first start creates the tables and loads the embedding model.
        Service("api", [py, "-m", "evolving_profile_api.main", "--host", "127.0.0.1", "--port", str(ports["api"]),
                        "--idle-timeout", "0"], runtime, path("api"), ready_url=url(setup, "api") + "/health",
                ready_seconds=420),
        Service("controller", [py, str(runtime / "controller" / "controller.py"), "--host", "127.0.0.1",
                               "--port", str(ports["controller"]), "--upstream", url(setup, "api")],
                runtime / "controller", path("controller", "host-adapter", "guidance", "ham-os"),
                ready_url=url(setup, "controller") + "/health", ready_seconds=120),
        Service("worker", [py, "-m", "evolving_profile_api.worker.main", "--http-host", "127.0.0.1",
                           "--http-port", str(ports["worker"]), "--poll-interval", "500"], runtime,
                {**path("api"), "EVOLVING_PROFILE_API_ENCODER_URL": url(setup, "api"),
                 "EVOLVING_PROFILE_API_WORKER_ID": "evolving-profile-local-worker"},
                ready_url=url(setup, "worker") + "/health"),
        Service("status", [py, str(runtime / "status" / "evolving_profile_status_server.py")], runtime / "status",
                {**path("status", "guidance", "host-adapter", "controller", "ham-os"),
                 "EVOLVING_PROFILE_STATUS_PORT": str(ports["status"])}, ready_port=ports["status"]),
        Service("scheduler", [py, "-m", "v6.daemon", "--data-root", str(root), "--port", str(ports["scheduler"])],
                runtime, path("."), ready_port=ports["scheduler"]),
    ]
    if has_model(root):
        # Without a model there is nothing to route, and the router refuses to start.
        parts.append(Service("model-router", [py, "-m", "v6.model_router", "--data-root", str(root), "--port",
                                              str(ports["model-router"])], runtime, path("."),
                             ready_port=ports["model-router"]))
    server = runtime / "console" / "server.js"
    if setup.get("node") and server.is_file():
        parts.append(Service(
            "console", [setup["node"], "server.js"], server.parent,
            {"HOSTNAME": "127.0.0.1", "PORT": str(ports["console"]), "NODE_ENV": "production",
             # ratchet: handed to a child process, not a switch
             "EVOLVING_PROFILE_DATAPLANE_API_URL": url(setup, "controller"), "EVOLVING_PROFILE_PYTHON": py,
             # ratchet: handed to a child process, not a switch
             "EVOLVING_PROFILE_HOST_SOURCE_ROOT": str(runtime),
             # ratchet: handed to a child process, not a switch
             "EVOLVING_PROFILE_RECOVERY_SCRIPT": str(runtime / "host-adapter" / "memory_recovery.py")},
            ready_port=ports["console"]))
    return parts


def port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def answers(url: str, timeout: float = 5) -> bool:
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # never through a system proxy
        with opener.open(url, timeout=timeout) as response:
            return response.status == 200
    except (OSError, ValueError):
        return False


def is_ready(service: Service) -> bool:
    return answers(service.ready_url) if service.ready_url else port_open(service.ready_port or 0)


def database(root: Path, setup: dict):
    from pg0 import Pg0

    return Pg0(name=setup.get("database_instance", "evolving-profile"), port=setup["ports"]["database"], username=PG_USER,
               password=setup["database_password"], database=PG_DATABASE,
               data_dir=str(root / "runtime" / "postgres" / "data"))


def start_database(root: Path, setup: dict) -> None:
    port = setup["ports"]["database"]
    if setup.get("database_url") or port_open(port):  # a server of the user's own is the user's to run
        return
    (root / "runtime" / "postgres").mkdir(parents=True, exist_ok=True)
    database(root, setup).start()
    for _ in range(60):
        if port_open(port):
            return
        time.sleep(1)
    raise RuntimeError("the database did not start listening")


TROUBLE = re.compile(r"error|exception|denied|refused|already in use|no space|not found|fatal|killed", re.IGNORECASE)


def telling_lines(log: Path, tail: int = 4) -> list[str]:
    """What went wrong according to a log: a service says it, then writes many more lines while closing."""
    lines = log.read_text(encoding="utf-8", errors="replace").splitlines()[-120:] if log.is_file() else []
    kept = {i for i in range(len(lines)) if TROUBLE.search(lines[i])}
    chosen = sorted({*sorted(kept)[-6:], *range(max(0, len(lines) - tail), len(lines))})
    return [lines[i][:300] for i in chosen]


def status(root: Path) -> dict:
    setup = read_setup(root)
    rows = {} if setup.get("database_url") else {"database": port_open(setup["ports"]["database"])}
    rows.update({service.name: is_ready(service) for service in build_services(root, setup)})
    version = root / "runtime" / "VERSION"
    return {"ok": all(rows.values()), "services": rows,
            "version": version.read_text(encoding="utf-8").strip() if version.is_file() else "",
            "web": f"{url(setup, 'console')}/zh-CN" if "console" in rows else ""}


def still_ours(pid: int, root: Path) -> bool:
    """Is this process still the one started from here? A number may have been given to another program since.

    Asked of the process, not of its address: the controller, for one, answers "not ready" as soon as the API is gone.
    """
    command = ["tasklist", "/FI", f"PID eq {pid}", "/NH"] if WINDOWS else ["ps", "-ww", "-p", str(pid), "-o", "command="]
    try:
        seen = subprocess.run(command, capture_output=True, text=True, errors="replace", timeout=20, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return any(name in seen.lower() for name in ("python", "node")) if WINDOWS else (
        str(root) in seen or seen.startswith("next-server"))  # the console renames itself


class Supervisor:
    def __init__(self, root: Path):
        self.root, self.setup = root, read_setup(root)
        self.env = shared_env(root, self.setup)
        self.services = build_services(root, self.setup)
        self.running: dict[str, subprocess.Popen] = {}
        self.failures: dict[str, int] = {}
        self.retry_at: dict[str, float] = {}
        self.started_at: dict[str, float] = {}
        self.logs = root / "logs"
        self.stop_file = root / "state" / "services.stop"
        self.pids_file = root / "state" / "services.pids.json"
        self.stopping = False

    def note(self, text: str) -> None:
        print(time.strftime("%Y-%m-%d %H:%M:%S"), text, flush=True)

    def start(self, service: Service) -> None:
        log = self.logs / f"{service.name}.log"
        # A supervised log is written forever: keep one earlier file instead of growing without end.
        if log.exists() and log.stat().st_size > 50 * 1024 * 1024:
            os.replace(log, log.with_suffix(".log.1"))
        options: dict = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if WINDOWS else {}
        with log.open("ab") as stream:
            self.running[service.name] = subprocess.Popen(
                service.command, cwd=service.cwd, env={**self.env, **service.env},
                stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.STDOUT, **options)
        self.started_at[service.name] = time.monotonic()
        fresh = self.pids_file.with_suffix(".tmp")
        fresh.write_text(json.dumps({name: p.pid for name, p in self.running.items()}), encoding="utf-8")  # ratchet: replaced whole below
        os.replace(fresh, self.pids_file)
        self.note(f"started {service.name}")

    def wait(self, service: Service) -> None:
        limit = time.monotonic() + service.ready_seconds
        while time.monotonic() < limit and not self.should_stop():
            if is_ready(service):
                self.note(f"{service.name} is ready")
                return
            if self.running[service.name].poll() is not None:
                break
            time.sleep(1)
        self.note(f"{service.name} is not ready yet; see {self.logs / (service.name + '.log')}")

    def should_stop(self) -> bool:
        return self.stopping or self.stop_file.exists()

    def check(self, service: Service) -> None:
        process = self.running.get(service.name)
        if process is not None and process.poll() is None:
            if time.monotonic() - self.started_at[service.name] > 300:
                self.failures[service.name] = 0
            return
        now = time.monotonic()
        if process is not None and service.name not in self.retry_at:
            count = self.failures[service.name] = self.failures.get(service.name, 0) + 1
            self.retry_at[service.name] = now + min(300, 2 ** min(count, 8))
            self.note(f"{service.name} ended with {process.returncode}; trying again soon")
            return
        if now >= self.retry_at.get(service.name, 0):
            self.retry_at.pop(service.name, None)
            self.start(service)

    def settings_seen(self) -> tuple:
        return tuple(path.stat().st_mtime_ns if path.is_file() else 0 for path in settings_files(self.root))

    def apply_settings(self) -> None:
        """A model or key was saved in the console: the parts that read it at start are started again."""
        self.note("settings changed; restarting api, worker and model router")
        self.env = shared_env(self.root, self.setup)
        self.services = build_services(self.root, self.setup)
        for service in self.services:
            if service.name not in ("api", "worker", "model-router"):
                continue
            process = self.running.pop(service.name, None)
            if process is not None:
                self.end([process])
            self.start(service)
            self.wait(service)

    def end(self, processes: list[subprocess.Popen], seconds: float = 30) -> None:
        alive = [p for p in processes if p.poll() is None]
        for process in alive:
            process.terminate()
        limit = time.monotonic() + seconds
        for process in alive:
            try:
                process.wait(timeout=max(0.1, limit - time.monotonic()))
            except subprocess.TimeoutExpired:
                process.kill()

    def run(self) -> int:
        self.logs.mkdir(parents=True, exist_ok=True)
        sys.path.append(str(self.root / "runtime" / "guidance"))
        import ep_platform_lock

        with (self.root / "state" / "services.lock").open("a+b") as lock:
            try:
                ep_platform_lock.flock(lock, ep_platform_lock.LOCK_EX | ep_platform_lock.LOCK_NB)
            except OSError:
                self.note("another supervisor is already running")
                return 0
            return self.supervise()

    def end_leftovers(self) -> None:
        """Parts of a supervisor that was killed still hold their ports; end them before starting new ones."""
        try:
            left = json.loads(self.pids_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        for name, pid in left.items():
            if not still_ours(pid, self.root):
                continue
            self.note(f"ending {name} left by an earlier run")
            try:
                os.kill(pid, signal.SIGTERM)
                for step in range(40):
                    if not still_ours(pid, self.root):
                        break
                    if step == 30:
                        os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))
                    time.sleep(0.5)
            except OSError:
                continue  # it has just ended

    def supervise(self) -> int:
        self.stop_file.unlink(missing_ok=True)
        self.end_leftovers()
        for name in ("SIGTERM", "SIGINT"):
            signal.signal(getattr(signal, name), lambda *_: setattr(self, "stopping", True))
        start_database(self.root, self.setup)
        self.note("database is ready")
        for service in self.services:
            if self.should_stop():
                break
            self.start(service)
            self.wait(service)
        seen = self.settings_seen()
        while not self.should_stop():
            if self.settings_seen() != seen:
                seen = self.settings_seen()
                self.apply_settings()
            for service in self.services:
                self.check(service)
            if not self.setup.get("database_url") and not port_open(self.setup["ports"]["database"]):
                try:
                    start_database(self.root, self.setup)
                except Exception as error:  # noqa: BLE001  the next round tries again
                    self.note(f"database: {type(error).__name__}: {str(error)[:200]}")
            for _ in range(10):
                if self.should_stop():
                    break
                time.sleep(0.5)
        self.shutdown()
        return 0

    def shutdown(self) -> None:
        self.end(list(self.running.values()))
        try:
            if not self.setup.get("database_url"):
                database(self.root, self.setup).stop()
        except Exception as error:  # noqa: BLE001  nothing else to do while ending
            self.note(f"database stop: {type(error).__name__}: {str(error)[:200]}")
        self.pids_file.unlink(missing_ok=True)
        self.stop_file.unlink(missing_ok=True)
        self.note("stopped")


def supervisor_running(root: Path) -> bool:
    sys.path.append(str(Path(__file__).resolve().parents[1] / "guidance"))
    import ep_platform_lock

    path = root / "state" / "services.lock"
    if not path.is_file():
        return False
    with path.open("a+b") as lock:
        try:
            ep_platform_lock.flock(lock, ep_platform_lock.LOCK_EX | ep_platform_lock.LOCK_NB)
        except OSError:
            return True
        ep_platform_lock.flock(lock, ep_platform_lock.LOCK_UN)
    return False


def stop_leftover_database(root: Path, setup: dict) -> bool:
    """The built-in database outlives a supervisor that was killed. True when it is not running afterwards."""
    data = root / "runtime" / "postgres" / "data"
    if setup.get("database_url") or not (data / "postmaster.pid").is_file():
        return True
    for folder in database_programs():
        program = Path(folder) / ("pg_ctl.exe" if WINDOWS else "pg_ctl")
        if program.is_file():
            subprocess.run([str(program), "-D", str(data), "-m", "fast", "-w", "-t", "60", "stop"], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            break
    return not (data / "postmaster.pid").is_file() or not port_open(setup["ports"]["database"])


def request_stop(root: Path, seconds: float = 120) -> bool:
    """End this installation's own processes; True once they are gone.

    Not judged by the ports: another program may have taken one of them, which is just when a repair is needed.
    """
    limit = time.monotonic() + seconds
    if supervisor_running(root):
        (root / "state" / "services.stop").write_text("stop\n", encoding="utf-8")
        while supervisor_running(root):
            if time.monotonic() > limit:
                return False
            time.sleep(1)
    supervisor = Supervisor(root)  # only for what a killed supervisor left behind
    supervisor.end_leftovers()
    supervisor.pids_file.unlink(missing_ok=True)
    return stop_leftover_database(root, supervisor.setup)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", choices=("run", "stop", "status"))
    parser.add_argument("--state-root", type=Path, default=default_state_root())
    args = parser.parse_args(argv)
    if args.action == "run":
        return Supervisor(args.state_root).run()
    if args.action == "stop":
        stopped = request_stop(args.state_root)
        print("stopped" if stopped else "still running")
        return 0 if stopped else 1
    result = status(args.state_root)
    print(json.dumps(result, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
