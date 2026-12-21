"""Runs the federation daemon as a subprocess of the OTS web process, one instance per data folder.

The supervising loop is a gevent greenlet (the OTS web process is monkey-patched, so plain
threading would be a greenlet anyway). A flock on <root>/daemon.lock guarantees a single daemon
even when several OTS workers load the plugin. Secrets only travel in the child's environment;
they never reach logs or status().
"""

import ctypes
import fcntl
import logging
import os
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Mapping

import gevent

logger = logging.getLogger(__name__)

BACKOFF_FIRST = 1
BACKOFF_MAX = 60
POLL_INTERVAL = 0.5
STOP_TIMEOUT = 5
LOCK_RETRY = 10
PID_FILE = "daemon.pid"
DAEMON_MODULE = "ots_federation_daemon"
LOCK_FILE = "daemon.lock"
LOG_FILE = "daemon.log"
LOOPBACK = "127.0.0.1"


def _set_parent_death_signal() -> None:
    """Child dies with its supervisor (Linux prctl PR_SET_PDEATHSIG); best effort."""
    try:
        ctypes.CDLL(None).prctl(1, signal.SIGTERM)
    except Exception:  # noqa: BLE001 - not available everywhere
        pass


def _read_cmdline(pid: int) -> str | None:
    try:
        return Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
    except OSError:
        return None


def _read_cwd(pid: int) -> str | None:
    try:
        return os.readlink(f"/proc/{pid}/cwd")
    except OSError:
        return None


def _daemons_in(root: Path) -> list[int]:
    """Daemon processes started in root (cwd = root, "-m ots_federation_daemon"), from /proc.
    The pid file names only the last one; this also finds one a restart lost track of."""
    found = []
    target = str(Path(root).resolve())
    try:
        entries = os.listdir("/proc")
    except OSError:
        return found
    for entry in entries:
        if not entry.isdigit() or int(entry) == os.getpid():
            continue
        try:
            if os.readlink(f"/proc/{entry}/cwd") != target:
                continue
        except OSError:
            continue
        cmdline = _read_cmdline(int(entry))
        if cmdline is not None and DAEMON_MODULE in cmdline:
            found.append(int(entry))
    return sorted(found)


@dataclass(frozen=True)
class DaemonConfig:
    mode: Literal["subprocess", "external"]
    python: Path
    diag_url: str
    metrics_url: str

    @classmethod
    def from_env(cls, plugin_env: Mapping[str, str], root: Path) -> "DaemonConfig":
        mode = (plugin_env.get("OTS_FEDERATION_DAEMON_MODE") or "subprocess").strip()
        if mode not in ("subprocess", "external"):
            mode = "subprocess"
        return cls(
            mode=mode,  # type: ignore[arg-type]
            python=Path(plugin_env.get("OTS_FEDERATION_DAEMON_PYTHON") or Path(root) / "venv" / "bin" / "python"),
            diag_url=plugin_env.get("OTS_FEDERATION_DIAG_URL") or "http://127.0.0.1:9110",
            metrics_url=plugin_env.get("OTS_FEDERATION_METRICS_URL") or "http://127.0.0.1:9109/metrics",
        )


def daemon_environment(app_config: Mapping, plugin_env: Mapping[str, str], root: Path, server_name: str,
                       hub, admin: tuple[str, str], server_port: int = 0) -> dict[str, str]:
    """Environment variables for the daemon process. Missing OTS settings are left out so that
    the daemon reports them (and idles) instead of getting made-up values."""
    root = Path(root)
    env: dict[str, str] = {
        "FED_ENV_NAME": server_name,
        "FED_CONFIG_DIR": str(root / "daemon"),
        "FED_TLS_DIR": str(root / "daemon" / "tls"),
        "FED_USERS_DIR": str(root / "daemon" / "users"),
        "FED_OTS_ADMIN_USERNAME": admin[0],
        "FED_OTS_ADMIN_PASSWORD": admin[1],
        "FED_OTS_COT_SSL_HOST": plugin_env.get("OTS_FEDERATION_COT_HOST") or LOOPBACK,
        "FED_OTS_MARTI_HOST": plugin_env.get("OTS_FEDERATION_MARTI_HOST") or LOOPBACK,
        "FED_OTS_API_HOST": plugin_env.get("OTS_FEDERATION_API_HOST") or LOOPBACK,
        # 0 = server role off. The daemon needs no hub to run: direct links stand on their own.
        "FED_SERVER_PORT": str(server_port),
        "FED_SERVER_BIND": plugin_env.get("OTS_FEDERATION_SERVER_BIND") or "0.0.0.0",
    }
    if hub is not None:
        env["FED_HUB_ADDRESS"] = hub.address
        env["FED_HUB_SERVER_NAME"] = hub.server_name
    for source, target in (("OTS_SSL_STREAMING_PORT", "FED_OTS_COT_SSL_PORT"),
                           ("OTS_RABBITMQ_SERVER_ADDRESS", "OTS_RABBITMQ_SERVER_ADDRESS"),
                           ("OTS_RABBITMQ_USERNAME", "OTS_RABBITMQ_USERNAME"),
                           ("OTS_RABBITMQ_PASSWORD", "OTS_RABBITMQ_PASSWORD")):
        value = app_config.get(source)
        if value is not None and str(value) != "":
            env[target] = str(value)
    for source, target in (("OTS_FEDERATION_MARTI_PORT", "FED_OTS_MARTI_PORT"),
                           ("OTS_FEDERATION_API_PORT", "FED_OTS_API_PORT")):
        if plugin_env.get(source):
            env[target] = str(plugin_env[source])
    return env


class Supervisor:
    def __init__(self, root: Path, config: DaemonConfig, env: Mapping[str, str], *,
                 popen=subprocess.Popen, clock=time.monotonic, sleep=gevent.sleep,
                 lock_sleep=gevent.sleep, kill=os.kill, read_cmdline=_read_cmdline,
                 find_daemons=_daemons_in, read_cwd=_read_cwd) -> None:
        self._root = Path(root)
        self._config = config
        self._env = dict(env)
        self._popen = popen
        self._clock = clock
        self._sleep = sleep
        self._lock_sleep = lock_sleep
        self._kill = kill
        self._read_cmdline = read_cmdline
        self._find_daemons = find_daemons
        self._read_cwd = read_cwd
        self._lock_fd: int | None = None
        self._greenlet = None
        self._proc = None
        self._stopping = False
        # True while the greenlet is inside popen: gevent's Popen yields after the fork (it waits
        # for the exec), so a stop() then must not kill the greenlet, or the child it just forked
        # runs on unsupervised, unknown to _proc and to the pid file.
        self._spawning = False
        self._restarts = 0
        self._last_exit: str | None = None

    # -- lock ------------------------------------------------------------------

    def _acquire_lock(self) -> bool:
        self._root.mkdir(parents=True, exist_ok=True)
        fd = os.open(self._root / LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode())
        self._lock_fd = fd
        return True

    def _release_lock(self) -> None:
        if self._lock_fd is not None:
            os.close(self._lock_fd)  # closing drops the flock
            self._lock_fd = None

    def _lock_owner(self) -> int | None:
        try:
            return int((self._root / LOCK_FILE).read_text().strip())
        except (OSError, ValueError):
            return None

    # -- lifecycle ---------------------------------------------------------------

    def start(self) -> None:
        if self._config.mode == "external":
            logger.info("Federation daemon runs externally; not spawning")
            return
        if self._greenlet is not None:
            return
        self._stopping = False
        self._greenlet = gevent.spawn(self._main)
        gevent.sleep(0)  # let the first start attempt happen so status() is meaningful

    def _main(self) -> None:
        """Wait for the lock (taking over when its holder dies), then supervise."""
        while not self._stopping:
            try:
                if self._acquire_lock():
                    self._reap_orphan()
                    self._run()
                    return
                logger.info("Another process supervises the federation daemon (pid %s)", self._lock_owner())
            except Exception:  # noqa: BLE001
                logger.exception("Federation supervisor error")
            self._lock_sleep(LOCK_RETRY)

    def _reap_orphan(self) -> None:
        """Terminate daemons left over from a supervisor that died or lost track of them: the
        one in the pid file and any other started in this data folder. Runs with the lock held,
        so no live supervisor owns them."""
        pids = set(self._find_daemons(self._root))
        try:
            pids.add(int((self._root / PID_FILE).read_text().strip()))
        except (OSError, ValueError):
            pass
        for pid in sorted(pids):
            self._reap(pid)

    def _reap(self, pid: int) -> None:
        cmdline = self._read_cmdline(pid)
        if cmdline is None or DAEMON_MODULE not in cmdline:
            return
        if self._read_cwd(pid) != str(self._root.resolve()):
            return
        logger.warning("Terminating orphaned federation daemon pid %s", pid)
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                self._kill(pid, sig)
            except OSError:
                return
            deadline = self._clock() + STOP_TIMEOUT
            while self._clock() < deadline:
                if self._read_cmdline(pid) is None:
                    return
                gevent.sleep(0.05)

    def stop(self) -> None:
        self._stopping = True
        deadline = self._clock() + STOP_TIMEOUT
        while self._spawning and self._clock() < deadline:
            gevent.sleep(0.05)
        if self._spawning:
            logger.warning("Federation daemon still starting after %ss; stopping anyway", STOP_TIMEOUT)
        proc = self._proc
        if proc is not None and proc.poll() is None:
            proc.terminate()
            deadline = self._clock() + STOP_TIMEOUT
            while proc.poll() is None and self._clock() < deadline:
                gevent.sleep(0.05)
            if proc.poll() is None:
                proc.kill()
                try:
                    proc.wait(timeout=STOP_TIMEOUT)
                except Exception:  # noqa: BLE001 - reaping is best effort
                    logger.warning("Federation daemon did not exit after kill")
        if proc is not None:
            (self._root / PID_FILE).unlink(missing_ok=True)
        greenlet, self._greenlet = self._greenlet, None
        if greenlet is not None and greenlet is not gevent.getcurrent():
            greenlet.kill(block=False)
        self._release_lock()

    def status(self) -> dict:
        proc = self._proc
        running = proc is not None and proc.poll() is None
        owner = os.getpid() if self._lock_fd is not None else self._lock_owner()
        return {"mode": self._config.mode, "running": running,
                "pid": proc.pid if running else None,
                "restarts": self._restarts, "last_exit": self._last_exit, "lock_owner": owner}

    # -- loop --------------------------------------------------------------------

    def _run(self) -> None:
        delay = BACKOFF_FIRST
        first = True
        while not self._stopping:
            started = self._clock()
            try:
                exit_text = self._run_once(count_restart=not first)
            except Exception as exc:  # noqa: BLE001 - never let the supervisor die silently
                logger.exception("Unexpected error while running the federation daemon")
                exit_text = f"supervisor error: {exc}"
            first = False
            if self._stopping:
                break
            self._last_exit = exit_text
            logger.warning("Federation daemon is not running (%s); retrying in %ss", exit_text, delay)
            if self._clock() - started >= BACKOFF_MAX:
                delay = BACKOFF_FIRST
            self._sleep(delay)
            delay = min(delay * 2, BACKOFF_MAX)

    def _run_once(self, *, count_restart: bool) -> str:
        python = self._config.python
        if not python.is_file():
            return f"daemon python not found: {python}"
        argv = [str(python), "-m", "ots_federation_daemon"]
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), **self._env}
        self._spawning = True
        try:
            with open(self._root / LOG_FILE, "ab") as log:
                os.fchmod(log.fileno(), 0o600)
                proc = self._popen(argv, env=env, stdout=log, stderr=subprocess.STDOUT,
                                   stdin=subprocess.DEVNULL, cwd=str(self._root),
                                   preexec_fn=_set_parent_death_signal)
        except OSError as exc:
            return f"cannot start daemon: {exc}"
        finally:
            self._spawning = False
        if count_restart:
            self._restarts += 1
        self._proc = proc
        (self._root / PID_FILE).write_text(str(proc.pid))
        while proc.poll() is None and not self._stopping:
            gevent.sleep(POLL_INTERVAL)
        code = proc.poll()
        return f"exit code {code}"
