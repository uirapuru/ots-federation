from pathlib import Path

import gevent

from ots_federation.state import HubSettings
from ots_federation.supervisor import DaemonConfig, Supervisor, daemon_environment

APP_CONFIG = {
    "OTS_SSL_STREAMING_PORT": 8089,
    "OTS_RABBITMQ_SERVER_ADDRESS": "rabbitmq",
    "OTS_RABBITMQ_USERNAME": "guest",
    "OTS_RABBITMQ_PASSWORD": "rabbit-secret",
}
HUB = HubSettings("hub.example:9102", "hub.example", "CA")


class FakeProc:
    def __init__(self, code=None):
        self.code = code
        self.pid = 4242
        self.terminated = False

    def poll(self):
        return self.code

    def terminate(self):
        self.terminated = True
        self.code = -15

    def kill(self):
        self.code = -9

    def wait(self, timeout=None):
        return self.code


class Popen:
    def __init__(self, procs=None):
        self.calls = []
        self.procs = list(procs or [])

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        return self.procs.pop(0) if self.procs else FakeProc(None)


def config(tmp_path, mode="subprocess"):
    python = tmp_path / "python"
    python.write_text("")
    return DaemonConfig(mode, python, "http://127.0.0.1:9110", "http://127.0.0.1:9109/metrics")


def env_for(tmp_path):
    return daemon_environment(APP_CONFIG, {}, tmp_path, "alfa", HUB, ("admin", "admin-secret"))


def test_daemon_environment_mapping(tmp_path):
    env = daemon_environment(APP_CONFIG, {"OTS_FEDERATION_COT_HOST": "eud", "OTS_FEDERATION_API_HOST": "web"},
                             tmp_path, "alfa", HUB, ("admin", "admin-secret"))
    assert env == {
        "FED_ENV_NAME": "alfa", "FED_HUB_ADDRESS": "hub.example:9102", "FED_HUB_SERVER_NAME": "hub.example",
        "FED_OTS_COT_SSL_PORT": "8089",
        "OTS_RABBITMQ_SERVER_ADDRESS": "rabbitmq", "OTS_RABBITMQ_USERNAME": "guest",
        "OTS_RABBITMQ_PASSWORD": "rabbit-secret",
        "FED_CONFIG_DIR": str(tmp_path / "daemon"), "FED_TLS_DIR": str(tmp_path / "daemon" / "tls"),
        "FED_USERS_DIR": str(tmp_path / "daemon" / "users"),
        "FED_OTS_ADMIN_USERNAME": "admin", "FED_OTS_ADMIN_PASSWORD": "admin-secret",
        "FED_OTS_COT_SSL_HOST": "eud", "FED_OTS_MARTI_HOST": "127.0.0.1", "FED_OTS_API_HOST": "web",
        "FED_SERVER_PORT": "0", "FED_SERVER_BIND": "0.0.0.0",
    }


def test_daemon_environment_without_hub_omits_hub(tmp_path):
    env = daemon_environment(APP_CONFIG, {}, tmp_path, "alfa", None, ("a", "b"))
    assert "FED_HUB_ADDRESS" not in env and "FED_HUB_SERVER_NAME" not in env


def test_spawns_daemon_with_env(tmp_path):
    popen = Popen()
    sup = Supervisor(tmp_path, config(tmp_path), env_for(tmp_path), popen=popen, sleep=lambda s: None)
    sup.start()
    try:
        argv, kwargs = popen.calls[0]
        assert argv == [str(tmp_path / "python"), "-m", "ots_federation_daemon"]
        assert kwargs["env"]["FED_ENV_NAME"] == "alfa"
        assert kwargs["env"]["FED_USERS_DIR"] == str(tmp_path / "daemon" / "users")
        assert (tmp_path / "daemon.log").exists()
        status = sup.status()
        assert status["running"] is True and status["pid"] == 4242 and status["mode"] == "subprocess"
        assert "secret" not in repr(status)
    finally:
        sup.stop()
    assert sup.status()["running"] is False


def test_second_supervisor_does_not_spawn(tmp_path):
    first_popen, second_popen = Popen(), Popen()
    first = Supervisor(tmp_path, config(tmp_path), env_for(tmp_path), popen=first_popen, sleep=lambda s: None)
    second = Supervisor(tmp_path, config(tmp_path), env_for(tmp_path), popen=second_popen, sleep=lambda s: None)
    first.start()
    try:
        second.start()
        assert len(first_popen.calls) == 1 and second_popen.calls == []
        assert second.status()["running"] is False
        assert second.status()["lock_owner"] is not None
    finally:
        second.stop()
        first.stop()


def test_restarts_with_backoff(tmp_path):
    popen = Popen([FakeProc(1), FakeProc(2), FakeProc(3), FakeProc(None)])
    delays = []
    holder = {}

    def sleep(seconds):
        delays.append(seconds)
        gevent.sleep(0)

    sup = Supervisor(tmp_path, config(tmp_path), env_for(tmp_path), popen=popen, sleep=sleep)
    holder["sup"] = sup
    sup.start()
    try:
        gevent.sleep(0.05)
        assert delays[:3] == [1, 2, 4]
        assert len(popen.calls) == 4
        status = sup.status()
        assert status["restarts"] == 3 and status["running"] is True
    finally:
        sup.stop()


def test_backoff_capped_at_60(tmp_path):
    popen = Popen([FakeProc(1) for _ in range(9)] + [FakeProc(None)])
    delays = []

    def sleep(seconds):
        delays.append(seconds)
        gevent.sleep(0)

    sup = Supervisor(tmp_path, config(tmp_path), env_for(tmp_path), popen=popen, sleep=sleep)
    sup.start()
    try:
        gevent.sleep(0.05)
        assert delays[:9] == [1, 2, 4, 8, 16, 32, 60, 60, 60]
    finally:
        sup.stop()


def test_external_mode_never_spawns(tmp_path):
    popen = Popen()
    sup = Supervisor(tmp_path, config(tmp_path, "external"), env_for(tmp_path), popen=popen)
    sup.start()
    sup.stop()
    assert popen.calls == []
    assert sup.status()["mode"] == "external" and sup.status()["running"] is False


def test_missing_daemon_python_reported_in_status(tmp_path):
    popen = Popen()
    cfg = DaemonConfig("subprocess", tmp_path / "nope" / "python", "u", "m")
    sup = Supervisor(tmp_path, cfg, env_for(tmp_path), popen=popen, sleep=lambda s: gevent.sleep(1))
    sup.start()
    try:
        status = sup.status()
        assert status["running"] is False and popen.calls == []
        assert "not found" in status["last_exit"]
    finally:
        sup.stop()


def test_popen_oserror_reported(tmp_path):
    def broken(argv, **kwargs):
        raise OSError("exec format error")

    sup = Supervisor(tmp_path, config(tmp_path), env_for(tmp_path), popen=broken, sleep=lambda s: gevent.sleep(1))
    sup.start()
    try:
        assert "exec format error" in sup.status()["last_exit"]
    finally:
        sup.stop()


def test_config_from_env_defaults(tmp_path):
    cfg = DaemonConfig.from_env({}, tmp_path)
    assert cfg.mode == "subprocess"
    assert cfg.python == tmp_path / "venv" / "bin" / "python"
    assert cfg.diag_url == "http://127.0.0.1:9110" and cfg.metrics_url == "http://127.0.0.1:9109/metrics"
    assert DaemonConfig.from_env({"OTS_FEDERATION_DAEMON_MODE": "external"}, tmp_path).mode == "external"


def test_takeover_after_holder_releases_lock(tmp_path):
    first_popen, second_popen = Popen(), Popen()
    first = Supervisor(tmp_path, config(tmp_path), env_for(tmp_path), popen=first_popen)
    second = Supervisor(tmp_path, config(tmp_path), env_for(tmp_path), popen=second_popen,
                        lock_sleep=lambda s: gevent.sleep(0.01))
    first.start()
    second.start()
    try:
        gevent.sleep(0.03)
        assert second_popen.calls == []
        first.stop()
        gevent.sleep(0.1)
        assert len(second_popen.calls) == 1
        assert second.status()["running"] is True
    finally:
        second.stop()
        first.stop()


class Kills:
    """Fake os.kill + /proc: the pid disappears once it gets SIGTERM."""
    def __init__(self, cmdlines):
        self.cmdlines = dict(cmdlines)
        self.signals = []

    def kill(self, pid, sig):
        self.signals.append((pid, sig))
        self.cmdlines.pop(pid, None)

    def read(self, pid):
        return self.cmdlines.get(pid)


def test_orphan_from_pid_file_terminated_before_spawn(tmp_path):
    (tmp_path / "daemon.pid").write_text("777")
    fake = Kills({777: "/x/python -m ots_federation_daemon"})
    popen = Popen()
    sup = Supervisor(tmp_path, config(tmp_path), env_for(tmp_path), popen=popen,
                     kill=fake.kill, read_cmdline=fake.read,
                     read_cwd=lambda pid: str(tmp_path.resolve()))
    sup.start()
    try:
        gevent.sleep(0.05)
        assert [pid for pid, _ in fake.signals] == [777]
        assert len(popen.calls) == 1
        assert (tmp_path / "daemon.pid").read_text() == "4242"
    finally:
        sup.stop()


def test_unrelated_pid_in_pid_file_not_killed(tmp_path):
    (tmp_path / "daemon.pid").write_text("888")
    fake = Kills({888: "/usr/bin/vim notes.txt"})
    popen = Popen()
    sup = Supervisor(tmp_path, config(tmp_path), env_for(tmp_path), popen=popen,
                     kill=fake.kill, read_cmdline=fake.read,
                     read_cwd=lambda pid: str(tmp_path.resolve()))
    sup.start()
    try:
        gevent.sleep(0.05)
        assert fake.signals == [] and len(popen.calls) == 1
    finally:
        sup.stop()


def test_child_gets_parent_death_signal(tmp_path):
    popen = Popen()
    sup = Supervisor(tmp_path, config(tmp_path), env_for(tmp_path), popen=popen)
    sup.start()
    try:
        assert callable(popen.calls[0][1]["preexec_fn"])
    finally:
        sup.stop()


def test_stop_reaps_after_kill(tmp_path):
    class Stubborn(FakeProc):
        def __init__(self):
            super().__init__(None)
            self.waits = []

        def terminate(self):
            self.terminated = True

        def kill(self):
            self.code = -9

        def wait(self, timeout=None):
            self.waits.append(timeout)
            return self.code

    proc = Stubborn()
    ticks = iter(range(0, 10000, 3))
    sup = Supervisor(tmp_path, config(tmp_path), env_for(tmp_path), popen=Popen([proc]),
                     clock=lambda: next(ticks))
    sup.start()
    sup.stop()
    assert proc.terminated and proc.code == -9 and proc.waits == [5]


def test_loop_survives_unexpected_error(tmp_path):
    calls = []

    def popen(argv, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")
        return FakeProc(None)

    sup = Supervisor(tmp_path, config(tmp_path), env_for(tmp_path), popen=popen,
                     sleep=lambda s: gevent.sleep(0))
    sup.start()
    try:
        gevent.sleep(0.05)
        assert len(calls) == 2 and sup.status()["running"] is True
    finally:
        sup.stop()


def test_supervisor_passes_server_port_when_enabled(tmp_path):
    env = daemon_environment(APP_CONFIG, {"OTS_FEDERATION_SERVER_BIND": "10.0.0.5"}, tmp_path, "alfa", HUB,
                             ("a", "b"), 9100)
    assert env["FED_SERVER_PORT"] == "9100" and env["FED_SERVER_BIND"] == "10.0.0.5"
    off = daemon_environment(APP_CONFIG, {}, tmp_path, "alfa", HUB, ("a", "b"))
    assert off["FED_SERVER_PORT"] == "0" and off["FED_SERVER_BIND"] == "0.0.0.0"
    popen = Popen()
    supervisor = Supervisor(tmp_path, config(tmp_path), env, popen=popen)
    supervisor.start()
    try:
        assert popen.calls[0][1]["env"]["FED_SERVER_PORT"] == "9100"
    finally:
        supervisor.stop()


def test_environment_without_hub_still_runs_daemon(tmp_path):
    # The supervisor has no hub gate: without a hub the child starts with no FED_HUB_* variables.
    env = daemon_environment(APP_CONFIG, {}, tmp_path, "alfa", None, ("a", "b"), 9001)
    popen = Popen()
    supervisor = Supervisor(tmp_path, config(tmp_path), env, popen=popen)
    supervisor.start()
    try:
        assert len(popen.calls) == 1
        child_env = popen.calls[0][1]["env"]
        assert "FED_HUB_ADDRESS" not in child_env and child_env["FED_SERVER_PORT"] == "9001"
    finally:
        supervisor.stop()


class YieldingPopen(Popen):
    """gevent's Popen yields after the fork while it waits for the exec: the child exists
    before the call returns."""

    def __init__(self):
        super().__init__()
        self.spawned = []

    def __call__(self, argv, **kwargs):
        proc = FakeProc(None)
        self.spawned.append(proc)
        self.calls.append((argv, kwargs))
        gevent.sleep(0.05)
        return proc


def test_stop_during_spawn_terminates_the_new_daemon(tmp_path):
    """Regression: two quick identity changes restarted the supervisor while its daemon was
    still starting; the greenlet was killed inside Popen and the forked daemon kept running
    next to the new one."""
    popen = YieldingPopen()
    sup = Supervisor(tmp_path, config(tmp_path), env_for(tmp_path), popen=popen, sleep=lambda s: None)
    sup.start()
    assert sup._spawning  # inside popen, the child already forked
    sup.stop()
    assert len(popen.spawned) == 1 and popen.spawned[0].terminated
    assert sup.status()["running"] is False
    assert not (tmp_path / "daemon.pid").exists()


def test_restart_during_spawn_leaves_one_daemon(tmp_path):
    first_popen, second_popen = YieldingPopen(), YieldingPopen()
    first = Supervisor(tmp_path, config(tmp_path), env_for(tmp_path), popen=first_popen, sleep=lambda s: None)
    first.start()
    first.stop()
    second = Supervisor(tmp_path, config(tmp_path), env_for(tmp_path), popen=second_popen, sleep=lambda s: None)
    second.start()
    try:
        gevent.sleep(0.1)
        running = [p for p in first_popen.spawned + second_popen.spawned if p.poll() is None]
        assert running == second_popen.spawned and len(running) == 1
        assert (tmp_path / "daemon.pid").read_text() == "4242"
    finally:
        second.stop()


def test_orphans_found_in_proc_are_reaped_too(tmp_path):
    """A daemon the pid file no longer names (a restart lost track of it) is found by its
    working directory and terminated before a new one starts."""
    (tmp_path / "daemon.pid").write_text("777")
    fake = Kills({777: "/x/python -m ots_federation_daemon", 555: "/x/python -m ots_federation_daemon"})
    popen = Popen()
    sup = Supervisor(tmp_path, config(tmp_path), env_for(tmp_path), popen=popen, kill=fake.kill,
                     read_cmdline=fake.read, read_cwd=lambda pid: str(tmp_path.resolve()),
                     find_daemons=lambda root: [555] if root == tmp_path else [])
    sup.start()
    try:
        gevent.sleep(0.05)
        assert sorted({pid for pid, _ in fake.signals}) == [555, 777]
        assert len(popen.calls) == 1
    finally:
        sup.stop()


def test_daemons_in_finds_a_real_process_by_its_folder(tmp_path):
    import subprocess
    import sys
    from ots_federation.supervisor import _daemons_in
    script = "import time; time.sleep(30)"
    proc = subprocess.Popen([sys.executable, "-c", script, "ots_federation_daemon"], cwd=tmp_path)
    try:
        for _ in range(50):
            if _daemons_in(tmp_path):
                break
            gevent.sleep(0.02)
        assert _daemons_in(tmp_path) == [proc.pid]
        assert _daemons_in(tmp_path / "other") == []
    finally:
        proc.kill()
        proc.wait()


def test_pid_file_process_with_other_cwd_is_not_killed(tmp_path):
    """The daemon module name in a command line is not enough: a process from the pid file
    that runs elsewhere (recycled pid) must be left alone."""
    import subprocess
    import sys
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    root = tmp_path / "root"
    root.mkdir()
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "ots_federation_daemon"],
                            cwd=elsewhere)
    try:
        (root / "daemon.pid").write_text(str(proc.pid))
        sup = Supervisor(root, config(root), env_for(root), popen=Popen())
        sup._reap_orphan()
        assert proc.poll() is None
    finally:
        proc.kill()
        proc.wait()
