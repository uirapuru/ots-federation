"""Server settings in three layers (settings.py), out-of-the-box start and "restore defaults"."""

import ipaddress
import json
import re
from functools import wraps

import pytest
from cryptography import x509
from flask import Flask, abort, request

from ots_federation import api_token
from ots_federation.pki import ensure_federation_ca
from ots_federation.settings import (DEFAULT_SERVER_PORT, SOURCE_DEFAULT, SOURCE_ENVIRONMENT, SOURCE_SAVED,
                                     Defaults, Problem, deployment_defaults)
from ots_federation.state import HubSettings, ServerRole, State
from ots_federation.web import BASE, create_blueprint

from tests.plugin.test_web import FakeAdapter, FakeDaemon

TOKEN = "k" * 40


def _ca(tmp_path, name):
    return ensure_federation_ca(tmp_path / name, has_federations=False)[0].decode()


@pytest.fixture
def hub_ca(tmp_path):
    return _ca(tmp_path, "hub-ca")


@pytest.fixture
def partner_ca(tmp_path):
    return _ca(tmp_path, "partner-ca")


def _guard(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if request.headers.get("X-Test-Role") != "administrator":
            abort(403)
        return view(*args, **kwargs)
    return wrapped


class Server:
    """The screen of one OTS with the plugin, built from OTS_FQDN and deployment variables."""

    def __init__(self, tmp_path, fqdn="", env=None, token_file=None):
        self.root = tmp_path / "federation"
        self.identity_changes = []
        self.app = Flask(__name__)
        self.app.config.update(SECRET_KEY="test", TESTING=True)
        defaults = deployment_defaults(fqdn, env or {})
        source = api_token.token_source({api_token.TOKEN_FILE_ENV: str(token_file)}) if token_file else None
        blueprint = create_blueprint(
            root=self.root, adapter=FakeAdapter(), admin_guard=_guard, current_username=lambda: "admin1",
            defaults=lambda: defaults, daemon=FakeDaemon(), status=lambda: None,
            on_identity_change=self.identity_changes.append, token_source=source, actor_prefix="panel")
        self.service = blueprint.service
        self.app.register_blueprint(blueprint)
        # What the plugin does on start (activate): the first sync.
        self.service.sync()
        self.client = self.app.test_client()
        self._csrf = None

    def csrf(self):
        if self._csrf is None:
            html = self.client.get(BASE + "/ui", headers={"X-Test-Role": "administrator"}).get_data(as_text=True)
            self._csrf = re.search(r'var csrfToken = "([^"]+)"', html).group(1)
        return self._csrf

    def get(self, path):
        response = self.client.get(BASE + path, headers={"X-Test-Role": "administrator"})
        assert response.status_code == 200, response.get_data(as_text=True)
        return response.get_json()

    def send(self, method, path, body=None):
        return self.client.open(BASE + path, method=method, json=body,
                                headers={"X-Test-Role": "administrator", "X-CSRFToken": self.csrf()})

    def tls(self, name):
        return self.root / "daemon" / "tls" / name


def _hub_env(tmp_path, ca_pem, **extra):
    path = tmp_path / "hub-ca.pem"
    path.write_text(ca_pem)
    return {"OTS_FEDERATION_HUB_ADDRESS": "hub.example.org:9102", "OTS_FEDERATION_HUB_CA_FILE": str(path), **extra}


def _error(response, status, code):
    assert response.status_code == status, response.get_json()
    assert response.get_json()["error"] == code, response.get_json()


def _san(path):
    leaf = x509.load_pem_x509_certificates(path.read_bytes())[0]
    return leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value


# -- layers 1 and 2: deployment_defaults ---------------------------------------------------

def test_defaults_without_anything():
    assert deployment_defaults("", {}) == Defaults("", SOURCE_DEFAULT, None, SOURCE_DEFAULT,
                                                   ServerRole(True, DEFAULT_SERVER_PORT), SOURCE_DEFAULT, ())


def test_server_name_from_fqdn_then_variable():
    assert deployment_defaults("ots.example.org", {}).server_name == "ots.example.org"
    assert deployment_defaults("ots.example.org", {}).server_name_source == SOURCE_DEFAULT
    defaults = deployment_defaults("ots.example.org", {"OTS_FEDERATION_SERVER_NAME": " fed.example.org "})
    assert (defaults.server_name, defaults.server_name_source) == ("fed.example.org", SOURCE_ENVIRONMENT)


@pytest.mark.parametrize("fqdn, env, variable", [
    ("bad name", {}, "OTS_FQDN"),
    ("ots.example.org", {"OTS_FEDERATION_SERVER_NAME": "bad_name"}, "OTS_FEDERATION_SERVER_NAME"),
    ("", {"OTS_FEDERATION_SERVER_ROLE": "maybe"}, "OTS_FEDERATION_SERVER_ROLE"),
    ("", {"OTS_FEDERATION_SERVER_PORT": "0"}, "OTS_FEDERATION_SERVER_PORT"),
    ("", {"OTS_FEDERATION_SERVER_PORT": "65536"}, "OTS_FEDERATION_SERVER_PORT"),
    ("", {"OTS_FEDERATION_SERVER_PORT": "9a"}, "OTS_FEDERATION_SERVER_PORT"),
])
def test_invalid_variable_is_ignored_and_reported(fqdn, env, variable):
    defaults = deployment_defaults(fqdn, env)
    assert defaults.problems == (Problem("env_invalid", variable),)
    assert defaults.server_role == ServerRole(True, 9001)
    if variable == "OTS_FEDERATION_SERVER_NAME":
        assert defaults.server_name == "ots.example.org"


@pytest.mark.parametrize("switch, enabled", [("off", False), ("0", False), ("FALSE", False), ("no", False),
                                             ("on", True), ("1", True), ("true", True), ("", True)])
def test_server_role_switch(switch, enabled):
    defaults = deployment_defaults("", {"OTS_FEDERATION_SERVER_ROLE": switch})
    assert defaults.server_role == ServerRole(enabled, 9001)
    assert defaults.server_role_source == (SOURCE_ENVIRONMENT if switch else SOURCE_DEFAULT)


def test_server_role_port_from_variable():
    defaults = deployment_defaults("", {"OTS_FEDERATION_SERVER_PORT": "9443"})
    assert (defaults.server_role, defaults.server_role_source) == (ServerRole(True, 9443), SOURCE_ENVIRONMENT)


def test_hub_from_ca_file(tmp_path, hub_ca):
    defaults = deployment_defaults("", _hub_env(tmp_path, hub_ca))
    # Without a TLS name the hub is known by the host of its address.
    assert defaults.hub == HubSettings("hub.example.org:9102", "hub.example.org", hub_ca.strip() + "\n")
    assert defaults.hub_source == SOURCE_ENVIRONMENT and defaults.problems == ()


def test_hub_from_inline_ca_with_tls_name(hub_ca):
    defaults = deployment_defaults("", {"OTS_FEDERATION_HUB_ADDRESS": "10.0.0.5:9102",
                                        "OTS_FEDERATION_HUB_SERVER_NAME": "hub.example.org",
                                        "OTS_FEDERATION_HUB_CA_PEM": hub_ca})
    assert defaults.hub == HubSettings("10.0.0.5:9102", "hub.example.org", hub_ca.strip() + "\n")


@pytest.mark.parametrize("env, code", [
    ({"OTS_FEDERATION_HUB_ADDRESS": "hub.example.org:9102"}, "env_hub_incomplete"),
    ({"OTS_FEDERATION_HUB_SERVER_NAME": "hub.example.org"}, "env_hub_incomplete"),
    ({"OTS_FEDERATION_HUB_CA_PEM": "CA"}, "env_hub_incomplete"),
    ({"OTS_FEDERATION_HUB_ADDRESS": "h:1", "OTS_FEDERATION_HUB_CA_PEM": "x",
      "OTS_FEDERATION_HUB_CA_FILE": "/x"}, "env_hub_ca_both"),
    ({"OTS_FEDERATION_HUB_ADDRESS": "h:1", "OTS_FEDERATION_HUB_CA_FILE": "/nonexistent/ca.pem"},
     "env_hub_ca_unreadable"),
    ({"OTS_FEDERATION_HUB_ADDRESS": "no-port", "OTS_FEDERATION_HUB_CA_PEM": "x"}, "env_invalid"),
    ({"OTS_FEDERATION_HUB_ADDRESS": "h:1", "OTS_FEDERATION_HUB_CA_PEM": "not a certificate"}, "env_invalid"),
    ({"OTS_FEDERATION_HUB_ADDRESS": "h:1", "OTS_FEDERATION_HUB_SERVER_NAME": "bad name",
      "OTS_FEDERATION_HUB_CA_PEM": "x"}, "env_invalid"),
])
def test_broken_hub_variables_leave_no_hub(env, code):
    defaults = deployment_defaults("ots.example.org", env)
    assert defaults.hub is None and [p.code for p in defaults.problems] == [code]


# -- fresh install ------------------------------------------------------------------------

def test_fresh_install_with_fqdn_works_out_of_the_box(tmp_path):
    server = Server(tmp_path, fqdn="ots.example.org")
    state = server.get("/state")
    assert state["server_name"] == "ots.example.org"
    assert state["server_role"] == {"enabled": True, "port": 9001} and state["server_role_active"] is True
    assert state["sources"] == {"server_name": "default", "hub": "default", "server_role": "default"}
    assert state["hub"] is None and state["saved_settings"] == [] and state["settings_problems"] == []
    assert state["ca_fingerprint"]
    # Partner data at once: our CA, name and port, with the server certificate ready.
    connection = server.get("/connection")
    assert (connection["server_name"], connection["port"], connection["active"]) == ("ots.example.org", 9001, True)
    assert "BEGIN CERTIFICATE" in connection["ca_pem"]
    assert _san(server.tls("server.crt")).get_values_for_type(x509.DNSName) == ["ots.example.org"]
    assert not server.tls("tls.crt").exists()  # no hub, no outbound link: no client identity
    # Nothing was saved: the defaults stay defaults.
    assert json.loads((server.root / "state.json").read_text())["settings"] == {}


def test_fresh_install_with_ip_fqdn_puts_the_address_in_san(tmp_path):
    server = Server(tmp_path, fqdn="203.0.113.7")
    san = _san(server.tls("server.crt"))
    assert san.get_values_for_type(x509.IPAddress) == [ipaddress.ip_address("203.0.113.7")]
    assert san.get_values_for_type(x509.DNSName) == []


def test_fresh_install_without_fqdn_starts_and_shows_the_role_waiting(tmp_path, partner_ca):
    server = Server(tmp_path)
    state = server.get("/state")
    assert state["server_name"] == "" and state["ca_fingerprint"]
    assert state["server_role"]["enabled"] is True and state["server_role_active"] is False
    assert not server.tls("server.crt").exists()
    assert server.get("/connection")["active"] is False
    english = server.client.get(BASE + "/ui", headers={"X-Test-Role": "administrator"}).get_data(as_text=True)
    assert "r-blocked" in english
    # Setting the name lets the role start: certificate and daemon restart.
    assert server.send("PUT", "/server", {"name": "ots-b.example.org"}).status_code == 200
    assert server.tls("server.crt").exists() and server.get("/state")["server_role_active"] is True
    assert server.identity_changes


def test_inbound_federation_needs_a_name_even_with_the_role_on(tmp_path, partner_ca):
    server = Server(tmp_path)
    response = server.send("POST", "/federations", {"partner": "Bravo", "partner_ca_pem": partner_ca,
                                                    "link": "direct", "direction": "inbound"})
    _error(response, 422, "server_name_required")


def test_hub_from_deployment_variables(tmp_path, hub_ca):
    server = Server(tmp_path, fqdn="ots.example.org", env=_hub_env(tmp_path, hub_ca))
    state = server.get("/state")
    assert state["hub"]["address"] == "hub.example.org:9102" and state["hub"]["server_name"] == "hub.example.org"
    assert state["sources"]["hub"] == "environment"
    assert server.tls("hub-ca.pem").read_text() == hub_ca.strip() + "\n"
    assert server.tls("tls.crt").exists()


def test_deployment_variables_turn_the_role_off_or_move_it(tmp_path):
    off = Server(tmp_path / "a", fqdn="ots.example.org", env={"OTS_FEDERATION_SERVER_ROLE": "off"})
    assert off.get("/state")["server_role"] == {"enabled": False, "port": 9001}
    assert not off.tls("server.crt").exists()
    moved = Server(tmp_path / "b", fqdn="ots.example.org", env={"OTS_FEDERATION_SERVER_PORT": "9443"})
    assert moved.get("/connection")["port"] == 9443
    assert moved.get("/state")["sources"]["server_role"] == "environment"


def test_invalid_variable_is_shown_not_fatal(tmp_path):
    server = Server(tmp_path, fqdn="ots.example.org", env={"OTS_FEDERATION_SERVER_PORT": "abc"})
    problems = server.get("/state")["settings_problems"]
    assert [(p["code"], p["variable"]) for p in problems] == [("env_invalid", "OTS_FEDERATION_SERVER_PORT")]
    assert "OTS_FEDERATION_SERVER_PORT" in problems[0]["message"]


# -- precedence -----------------------------------------------------------------------------

def test_saved_beats_environment_beats_default(tmp_path, hub_ca):
    other_ca = _ca(tmp_path, "other-hub")
    env = _hub_env(tmp_path, hub_ca, OTS_FEDERATION_SERVER_NAME="env.example.org",
                   OTS_FEDERATION_SERVER_ROLE="off")
    server = Server(tmp_path, fqdn="fqdn.example.org", env=env)
    state = server.get("/state")
    assert state["server_name"] == "env.example.org" and state["server_role"]["enabled"] is False
    assert state["sources"] == {"server_name": "environment", "hub": "environment", "server_role": "environment"}

    assert server.send("PUT", "/server", {"name": "screen.example.org"}).status_code == 200
    assert server.send("PUT", "/hub", {"address": "hub2.example.org:9102", "server_name": "hub2.example.org",
                                       "ca_pem": other_ca}).status_code == 200
    assert server.send("PUT", "/server-role", {"enabled": True, "port": 9555}).status_code == 200
    state = server.get("/state")
    assert state["server_name"] == "screen.example.org"
    assert state["hub"]["address"] == "hub2.example.org:9102"
    assert state["server_role"] == {"enabled": True, "port": 9555}
    assert state["sources"] == {"server_name": SOURCE_SAVED, "hub": SOURCE_SAVED, "server_role": SOURCE_SAVED}
    assert state["saved_settings"] == ["server_name", "hub", "server_role"]


def test_removing_the_hub_on_the_screen_beats_the_environment(tmp_path, hub_ca):
    server = Server(tmp_path, fqdn="ots.example.org", env=_hub_env(tmp_path, hub_ca))
    assert server.send("PUT", "/hub", {}).status_code == 200
    state = server.get("/state")
    assert state["hub"] is None and state["sources"]["hub"] == SOURCE_SAVED
    assert not server.tls("hub-ca.pem").exists()


def test_hub_address_change_keeps_the_ca_from_the_environment(tmp_path, hub_ca):
    server = Server(tmp_path, fqdn="ots.example.org", env=_hub_env(tmp_path, hub_ca))
    response = server.send("PUT", "/hub", {"address": "hub.example.org:9443", "server_name": "hub.example.org"})
    assert response.status_code == 200, response.get_json()
    assert server.tls("hub-ca.pem").read_text() == hub_ca.strip() + "\n"


def test_role_port_change_keeps_the_switch_from_the_environment(tmp_path):
    server = Server(tmp_path, fqdn="ots.example.org", env={"OTS_FEDERATION_SERVER_PORT": "9443"})
    assert server.send("PUT", "/server-role", {"enabled": True}).status_code == 200
    assert server.get("/state")["server_role"] == {"enabled": True, "port": 9443}


# -- restore defaults -------------------------------------------------------------------------

def test_restore_defaults_drops_saved_settings_and_keeps_ca_and_federations(tmp_path, hub_ca, partner_ca):
    server = Server(tmp_path, fqdn="ots.example.org", env=_hub_env(tmp_path, hub_ca))
    ca_before = (server.root / "ca" / "ca.pem").read_bytes()
    key_before = (server.root / "ca" / "ca.key").read_bytes()
    server_cert = server.tls("server.crt").read_bytes()
    client_cert = server.tls("tls.crt").read_bytes()
    created = server.send("POST", "/federations", {"partner": "Bravo", "partner_ca_pem": partner_ca,
                                                   "link": "direct", "direction": "inbound"})
    assert created.status_code == 201, created.get_json()
    assert server.send("PUT", "/server-role", {"enabled": True, "port": 9555}).status_code == 200
    assert server.send("PUT", "/hub", {"address": "hub.example.org:9443",
                                       "server_name": "hub.example.org"}).status_code == 200
    server.identity_changes.clear()

    response = server.send("POST", "/restore-defaults")
    assert response.status_code == 200, response.get_json()
    body = response.get_json()
    assert body["server_name"] == "ots.example.org" and body["server_role"] == {"enabled": True, "port": 9001}
    assert body["hub"]["address"] == "hub.example.org:9102" and body["saved_settings"] == []
    assert body["sources"] == {"server_name": "default", "hub": "environment", "server_role": "default"}
    assert len(server.identity_changes) == 1  # hub and port changed: the daemon restarts
    # State, not settings: CA, its key, federations and still-valid certificates stay.
    assert (server.root / "ca" / "ca.pem").read_bytes() == ca_before
    assert (server.root / "ca" / "ca.key").read_bytes() == key_before
    assert server.tls("server.crt").read_bytes() == server_cert
    assert server.tls("tls.crt").read_bytes() == client_cert
    assert len(server.get("/state")["federations"]) == 1
    assert json.loads((server.root / "state.json").read_text())["settings"] == {}


def test_restore_defaults_without_changes_does_not_restart(tmp_path):
    server = Server(tmp_path, fqdn="ots.example.org")
    assert server.send("POST", "/restore-defaults").status_code == 200
    assert server.identity_changes == []
    assert server.send("PUT", "/server-role", {"enabled": True, "port": 9001}).status_code == 200
    assert server.send("POST", "/restore-defaults").status_code == 200
    assert server.identity_changes == []


def test_restore_defaults_refused_when_defaults_turn_off_the_role_under_inbound(tmp_path, partner_ca):
    server = Server(tmp_path, fqdn="ots.example.org", env={"OTS_FEDERATION_SERVER_ROLE": "off"})
    assert server.send("PUT", "/server-role", {"enabled": True}).status_code == 200
    assert server.send("POST", "/federations", {"partner": "Bravo", "partner_ca_pem": partner_ca, "link": "direct",
                                                "direction": "inbound"}).status_code == 201
    _error(server.send("POST", "/restore-defaults"), 409, "inbound_federations_exist")
    assert server.get("/state")["sources"]["server_role"] == SOURCE_SAVED


def test_restore_defaults_refused_when_federations_would_lose_our_name(tmp_path, partner_ca):
    server = Server(tmp_path)
    assert server.send("PUT", "/server", {"name": "ots.example.org"}).status_code == 200
    assert server.send("POST", "/federations", {"partner": "Bravo", "partner_ca_pem": partner_ca}).status_code == 201
    _error(server.send("POST", "/restore-defaults"), 409, "restore_needs_server_name")
    assert server.get("/state")["server_name"] == "ots.example.org"


def test_restore_defaults_new_name_restarts_and_reissues(tmp_path):
    server = Server(tmp_path, fqdn="ots.example.org")
    assert server.send("PUT", "/server", {"name": "old.example.org"}).status_code == 200
    server.identity_changes.clear()
    assert server.send("POST", "/restore-defaults").status_code == 200
    assert len(server.identity_changes) == 1
    assert _san(server.tls("server.crt")).get_values_for_type(x509.DNSName) == ["ots.example.org"]


def test_restore_defaults_needs_csrf_and_administrator(tmp_path):
    server = Server(tmp_path, fqdn="ots.example.org")
    no_csrf = server.client.post(BASE + "/restore-defaults", headers={"X-Test-Role": "administrator"})
    assert no_csrf.status_code == 400
    assert server.client.post(BASE + "/restore-defaults").status_code == 403


def test_restore_defaults_through_the_token_api(tmp_path):
    token_file = tmp_path / "token"
    token_file.write_text(TOKEN)
    server = Server(tmp_path, fqdn="ots.example.org", token_file=token_file)
    assert server.send("PUT", "/server", {"name": "old.example.org"}).status_code == 200
    bad = server.client.post(BASE + "/restore-defaults", headers={"Authorization": "Bearer " + "x" * 40})
    assert bad.status_code == 401
    assert server.get("/state")["server_name"] == "old.example.org"
    response = server.client.post(BASE + "/restore-defaults", headers={
        "Authorization": f"Bearer {TOKEN}", api_token.ACTOR_HEADER: "operator1"})
    assert response.status_code == 200, response.get_json()
    assert response.get_json()["server_name"] == "ots.example.org"


def test_screen_has_restore_button_in_both_languages(tmp_path):
    from markupsafe import escape
    from ots_federation.i18n import MESSAGES
    server = Server(tmp_path, fqdn="ots.example.org")
    for language in ("en", "pl"):
        html = server.client.get(BASE + "/ui", headers={"X-Test-Role": "administrator",
                                                       "Accept-Language": language}).get_data(as_text=True)
        assert 'id="x-restore"' in html
        assert str(escape(MESSAGES[language]["restore_defaults"])) in html
    keys = ("restore_defaults", "restore_defaults_confirm", "restored_defaults", "source_default",
            "source_environment", "source_saved", "server_role_blocked", "env_invalid", "env_hub_incomplete",
            "env_hub_ca_both", "env_hub_ca_unreadable", "hub_ca_conflict", "hub_ca_taken",
            "restore_needs_server_name", "nothing_saved", "setting_source")
    for key in keys:
        assert MESSAGES["en"][key] != MESSAGES["pl"][key], key


# -- version 1 state ------------------------------------------------------------------------------

def _write_v1(tmp_path, **values):
    root = tmp_path / "federation"
    root.mkdir(parents=True)
    (root / "state.json").write_text(json.dumps({"version": 1, "federations": [], **values}))


def test_v1_install_keeps_its_values_after_upgrade(tmp_path, hub_ca):
    _write_v1(tmp_path, server_name="manual.example.org", server_role={"enabled": False, "port": 9001},
              hub={"address": "hub.example.org:9102", "server_name": "hub.example.org", "ca_pem": hub_ca})
    server = Server(tmp_path, fqdn="ots.example.org", env={"OTS_FEDERATION_SERVER_ROLE": "on"})
    state = server.get("/state")
    assert state["server_name"] == "manual.example.org" and state["server_role"]["enabled"] is False
    assert state["hub"]["address"] == "hub.example.org:9102"
    assert state["sources"] == {"server_name": SOURCE_SAVED, "hub": SOURCE_SAVED, "server_role": SOURCE_SAVED}
    assert json.loads((server.root / "state.json").read_text())["version"] == 2
    # Restoring defaults moves it to the new behaviour.
    assert server.send("POST", "/restore-defaults").status_code == 200
    state = server.get("/state")
    assert state["server_name"] == "ots.example.org" and state["server_role"]["enabled"] is True
    assert state["hub"] is None


def test_v1_install_with_fqdn_name_only(tmp_path):
    _write_v1(tmp_path, server_name="", hub=None, server_role={"enabled": False, "port": 9001})
    state = Server(tmp_path, fqdn="ots.example.org").get("/state")
    assert state["server_name"] == "ots.example.org" and state["sources"]["server_name"] == SOURCE_DEFAULT
    assert state["server_role"]["enabled"] is False


# -- hub CA against pinned partner CAs, every source and both orders ---------------------------

def _inbound(server, ca, **extra):
    return server.send("POST", "/federations", {"partner": "Bravo", "partner_ca_pem": ca, "link": "direct",
                                                "direction": "inbound", **extra})


def _outbound(server, ca, **extra):
    return server.send("POST", "/federations", {"partner": "Bravo", "partner_ca_pem": ca, "link": "direct",
                                                "direction": "outbound", "partner_address": "b.example.org:9001",
                                                **extra})


def test_screen_hub_with_a_pinned_partner_ca_is_refused(tmp_path, partner_ca):
    server = Server(tmp_path, fqdn="ots.example.org")
    assert _outbound(server, partner_ca).status_code == 201
    hub = {"address": "hub.example.org:9102", "server_name": "hub.example.org", "ca_pem": partner_ca}
    _error(server.send("PUT", "/hub", hub), 409, "hub_ca_taken")
    assert server.get("/state")["hub"] is None


def test_partner_ca_equal_to_screen_hub_ca_is_refused(tmp_path, hub_ca):
    server = Server(tmp_path, fqdn="ots.example.org")
    hub = {"address": "hub.example.org:9102", "server_name": "hub.example.org", "ca_pem": hub_ca}
    assert server.send("PUT", "/hub", hub).status_code == 200
    _error(_inbound(server, hub_ca), 409, "partner_ca_own")


def test_partner_ca_equal_to_environment_hub_ca_is_refused(tmp_path, hub_ca):
    server = Server(tmp_path, fqdn="ots.example.org", env=_hub_env(tmp_path, hub_ca))
    _error(_outbound(server, hub_ca), 409, "partner_ca_own")
    _error(_inbound(server, hub_ca), 409, "partner_ca_own")


@pytest.mark.parametrize("inline", [False, True])
def test_environment_hub_with_a_pinned_partner_ca_is_skipped_not_fatal(tmp_path, partner_ca, inline):
    first = Server(tmp_path, fqdn="ots.example.org")
    assert _inbound(first, partner_ca).status_code == 201
    # The deployment gets a hub whose CA is that partner's CA; the plugin restarts.
    env = ({"OTS_FEDERATION_HUB_ADDRESS": "hub.example.org:9102", "OTS_FEDERATION_HUB_CA_PEM": partner_ca}
           if inline else _hub_env(tmp_path, partner_ca))
    server = Server(tmp_path, fqdn="ots.example.org", env=env)  # sync() must not raise
    state = server.get("/state")
    assert state["hub"] is None
    assert [p["code"] for p in state["settings_problems"]] == ["hub_ca_conflict"]
    assert not server.tls("hub-ca.pem").exists()
    assert len(state["federations"]) == 1
    # The rest of the plugin keeps working.
    assert server.send("PUT", "/server-role", {"enabled": True, "port": 9002}).status_code == 200


def test_environment_hub_comes_back_when_the_clashing_federation_goes(tmp_path, partner_ca):
    first = Server(tmp_path, fqdn="ots.example.org")
    group = _inbound(first, partner_ca).get_json()["federation"]["group"]
    server = Server(tmp_path, fqdn="ots.example.org", env=_hub_env(tmp_path, partner_ca))
    assert server.get("/state")["hub"] is None
    assert server.send("DELETE", f"/federations/{group}").status_code == 200
    assert server.get("/state")["hub"]["address"] == "hub.example.org:9102"
    assert server.tls("hub-ca.pem").exists() and len(server.identity_changes) == 1


def test_environment_hub_conflict_with_saved_hub_is_not_reported(tmp_path, partner_ca, hub_ca):
    """A hub saved on the screen wins: the environment hub is not in force, so it does not clash."""
    first = Server(tmp_path, fqdn="ots.example.org")
    assert _inbound(first, partner_ca).status_code == 201
    assert first.send("PUT", "/hub", {"address": "hub.example.org:9102", "server_name": "hub.example.org",
                                      "ca_pem": hub_ca}).status_code == 200
    server = Server(tmp_path, fqdn="ots.example.org", env=_hub_env(tmp_path, partner_ca))
    state = server.get("/state")
    assert state["hub"]["ca_fingerprint"] and state["settings_problems"] == []


# -- the plugin: daemon environment --------------------------------------------------------------

def test_daemon_gets_no_server_port_while_the_role_waits_for_a_name(monkeypatch):
    from tests.plugin.test_plugin_daemon_start import FakeSupervisor, _plugin
    plugin = _plugin(monkeypatch, State("", None, [], ServerRole(True, 9001)))
    plugin._start_daemon()
    assert FakeSupervisor.created[0].env["FED_SERVER_PORT"] == "0"


# -- review fixes ---------------------------------------------------------------------------------

JUNK_BLOCK = "-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n"


def _leaf(tmp_path):
    from ots_federation.pki import issue_hub_identity
    ca_pem, ca_key = ensure_federation_ca(tmp_path / "leaf-ca", has_federations=False)
    return issue_hub_identity(ca_pem, ca_key, "leaf.example.org")[0].decode().split("-----END CERTIFICATE-----")[0] \
        + "-----END CERTIFICATE-----\n"


def test_hub_ca_with_a_junk_block_is_refused_everywhere(tmp_path, partner_ca):
    """A broken block after a pinned partner CA must not slip past the clash check."""
    from ots_federation.settings import ca_digests, hub_ca_bundle
    bad = partner_ca + JUNK_BLOCK
    assert hub_ca_bundle(bad) is None
    assert ca_digests(bad) == ca_digests(partner_ca) and ca_digests(partner_ca)
    server = Server(tmp_path, fqdn="ots.example.org")
    assert _outbound(server, partner_ca).status_code == 201
    hub = {"address": "hub.example.org:9102", "server_name": "hub.example.org", "ca_pem": bad}
    _error(server.send("PUT", "/hub", hub), 422, "bad_hub_ca")
    env = {"OTS_FEDERATION_HUB_ADDRESS": "hub.example.org:9102", "OTS_FEDERATION_HUB_CA_PEM": bad}
    assert [p.code for p in deployment_defaults("", env).problems] == ["env_invalid"]


def test_hub_ca_must_be_a_ca_and_is_stored_re_encoded(tmp_path, hub_ca):
    from ots_federation.settings import hub_ca_bundle
    assert hub_ca_bundle(_leaf(tmp_path)) is None
    two = _ca(tmp_path, "root-a") + _ca(tmp_path, "root-b")
    assert hub_ca_bundle("comment line\n" + two + "trailer\n") == two
    server = Server(tmp_path, fqdn="ots.example.org")
    hub = {"address": "hub.example.org:9102", "server_name": "hub.example.org", "ca_pem": "note\n" + hub_ca}
    assert server.send("PUT", "/hub", hub).status_code == 200
    assert server.tls("hub-ca.pem").read_text() == hub_ca


def test_saved_hub_with_trailing_text_still_clashes(tmp_path, partner_ca):
    """Older state may hold a hub CA with text after it: the check reads its blocks one by one."""
    first = Server(tmp_path, fqdn="ots.example.org")
    assert _inbound(first, partner_ca).status_code == 201
    raw = json.loads((first.root / "state.json").read_text())
    raw["settings"]["hub"] = {"address": "hub.example.org:9102", "server_name": "hub.example.org",
                              "ca_pem": partner_ca + JUNK_BLOCK}
    (first.root / "state.json").write_text(json.dumps(raw))
    state = Server(tmp_path, fqdn="ots.example.org").get("/state")
    assert state["hub"] is None and "hub_ca_conflict" in [p["code"] for p in state["settings_problems"]]


def test_first_v2_write_keeps_the_v1_file_once(tmp_path):
    import os
    import stat
    _write_v1(tmp_path, server_name="manual.example.org", hub=None, server_role={"enabled": False, "port": 9001})
    original = (tmp_path / "federation" / "state.json").read_bytes()
    server = Server(tmp_path, fqdn="ots.example.org")
    copy = server.root / "state.v1.json"
    assert copy.read_bytes() == original
    assert stat.S_IMODE(os.stat(copy).st_mode) == 0o600
    assert server.send("PUT", "/server", {"name": "other.example.org"}).status_code == 200
    assert copy.read_bytes() == original


def test_fresh_install_writes_no_v1_copy(tmp_path):
    server = Server(tmp_path, fqdn="ots.example.org")
    assert server.send("PUT", "/server", {"name": "other.example.org"}).status_code == 200
    assert not (server.root / "state.v1.json").exists()


def test_variables_that_break_federations_are_reported(tmp_path, partner_ca):
    first = Server(tmp_path, fqdn="ots.example.org")
    assert _inbound(first, partner_ca).status_code == 201
    # Between restarts the deployment turns the role off and loses OTS_FQDN.
    server = Server(tmp_path, fqdn="", env={"OTS_FEDERATION_SERVER_ROLE": "off"})
    codes = [p["code"] for p in server.get("/state")["settings_problems"]]
    assert codes == ["inbound_without_role", "federations_without_name"]
    assert len(server.get("/state")["federations"]) == 1


def test_trailing_dot_is_dropped_from_server_names(tmp_path):
    assert deployment_defaults("ots.example.org.", {}).server_name == "ots.example.org"
    assert deployment_defaults("", {"OTS_FEDERATION_SERVER_NAME": "fed.example.org."}).server_name == "fed.example.org"
    server = Server(tmp_path, fqdn="ots.example.org")
    assert server.send("PUT", "/server", {"name": "new.example.org."}).get_json()["server_name"] == "new.example.org"


def test_ipv6_server_name_is_reported_not_used():
    defaults = deployment_defaults("2001:db8::7", {})
    assert defaults.server_name == "" and defaults.problems == (Problem("env_invalid", "OTS_FQDN"),)


@pytest.mark.parametrize("kind", ["fifo", "large", "directory"])
def test_hub_ca_file_that_is_not_a_small_file_does_not_hang(tmp_path, kind):
    import os
    path = tmp_path / "ca"
    if kind == "fifo":
        os.mkfifo(path)
    elif kind == "large":
        path.write_text("x" * 70000)
    else:
        path.mkdir()
    env = {"OTS_FEDERATION_HUB_ADDRESS": "hub.example.org:9102", "OTS_FEDERATION_HUB_CA_FILE": str(path)}
    assert [p.code for p in deployment_defaults("", env).problems] == ["env_hub_ca_unreadable"]


def test_state_shows_the_default_name_for_the_restore_warning(tmp_path):
    server = Server(tmp_path, fqdn="ots.example.org")
    assert server.send("PUT", "/server", {"name": "manual.example.org"}).status_code == 200
    state = server.get("/state")
    assert (state["server_name"], state["default_server_name"]) == ("manual.example.org", "ots.example.org")
    html = server.client.get(BASE + "/ui", headers={"X-Test-Role": "administrator"}).get_data(as_text=True)
    assert "restore_defaults_rename" in html
