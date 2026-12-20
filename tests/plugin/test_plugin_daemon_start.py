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
