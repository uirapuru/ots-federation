"""FederationPlugin._start_daemon: what reaches the supervisor (no OpenTAK Server needed)."""

import contextlib
from types import SimpleNamespace

from ots_federation import plugin as plugin_module
from ots_federation.state import ServerRole, State


class FakeSupervisor:
    created = []

    def __init__(self, root, config, env):
        self.env = env
        self.started = False
        FakeSupervisor.created.append(self)

    def start(self):
        self.started = True


def _plugin(monkeypatch, state):
    FakeSupervisor.created = []
    monkeypatch.setattr(plugin_module, "Supervisor", FakeSupervisor)
    monkeypatch.setattr(plugin_module.atexit, "register", lambda fn: None)
    plugin = plugin_module.FederationPlugin()
    plugin._app = SimpleNamespace(config={}, app_context=contextlib.nullcontext)
    plugin._root = "/nonexistent"
    plugin._config = None
    plugin._adapter = SimpleNamespace(ensure_daemon_admin=lambda root: ("admin", "pw"))
    plugin.blueprint = SimpleNamespace(service=SimpleNamespace(load=lambda: state))
    return plugin


def test_server_port_passed_only_when_role_enabled(monkeypatch):
    on = _plugin(monkeypatch, State("ots.example", None, [], ServerRole(True, 9100)))
    on._start_daemon()
    assert FakeSupervisor.created[0].started and FakeSupervisor.created[0].env["FED_SERVER_PORT"] == "9100"
    off = _plugin(monkeypatch, State("ots.example", None, [], ServerRole(False, 9100)))
    off._start_daemon()
    assert FakeSupervisor.created[0].env["FED_SERVER_PORT"] == "0"


def test_daemon_starts_without_hub(monkeypatch):
    # No hub gate: the daemon runs (and idles) with direct links only, or with nothing configured.
    plugin = _plugin(monkeypatch, State("ots.example"))
    plugin._start_daemon()
    assert FakeSupervisor.created[0].started
    assert "FED_HUB_ADDRESS" not in FakeSupervisor.created[0].env


class TrackedSupervisor:
    instances = []

    def __init__(self, root, config, env):
        self.env = env
        self.running = False
        TrackedSupervisor.instances.append(self)

    def start(self):
        self.running = True

    def stop(self):
        import gevent
        gevent.sleep(0.05)  # waiting for the old daemon to exit yields
        self.running = False


def test_quick_identity_changes_leave_one_supervisor(monkeypatch):
    """Regression: PUT /server and, a second later, PUT /hub restarted the daemon twice at once.
    Both restarts yielded (database, old daemon exit), both saw no supervisor and started one;
    the first was overwritten and its daemon (without the hub) kept running."""
    import gevent

    TrackedSupervisor.instances = []
    monkeypatch.setattr(plugin_module, "Supervisor", TrackedSupervisor)
    monkeypatch.setattr(plugin_module.atexit, "register", lambda fn: None)
    current = {"state": State("ots.example")}

    def admin(root):
        gevent.sleep(0.02)  # database
        return ("admin", "pw")

    plugin = plugin_module.FederationPlugin()
    plugin._app = SimpleNamespace(config={}, app_context=contextlib.nullcontext)
    plugin._root = "/nonexistent"
    plugin._config = None
    plugin._adapter = SimpleNamespace(ensure_daemon_admin=admin)
    plugin.blueprint = SimpleNamespace(service=SimpleNamespace(load=lambda: current["state"]))
    plugin._start_daemon()
    gevent.sleep(0)

    first = gevent.spawn(plugin._restart_daemon)
    gevent.sleep(0.06)  # the first restart has stopped the old daemon and is reading the database
    from ots_federation.state import HubSettings
    current["state"] = State("ots.example", HubSettings("hub.example:9102", "hub.example", "CA"))
    second = gevent.spawn(plugin._restart_daemon)
    gevent.joinall([first, second])

    running = [s for s in TrackedSupervisor.instances if s.running]
    assert len(running) == 1 and running[0] is plugin._supervisor
    assert running[0].env["FED_HUB_ADDRESS"] == "hub.example:9102"


def test_stop_daemon_does_not_hang_on_a_held_lock(monkeypatch):
    """At interpreter exit another greenlet may hold the lock forever: stop the daemon anyway."""
    import gevent

    class Stoppable:
        stopped = False

        def stop(self):
            self.stopped = True

    monkeypatch.setattr(plugin_module, "STOP_LOCK_TIMEOUT", 0.1)
    plugin = _plugin(monkeypatch, State("ots.example", None, [], ServerRole(False, 9100)))
    supervisor = Stoppable()
    plugin._supervisor = supervisor
    holder = gevent.spawn(lambda: (plugin._daemon_lock.acquire(), gevent.sleep(30)))
    gevent.sleep(0.01)
    try:
        with gevent.Timeout(5):
            plugin._stop_daemon()
        assert supervisor.stopped and plugin._supervisor is None
    finally:
        holder.kill()
