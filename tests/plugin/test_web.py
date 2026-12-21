"""Routes of the Federation screen with fake OTS adapter and daemon (no OpenTAK Server needed)."""

import io
import json
import re
import tarfile
from functools import wraps

import pytest
from cryptography.x509 import load_pem_x509_certificate
from cryptography.x509.oid import NameOID
from flask import Flask, abort, request

from ots_federation.pki import ensure_federation_ca
from ots_federation.state import Federation, HubSettings, Saved, ServerRole, State, StateStore
from ots_federation.web import BASE, DaemonUnavailable, FederationService, create_blueprint



class FakeAdapter:
    def __init__(self):
        self.users = ["alice", "bob"]
        self.all_users = ["alice", "bob", "fed_daemon", "fed_FED_AAAA"]
        self.groups = ["__ANON__", "blue", "red"]
        self.missions = [{"name": "alpha", "password_protected": False},
                         {"name": "locked", "password_protected": True}]
        self.tech = {}
        self.viewers = {}
        self.removed = []

    def list_users(self):
        return list(self.users)

    def list_groups(self):
        return list(self.groups)

    def list_missions(self):
        return list(self.missions)

    def get_viewers(self, group):
        return sorted(self.viewers.get(group, []))

    def fail_next_write(self):
        self.ots_ca_pem = lambda: (_ for _ in ()).throw(RuntimeError("disk full"))

    def set_viewers(self, group, usernames):
        self.viewers[group] = list(usernames)

    def ensure_tech_user(self, username, incoming_group):
        self.tech[username] = incoming_group
        if incoming_group not in self.groups:  # OTS creates the incoming group
            self.groups.append(incoming_group)
        return (f"CERT {username}".encode(), f"KEY {username}".encode())

    def remove_tech_user(self, username):
        self.removed.append(username)
        self.tech.pop(username, None)

    def ots_ca_pem(self):
        return b"OTS CA"


class FakeDaemon:
    def __init__(self):
        self.probed = 0
        self.probed_groups = []
        self.links = {}
        self.down = False
        self.raw_status = None

    def status(self):
        if self.down:
            raise DaemonUnavailable()
        if self.raw_status is not None:
            return self.raw_status
        return {"hub": {"connected": True}, "links": dict(self.links)}

    def counters(self):
        return {"hubConnected": True, "groups": {}}

    def drops(self, limit):
        return {"drops": [], "limit": limit}

    def probe(self, group=None):
        self.probed += 1
        self.probed_groups.append(group)
        return {"ok": True, "ms": 12}


@pytest.fixture
def partner_ca(tmp_path):
    pem, _ = ensure_federation_ca(tmp_path / "partner", has_federations=False)
    return pem.decode()


@pytest.fixture
def env(tmp_path):
    root = tmp_path / "federation"
    adapter = FakeAdapter()
    identity_changes = []

    def admin_guard(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if request.headers.get("X-Test-Role") != "administrator":
                abort(403)
            return view(*args, **kwargs)
        return wrapped

    app = Flask(__name__)
    app.config.update(SECRET_KEY="test", TESTING=True)
    daemon = FakeDaemon()
    app.register_blueprint(create_blueprint(
        root=root, adapter=adapter, admin_guard=admin_guard,
        current_username=lambda: "admin1", default_server_name=lambda: "ots.example",
        daemon=daemon, status=lambda: {"mode": "subprocess", "running": True},
        on_identity_change=identity_changes.append))
    return {"app": app, "root": root, "adapter": adapter, "identity_changes": identity_changes,
            "daemon": daemon}


class Client:
    def __init__(self, app, role):
        self._client = app.test_client()
        self._headers = {"X-Test-Role": role}
        self._csrf = None

    def csrf(self):
        if self._csrf is None:
            html = self._client.get(BASE + "/ui", headers=self._headers).get_data(as_text=True)
            self._csrf = re.search(r'var csrfToken = "([^"]+)"', html).group(1)
        return self._csrf

    def get(self, path, **headers):
        return self._client.get(BASE + path, headers={**self._headers, **headers})

    def send(self, method, path, body=None):
        return self._client.open(BASE + path, method=method, json=body,
                                 headers={**self._headers, "X-CSRFToken": self.csrf()})


@pytest.fixture
def client_admin(env):
    return Client(env["app"], "administrator")


@pytest.fixture
def client_user(env):
    return Client(env["app"], "user")


def _new_federation(client, partner_ca, **extra):
    response = client.send("POST", "/federations", {"partner": "Unit Bravo", "partner_ca_pem": partner_ca, **extra})
    assert response.status_code == 201, response.get_json()
    return response.get_json()["federation"]


def test_routes_require_administrator(client_user):
    for path in ("/ui", "/config", "/state", "/diag", "/drops", "/backup", "/export-ca"):
        assert client_user.get(path).status_code == 403, path
    assert client_user._client.post(BASE + "/federations", json={},
                                    headers={"X-Test-Role": "user"}).status_code == 403


def test_config_is_empty_object(client_admin):
    response = client_admin.get("/config")
    assert response.status_code == 200 and response.get_json() == {}


def test_mutation_without_csrf_is_rejected(client_admin, partner_ca):
    response = client_admin._client.post(
        BASE + "/federations", json={"partner": "x", "partner_ca_pem": partner_ca},
        headers={"X-Test-Role": "administrator"})
    assert response.status_code == 400
    assert response.get_json()["error"] == "csrf"


def test_new_federation_has_empty_scope(client_admin, env, partner_ca):
    fed = _new_federation(client_admin, partner_ca, viewers=["alice"])
    assert re.fullmatch(r"FED-[0-9A-HJKMNP-TV-Z]{4}", fed["group"])
    assert fed["scope"] == {"all": False, "groups": [], "missions": []}
    assert fed["incoming_group"] == "partner-Unit-Bravo"
    assert fed["created_by"] == "ots:admin1"
    tech = "fed_" + fed["group"].replace("-", "_")
    assert env["adapter"].tech == {tech: "partner-Unit-Bravo"}
    assert env["adapter"].viewers == {"partner-Unit-Bravo": ["alice"]}
    daemon = json.loads((env["root"] / "daemon" / "federations.json").read_text())
    assert daemon["federations"][0]["scope"] == {"all": False, "groups": [], "missions": []}
    assert (env["root"] / "daemon" / "users" / f"{fed['group']}.pem").read_bytes() == f"CERT {tech}".encode()
    state = client_admin.get("/state").get_json()
    assert state["federations"][0]["viewers"] == ["alice"]
    assert state["server_name"] == "ots.example"
    assert state["missions"][1] == {"name": "locked", "password_protected": True}
    assert state["daemon"]["running"] is True
    assert len(state["ca_fingerprint"].split()) == 16


def test_new_federation_rejects_bad_input(client_admin, partner_ca):
    assert client_admin.send("POST", "/federations", {"partner": "", "partner_ca_pem": partner_ca}).status_code == 422
    bad_ca = client_admin.send("POST", "/federations", {"partner": "x", "partner_ca_pem": "nope"})
    assert bad_ca.status_code == 422 and bad_ca.get_json()["error"] == "bad_partner_ca"
    bad_group = client_admin.send("POST", "/federations",
                                  {"partner": "x", "partner_ca_pem": partner_ca, "incoming_group": "a.b"})
    assert bad_group.status_code == 422 and bad_group.get_json()["error"] == "bad_incoming_group"


def test_scope_all_requires_confirmation(client_admin, partner_ca):
    fed = _new_federation(client_admin, partner_ca)
    response = client_admin.send("PUT", f"/federations/{fed['group']}/scope", {"all": True})
    assert response.status_code == 422
    assert response.get_json()["error"] == "confirm_all_required"
    response = client_admin.send("PUT", f"/federations/{fed['group']}/scope", {"all": True, "confirm_all": True})
    assert response.status_code == 200
    assert response.get_json()["federation"]["scope"]["all"] is True


def test_scope_change_rewrites_daemon_files(client_admin, partner_ca, tmp_path, env):
    fed = _new_federation(client_admin, partner_ca)
    response = client_admin.send("PUT", f"/federations/{fed['group']}/scope",
                                 {"all": False, "groups": ["blue"], "missions": ["alpha"]})
    assert response.status_code == 200, response.get_json()
    daemon = json.loads((env["root"] / "daemon" / "federations.json").read_text())
    assert daemon["federations"][0]["scope"] == {"all": False, "groups": ["blue"], "missions": ["alpha"]}
    bad = client_admin.send("PUT", f"/federations/{fed['group']}/scope", {"groups": ["a.b"]})
    assert bad.status_code == 422 and bad.get_json()["error"] == "bad_scope"
    assert client_admin.send("PUT", "/federations/FED-ZZZZ/scope", {}).status_code == 404


def test_incoming_change(client_admin, partner_ca, env):
    fed = _new_federation(client_admin, partner_ca)
    response = client_admin.send("PUT", f"/federations/{fed['group']}/incoming",
                                 {"incoming_group": "guests", "viewers": ["bob"], "partner_groups": ["their_ops"]})
    assert response.status_code == 200, response.get_json()
    tech = "fed_" + fed["group"].replace("-", "_")
    assert env["adapter"].tech[tech] == "guests"
    assert env["adapter"].viewers["guests"] == ["bob"]
    daemon = json.loads((env["root"] / "daemon" / "federations.json").read_text())
    assert daemon["federations"][0]["incoming_group"] == "guests"
    assert daemon["federations"][0]["partner_groups"] == ["their_ops"]
    # partner-Unit-Bravo stays in OTS after the move, so the second federation needs a new name.
    second = _new_federation(client_admin, partner_ca, incoming_group="partner-two")
    taken = client_admin.send("PUT", f"/federations/{second['group']}/incoming",
                              {"incoming_group": "guests", "partner_groups": ["their_ops"]})
    assert taken.status_code == 422 and taken.get_json()["error"] == "partner_group_taken"


def test_delete_keeps_ca(client_admin, tmp_path, env, partner_ca):
    fed = _new_federation(client_admin, partner_ca)
    ca = (env["root"] / "ca" / "ca.pem").read_bytes()
    response = client_admin.send("DELETE", f"/federations/{fed['group']}")
    assert response.status_code == 200
    assert (env["root"] / "ca" / "ca.pem").read_bytes() == ca
    assert not (env["root"] / "daemon" / "users" / f"{fed['group']}.pem").exists()
    assert env["adapter"].removed == ["fed_" + fed["group"].replace("-", "_")]
    assert StateStore(env["root"]).load().federations == []
    assert json.loads((env["root"] / "daemon" / "federations.json").read_text())["federations"] == []


def test_hub_and_server_name_issue_identity(client_admin, env, partner_ca):
    hub_ca = partner_ca
    response = client_admin.send("PUT", "/hub", {"address": "hub.example:9102", "server_name": "hub.example",
                                                 "ca_pem": hub_ca})
    assert response.status_code == 200, response.get_json()
    tls = env["root"] / "daemon" / "tls"
    first = tls.joinpath("tls.crt").read_bytes()
    cn = load_pem_x509_certificate(first).subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value
    assert cn == "ots.example"
    assert tls.joinpath("hub-ca.pem").read_text().strip() == hub_ca.strip()
    # Unchanged identity is not re-issued on an unrelated change.
    _new_federation(client_admin, partner_ca)
    assert tls.joinpath("tls.crt").read_bytes() == first
    response = client_admin.send("PUT", "/server", {"name": "alpha.example"})
    assert response.status_code == 200
    second = tls.joinpath("tls.crt").read_bytes()
    assert second != first
    cn = load_pem_x509_certificate(second).subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value
    assert cn == "alpha.example"
    assert len(env["identity_changes"]) == 2
    bad = client_admin.send("PUT", "/hub", {"address": "no-port", "server_name": "hub", "ca_pem": hub_ca})
    assert bad.status_code == 422 and bad.get_json()["error"] == "bad_hub_address"
    assert client_admin.send("PUT", "/server", {"name": "bad name"}).status_code == 422


def test_backup_contains_ca_and_state(client_admin, env, partner_ca):
    _new_federation(client_admin, partner_ca)
    (env["root"] / "venv" / "bin").mkdir(parents=True)
    (env["root"] / "venv" / "bin" / "python").write_text("x")
    (env["root"] / "daemon.log").write_text("log")
    response = client_admin.get("/backup")
    assert response.status_code == 200
    assert response.mimetype == "application/gzip"
    with tarfile.open(fileobj=io.BytesIO(response.data), mode="r:gz") as archive:
        names = archive.getnames()
    assert "federation/ca/ca.pem" in names and "federation/ca/ca.key" in names
    assert "federation/state.json" in names
    assert not any("venv" in n or n.endswith(".log") for n in names)


def test_export_ca(client_admin, env):
    response = client_admin.get("/export-ca")
    assert response.status_code == 200
    assert response.data == (env["root"] / "ca" / "ca.pem").read_bytes()
    assert b"PRIVATE" not in response.data


def test_diagnostics_from_daemon(client_admin):
    assert client_admin.get("/diag").get_json()["status"]["hub"]["connected"] is True
    assert client_admin.get("/drops?limit=7").get_json()["limit"] == 7
    assert client_admin.send("POST", "/probe").get_json()["ok"] is True


def test_ca_missing_is_reported_not_recreated(client_admin, env, partner_ca):
    _new_federation(client_admin, partner_ca)
    (env["root"] / "ca" / "ca.key").unlink()
    response = client_admin.send("POST", "/federations", {"partner": "x", "partner_ca_pem": partner_ca})
    assert response.status_code == 409 and response.get_json()["error"] == "ca_missing"
    assert not (env["root"] / "ca" / "ca.key").exists()
    state = client_admin.get("/state").get_json()
    assert state["ca_error"]


def test_ui_has_csrf_token(client_admin):
    html = client_admin.get("/ui").get_data(as_text=True)
    assert re.search(r'var csrfToken = "[^"]+"', html)
    assert "Federation" in html


def test_polish_ui_for_accept_language_pl(client_admin, partner_ca):
    html = client_admin.get("/ui", **{"Accept-Language": "pl-PL,pl;q=0.9,en;q=0.5"}).get_data(as_text=True)
    assert 'lang="pl"' in html and "Federacje" in html
    assert "partner dostanie kopię bez hasła" in html
    english = client_admin.get("/ui", **{"Accept-Language": "en-US"}).get_data(as_text=True)
    assert 'lang="en"' in english and "the partner gets a copy without the password" in english
    error = client_admin._client.post(
        BASE + "/federations", json={"partner": "", "partner_ca_pem": partner_ca},
        headers={"X-Test-Role": "administrator", "X-CSRFToken": client_admin.csrf(), "Accept-Language": "pl"})
    assert error.get_json()["message"].startswith("Podaj nazwę partnera")


def test_mission_names_with_spaces_accepted(client_admin, partner_ca, env):
    fed = _new_federation(client_admin, partner_ca)
    name = "Ćwiczenie Żółw 2"
    response = client_admin.send("PUT", f"/federations/{fed['group']}/scope", {"missions": [name]})
    assert response.status_code == 200, response.get_json()
    daemon = json.loads((env["root"] / "daemon" / "federations.json").read_text())
    assert daemon["federations"][0]["scope"]["missions"] == [name]
    for bad in ("a\nb", "x" * 129, ""):
        response = client_admin.send("PUT", f"/federations/{fed['group']}/scope", {"missions": [bad]})
        assert response.status_code == 422 and response.get_json()["error"] == "bad_scope", bad


def test_delete_removes_tech_user_even_when_apply_fails(client_admin, partner_ca, env):
    fed = _new_federation(client_admin, partner_ca)
    env["adapter"].fail_next_write()
    response = client_admin.send("DELETE", f"/federations/{fed['group']}")
    assert response.status_code == 500 and response.get_json()["error"] == "apply_failed"
    assert env["adapter"].removed == ["fed_" + fed["group"].replace("-", "_")]


def test_viewers_exclude_technical_accounts(client_admin, partner_ca, env):
    for viewers in (["alice", "fed_daemon"], ["fed_FED_AAAA"]):
        response = client_admin.send("POST", "/federations",
                                     {"partner": "x", "partner_ca_pem": partner_ca, "viewers": viewers})
        assert response.status_code == 422 and response.get_json()["error"] == "bad_viewers"
    fed = _new_federation(client_admin, partner_ca)
    response = client_admin.send("PUT", f"/federations/{fed['group']}/incoming", {"viewers": ["fed_daemon"]})
    assert response.status_code == 422 and response.get_json()["error"] == "bad_viewers"
    # A technical account that got an OUT membership elsewhere is not shown as a viewer.
    env["adapter"].viewers[fed["incoming_group"]] = ["alice", "fed_daemon"]
    state = client_admin.get("/state").get_json()
    assert state["federations"][0]["viewers"] == ["alice"]
    assert not any(u.startswith("fed_") for u in state["users"])


def test_new_federation_joins_partner_group(client_admin, partner_ca):
    """Both sides of a federation must use one FED group: the joining side gives the partner's."""
    fed = _new_federation(client_admin, partner_ca, group="FED-7Q2K")
    assert fed["group"] == "FED-7Q2K"
    assert fed["tech_user"] == "fed_FED_7Q2K"
    taken = client_admin.send("POST", "/federations",
                              {"partner": "y", "partner_ca_pem": partner_ca, "group": "FED-7Q2K"})
    assert taken.status_code == 422 and taken.get_json()["error"] == "group_taken"
    for bad in ("FED-7Q2", "fed-7q2k", "FED-7Q2U", 5):
        response = client_admin.send("POST", "/federations",
                                     {"partner": "y", "partner_ca_pem": partner_ca, "group": bad})
        assert response.status_code == 422 and response.get_json()["error"] == "bad_group", bad


def test_incoming_group_must_be_new_or_federation_incoming(client_admin, partner_ca, env):
    for name, code in (("__ANON__", "incoming_group_anon"), ("blue", "incoming_group_exists")):
        response = client_admin.send("POST", "/federations",
                                     {"partner": "x", "partner_ca_pem": partner_ca, "incoming_group": name})
        assert response.status_code == 422 and response.get_json()["error"] == code, name
        error = client_admin._client.post(
            BASE + "/federations", json={"partner": "x", "partner_ca_pem": partner_ca, "incoming_group": name},
            headers={"X-Test-Role": "administrator", "X-CSRFToken": client_admin.csrf(), "Accept-Language": "pl"})
        assert error.get_json()["message"] and error.get_json()["message"] != response.get_json()["message"]
    assert StateStore(env["root"]).load().federations == []
    # A default name that collides with an existing team group is refused as well.
    env["adapter"].groups.append("partner-Unit-Bravo")
    response = client_admin.send("POST", "/federations", {"partner": "Unit Bravo", "partner_ca_pem": partner_ca})
    assert response.status_code == 422 and response.get_json()["error"] == "incoming_group_exists"
    env["adapter"].groups.remove("partner-Unit-Bravo")
    first = _new_federation(client_admin, partner_ca, incoming_group="guests")
    # The incoming group of another federation of this plugin may be shared.
    second = _new_federation(client_admin, partner_ca, incoming_group="guests")
    assert second["incoming_group"] == "guests"
    # Keeping its own (existing) incoming group is fine; moving into a team group is not.
    same = client_admin.send("PUT", f"/federations/{first['group']}/incoming", {"incoming_group": "guests"})
    assert same.status_code == 200, same.get_json()
    for name, code in (("red", "incoming_group_exists"), ("__ANON__", "incoming_group_anon")):
        response = client_admin.send("PUT", f"/federations/{first['group']}/incoming", {"incoming_group": name})
        assert response.status_code == 422 and response.get_json()["error"] == code, name
    assert StateStore(env["root"]).load().federations[0].incoming_group == "guests"


def test_ui_warns_when_scope_group_is_another_federation_incoming(client_admin):
    english = client_admin.get("/ui", **{"Accept-Language": "en"}).get_data(as_text=True)
    assert "scope_incoming_warning" in english and "will pass it on" in english
    polish = client_admin.get("/ui", **{"Accept-Language": "pl"}).get_data(as_text=True)
    assert "pójdzie dalej" in polish


def test_create_viewers_failure_is_structured_500(client_admin, partner_ca, env):
    def broken(group, usernames):
        raise RuntimeError("db down")

    env["adapter"].set_viewers = broken
    response = client_admin.send("POST", "/federations",
                                 {"partner": "x", "partner_ca_pem": partner_ca, "viewers": ["alice"]})
    assert response.status_code == 500 and response.get_json()["error"] == "apply_failed"
    assert "RuntimeError" in response.get_json()["message"]
    fed = StateStore(env["root"]).load().federations[0]
    response = client_admin.send("PUT", f"/federations/{fed.group}/incoming", {"viewers": ["bob"]})
    assert response.status_code == 500 and response.get_json()["error"] == "apply_failed"


def test_backup_holds_only_state_and_ca(client_admin, env, partner_ca):
    _new_federation(client_admin, partner_ca)
    root = env["root"]
    (root / "daemon-admin.secret").write_text("x" * 40)
    (root / "extra.txt").write_text("x")
    with tarfile.open(fileobj=io.BytesIO(client_admin.get("/backup").data), mode="r:gz") as archive:
        names = set(archive.getnames())
    assert names
    assert all(n == "federation" or n == "federation/state.json" or n == "federation/ca"
               or n.startswith("federation/ca/") for n in names), names
    assert {"federation/state.json", "federation/ca/ca.pem", "federation/ca/ca.key"} <= names


@pytest.fixture
def env_no_name(tmp_path):
    root = tmp_path / "federation"
    app = Flask(__name__)
    app.config.update(SECRET_KEY="test", TESTING=True)
    app.register_blueprint(create_blueprint(
        root=root, adapter=FakeAdapter(), admin_guard=lambda view: view,
        current_username=lambda: "admin1", default_server_name=lambda: "",
        daemon=FakeDaemon(), status=lambda: None, on_identity_change=lambda state: None))
    return app


def test_hub_needs_server_name_first(env_no_name, partner_ca):
    client = Client(env_no_name, "administrator")
    assert client.get("/state").get_json()["server_name"] in ("", None)
    hub = {"address": "hub.example:9102", "server_name": "hub.example", "ca_pem": partner_ca}
    response = client.send("PUT", "/hub", hub)
    assert response.status_code == 422 and response.get_json()["error"] == "server_name_required"
    assert client.send("PUT", "/server", {"name": "ots-a.example"}).status_code == 200
    assert client.send("PUT", "/hub", hub).status_code == 200


def _service(tmp_path, state):
    """state's name, hub and role are saved on the screen (layer 3)."""
    root = tmp_path / "federation"
    ensure_federation_ca(root, has_federations=False)
    state.saved = Saved(state.server_name, state.hub, state.hub is not None, state.server_role)
    StateStore(root).save(state)
    return root, FederationService(root, FakeAdapter(), default_server_name=lambda: "ots.example")


def _cn_of(path):
    return load_pem_x509_certificate(path.read_bytes()).subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value


def test_client_identity_without_hub_for_outbound_direct(tmp_path, partner_ca):
    fed = Federation("fed-ab12", "FED-AB12", "p", partner_ca, link="direct", direction="outbound",
                     partner_address="h.example:9001", tech_user="fed_FED_AB12", incoming_group="in")
    root, service = _service(tmp_path, State("ots.example", None, [fed]))
    service.sync()
    tls = root / "daemon" / "tls"
    assert (tls / "tls.crt").exists() and not (tls / "server.crt").exists()
    assert (root / "daemon" / "partners" / "FED-AB12.pem").read_text() == partner_ca


def test_identity_renewed_on_server_name_change(tmp_path):
    state = State("ots.example", HubSettings("hub:1", "hub", "HUBCA"), [], ServerRole(True, 9001))
    root, service = _service(tmp_path, state)
    service.sync()
    tls = root / "daemon" / "tls"
    first = {n: (tls / n).read_bytes() for n in ("tls.crt", "server.crt")}
    service.sync()
    assert {n: (tls / n).read_bytes() for n in first} == first  # unchanged: reused
    ca_before = (root / "ca" / "ca.pem").read_bytes()
    state.saved.server_name = "alpha.example"
    StateStore(root).save(state)
    service.sync()
    assert (root / "ca" / "ca.pem").read_bytes() == ca_before
    for name in first:
        assert (tls / name).read_bytes() != first[name]
        assert _cn_of(tls / name) == "alpha.example"


@pytest.mark.parametrize("days_before_expiry, reissued", [(20, True), (40, False)])
def test_identity_renewal_window(tmp_path, days_before_expiry, reissued):
    import datetime
    from ots_federation.pki import HUB_IDENTITY_DAYS
    state = State("ots.example", HubSettings("hub:1", "hub", "HUBCA"), [], ServerRole(True, 9001))
    root, service = _service(tmp_path, state)
    service.sync()
    tls = root / "daemon" / "tls"
    before = {n: (tls / n).read_bytes() for n in ("tls.crt", "tls.key", "server.crt", "server.key")}
    ca_before = (root / "ca" / "ca.pem").read_bytes()
    expiry = load_pem_x509_certificate(before["tls.crt"]).not_valid_after_utc
    assert HUB_IDENTITY_DAYS > 40
    service._now = lambda: expiry - datetime.timedelta(days=days_before_expiry)
    service.sync()
    after = {n: (tls / n).read_bytes() for n in before}
    assert (root / "ca" / "ca.pem").read_bytes() == ca_before
    for name in before:
        assert (after[name] != before[name]) is reissued, name
    if reissued:
        for name in ("tls.crt", "server.crt"):
            assert after[name].endswith(ca_before)


# -- stage 2: direct federations and the server role -----------------------------------

from markupsafe import escape  # noqa: E402
from ots_federation.i18n import MESSAGES  # noqa: E402
from ots_federation.pki import issue_hub_identity  # noqa: E402


def _ca(tmp_path, name):
    return ensure_federation_ca(tmp_path / name, has_federations=False)


@pytest.fixture
def bundle(tmp_path):
    """Root plus a second CA certificate: a pasted chain of two CA certificates."""
    return _ca(tmp_path, "root")[0].decode() + _ca(tmp_path, "inter")[0].decode()


def _direct(client, ca, direction="outbound", **extra):
    body = {"partner": "Unit Bravo", "partner_ca_pem": ca, "link": "direct", "direction": direction}
    if direction == "outbound":
        body["partner_address"] = "ots-b.example:9001"
    body.update(extra)
    return client.send("POST", "/federations", body)


def _daemon_entries(env):
    return json.loads((env["root"] / "daemon" / "federations.json").read_text())["federations"]


def _assert_error(response, status, code):
    assert response.status_code == status, response.get_json()
    assert response.get_json()["error"] == code, response.get_json()


def test_create_direct_outbound(client_admin, env, bundle):
    response = _direct(client_admin, bundle, partner_server_name="ots-b.example", partner_groups=["their_ops"])
    assert response.status_code == 201, response.get_json()
    fed = response.get_json()["federation"]
    assert fed["link"] == "direct" and fed["direction"] == "outbound"
    assert fed["partner_address"] == "ots-b.example:9001"
    assert fed["partner_server_name"] == "ots-b.example"
    assert fed["partner_groups"] == ["their_ops"]
    assert fed["scope"] == {"all": False, "groups": [], "missions": []}
    entry = _daemon_entries(env)[0]
    assert entry["link"] == "direct" and entry["direction"] == "outbound"
    assert entry["partner_address"] == "ots-b.example:9001"
    assert entry["partner_server_name"] == "ots-b.example"
    pinned = (env["root"] / "daemon" / "partners" / f"{fed['group']}.pem").read_text()
    assert pinned.count("BEGIN CERTIFICATE") == 2
    assert (env["root"] / "daemon" / "tls" / "tls.crt").exists()
    # The server role is on by default, so its certificate is there too.
    assert (env["root"] / "daemon" / "tls" / "server.crt").exists()


def test_create_direct_inbound(client_admin, env, partner_ca):
    assert client_admin.send("PUT", "/server-role", {"enabled": True, "port": 9001}).status_code == 200
    response = _direct(client_admin, partner_ca, direction="inbound")
    assert response.status_code == 201, response.get_json()
    fed = response.get_json()["federation"]
    assert fed["direction"] == "inbound" and fed["partner_address"] == ""
    entry = _daemon_entries(env)[0]
    assert entry["direction"] == "inbound" and "partner_address" not in entry
    assert (env["root"] / "daemon" / "tls" / "server.crt").exists()
    # An inbound federation names no partner address.
    _assert_error(_direct(client_admin, partner_ca, direction="inbound", partner_address="x.example:1"),
                  422, "bad_address")


def test_hub_federation_unchanged(client_admin, env, partner_ca):
    fed = _new_federation(client_admin, partner_ca)
    assert fed["link"] == "hub" and fed["direction"] == "" and fed["partner_address"] == ""
    assert _daemon_entries(env)[0]["link"] == "hub"
    _assert_error(client_admin.send("POST", "/federations", {"partner": "x", "partner_ca_pem": partner_ca,
                                                              "link": "satellite"}), 422, "bad_link")


def test_bad_partner_ca(client_admin, env, tmp_path):
    ca_pem, ca_key = _ca(tmp_path, "p")
    leaf_chain, _ = issue_hub_identity(ca_pem, ca_key, "leaf.example")
    for bad in (None, "", "nope", "-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----",
                leaf_chain.decode(), ca_pem.decode() + leaf_chain.decode()):
        _assert_error(_direct(client_admin, bad), 422, "bad_partner_ca")
    assert StateStore(env["root"]).load().federations == []


def test_bad_direction(client_admin, env, partner_ca):
    for direction in (None, "", "sideways"):
        body = {"partner": "x", "partner_ca_pem": partner_ca, "link": "direct",
                "partner_address": "h.example:9001"}
        if direction is not None:
            body["direction"] = direction
        _assert_error(client_admin.send("POST", "/federations", body), 422, "bad_direction")
    assert StateStore(env["root"]).load().federations == []


def test_bad_address(client_admin, env, partner_ca):
    for address in (None, "", "no-port", "h.example:0", "h.example:65536", "h.example:", "h_x.example:9001",
                    ":9001", "h.example:9a"):
        response = _direct(client_admin, partner_ca, partner_address=address)
        _assert_error(response, 422, "bad_address")
    assert StateStore(env["root"]).load().federations == []


def test_bad_partner_server_name(client_admin, env, partner_ca):
    _assert_error(_direct(client_admin, partner_ca, partner_server_name="bad name"), 422, "bad_partner_server_name")
    assert StateStore(env["root"]).load().federations == []


def test_ipv6_partner_address(client_admin, env, partner_ca, tmp_path):
    for bad in ("2001:db8::1:9001", "[2001:db8::1]", "[2001:db8::1]9001", "[10.0.0.1]:9001", "[nope]:9001"):
        _assert_error(_direct(client_admin, partner_ca, partner_address=bad), 422, "bad_address")
    assert StateStore(env["root"]).load().federations == []
    response = _direct(client_admin, partner_ca, partner_address="[2001:db8::1]:9001")
    assert response.status_code == 201, response.get_json()
    assert _daemon_entries(env)[0]["partner_address"] == "[2001:db8::1]:9001"
    other = _ca(tmp_path, "v4")[0].decode()
    assert _direct(client_admin, other, partner_address="192.0.2.7:9001").status_code == 201


def test_partner_ca_taken(client_admin, env, bundle, partner_ca, tmp_path):
    assert _direct(client_admin, bundle).status_code == 201
    # Same first certificate, different rest of the bundle: the same partner CA.
    first = bundle.split("-----END CERTIFICATE-----")[0] + "-----END CERTIFICATE-----\n"
    _assert_error(_direct(client_admin, first), 409, "partner_ca_taken")
    assert len(StateStore(env["root"]).load().federations) == 1
    # A hub federation with the same CA does not count.
    hub_ca = _ca(tmp_path, "hubbed")[0].decode()
    _new_federation(client_admin, hub_ca, incoming_group="hubbed")
    assert _direct(client_admin, hub_ca, incoming_group="direct-two").status_code == 201


def test_server_role_disabled(client_admin, env, partner_ca):
    assert client_admin.send("PUT", "/server-role", {"enabled": False}).status_code == 200
    _assert_error(_direct(client_admin, partner_ca, direction="inbound"), 422, "server_role_disabled")
    assert StateStore(env["root"]).load().federations == []


def test_direct_federation_without_hub_ok(client_admin, env, partner_ca):
    assert client_admin.get("/state").get_json()["hub"] is None
    response = _direct(client_admin, partner_ca)
    assert response.status_code == 201, response.get_json()
    assert StateStore(env["root"]).load().hub is None
    assert not (env["root"] / "daemon" / "tls" / "hub-ca.pem").exists()
    assert (env["root"] / "daemon" / "tls" / "tls.crt").exists()


def test_direct_outbound_needs_server_name(env_no_name, partner_ca):
    client = Client(env_no_name, "administrator")
    _assert_error(_direct(client, partner_ca), 422, "server_name_required")
    _assert_error(client.send("PUT", "/server-role", {"enabled": True, "port": 9001}), 422, "server_name_required")


def test_update_link_fields(client_admin, env, partner_ca, bundle, tmp_path):
    fed = _direct(client_admin, partner_ca).get_json()["federation"]
    group = fed["group"]
    response = client_admin.send("PUT", f"/federations/{group}/link", {
        "partner_address": "[2001:db8::2]:9443", "partner_server_name": "new.example",
        "partner_ca_pem": bundle, "partner_groups": ["ops"]})
    assert response.status_code == 200, response.get_json()
    updated = response.get_json()["federation"]
    assert updated["partner_address"] == "[2001:db8::2]:9443"
    assert updated["partner_server_name"] == "new.example" and updated["partner_groups"] == ["ops"]
    entry = _daemon_entries(env)[0]
    assert entry["partner_address"] == "[2001:db8::2]:9443" and entry["partner_server_name"] == "new.example"
    assert (env["root"] / "daemon" / "partners" / f"{group}.pem").read_text().count("BEGIN CERTIFICATE") == 2
    # An empty CA keeps the pinned one; an empty server name clears it.
    response = client_admin.send("PUT", f"/federations/{group}/link",
                                 {"partner_ca_pem": "", "partner_server_name": ""})
    assert response.status_code == 200, response.get_json()
    assert response.get_json()["federation"]["partner_server_name"] == ""
    assert (env["root"] / "daemon" / "partners" / f"{group}.pem").read_text().count("BEGIN CERTIFICATE") == 2
    # Same validations as on creation, nothing saved on error.
    for body, code in (({"partner_address": "no-port"}, "bad_address"),
                       ({"partner_ca_pem": "nope"}, "bad_partner_ca"),
                       ({"partner_server_name": "bad name"}, "bad_partner_server_name"),
                       ({"partner_groups": ["FED-AAAA"]}, "bad_partner_groups")):
        _assert_error(client_admin.send("PUT", f"/federations/{group}/link", body), 422, code)
    assert StateStore(env["root"]).load().federations[0].partner_address == "[2001:db8::2]:9443"
    other = _direct(client_admin, _ca(tmp_path, "other")[0].decode(), incoming_group="other").get_json()["federation"]
    _assert_error(client_admin.send("PUT", f"/federations/{other['group']}/link", {"partner_ca_pem": bundle}),
                  409, "partner_ca_taken")
    # Re-pinning its own CA is not a conflict.
    assert client_admin.send("PUT", f"/federations/{group}/link", {"partner_ca_pem": bundle}).status_code == 200
    hub_fed = _new_federation(client_admin, partner_ca, incoming_group="hubbed")
    _assert_error(client_admin.send("PUT", f"/federations/{hub_fed['group']}/link",
                                    {"partner_address": "h.example:1"}), 422, "not_direct")
    assert client_admin.send("PUT", "/federations/FED-ZZZZ/link", {}).status_code == 404


def test_server_role_toggle(client_admin, env, partner_ca):
    tls = env["root"] / "daemon" / "tls"
    changes = env["identity_changes"]
    response = client_admin.send("PUT", "/server-role", {"enabled": True, "port": 9443})
    assert response.status_code == 200, response.get_json()
    assert response.get_json()["server_role"] == {"enabled": True, "port": 9443}
    assert (tls / "server.crt").exists() and len(changes) == 1
    # Unchanged role: no daemon restart.
    assert client_admin.send("PUT", "/server-role", {"enabled": True, "port": 9443}).status_code == 200
    assert len(changes) == 1
    # The port reaches the daemon through its environment: restart.
    assert client_admin.send("PUT", "/server-role", {"enabled": True, "port": 9001}).status_code == 200
    assert len(changes) == 2
    assert client_admin.get("/state").get_json()["server_role"] == {"enabled": True, "port": 9001}
    for port in (0, 65536, "9001", True, None):
        _assert_error(client_admin.send("PUT", "/server-role", {"enabled": True, "port": port}), 422, "bad_port")
    _assert_error(client_admin.send("PUT", "/server-role", {"enabled": "yes", "port": 9001}), 422, "bad_server_role")
    fed = _direct(client_admin, partner_ca, direction="inbound").get_json()["federation"]
    _assert_error(client_admin.send("PUT", "/server-role", {"enabled": False, "port": 9001}),
                  409, "inbound_federations_exist")
    assert StateStore(env["root"]).load().server_role.enabled is True
    assert client_admin.send("DELETE", f"/federations/{fed['group']}").status_code == 200
    assert client_admin.send("PUT", "/server-role", {"enabled": False, "port": 9001}).status_code == 200
    assert not (tls / "server.crt").exists() and len(changes) == 3


def test_connection_details(client_admin, env):
    client_admin.send("PUT", "/server-role", {"enabled": True, "port": 9443})
    details = client_admin.get("/connection").get_json()
    ca = (env["root"] / "ca" / "ca.pem").read_text()
    assert details == {"server_name": "ots.example", "port": 9443, "enabled": True, "active": True, "ca_pem": ca,
                       "ca_fingerprint": details["ca_fingerprint"]}
    assert len(details["ca_fingerprint"].split()) == 16
    assert "PRIVATE" not in details["ca_pem"]


def test_state_includes_link_status(client_admin, env, partner_ca):
    fed = _direct(client_admin, partner_ca).get_json()["federation"]
    env["daemon"].links = {fed["group"]: {"kind": "direct-outbound", "connected": False,
                                          "last_error": "handshake failed"}}
    state = client_admin.get("/state").get_json()
    entry = state["federations"][0]
    assert entry["link"] == "direct" and entry["direction"] == "outbound"
    assert entry["partner_address"] == "ots-b.example:9001"
    assert entry["link_status"] == {"kind": "direct-outbound", "connected": False, "last_error": "handshake failed"}
    assert state["server_role"] == {"enabled": True, "port": 9001} and state["server_role_active"] is True
    env["daemon"].down = True
    assert client_admin.get("/state").get_json()["federations"][0]["link_status"] is None


def test_probe_forwards_group(client_admin, env, partner_ca):
    fed = _direct(client_admin, partner_ca).get_json()["federation"]
    assert client_admin.send("POST", "/probe", {"group": fed["group"]}).get_json()["ok"] is True
    assert client_admin.send("POST", "/probe").status_code == 200
    assert env["daemon"].probed_groups == [fed["group"], None]
    _assert_error(client_admin.send("POST", "/probe", {"group": "nope"}), 422, "bad_group")


def test_daemon_client_probe_group_in_query():
    from ots_federation.web import DaemonClient
    seen = []

    class Response(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def opener(req, timeout):
        seen.append(req.full_url)
        return Response(b'{"ok": true}')

    client = DaemonClient("http://127.0.0.1:1", "http://127.0.0.1:2/metrics", opener=opener)
    client.probe()
    client.probe("FED-AB12")
    assert seen == ["http://127.0.0.1:1/probe", "http://127.0.0.1:1/probe?group=FED-AB12"]


ADDRESS_CASES = [
    "h.example:9001", "h:1", "h:65535", "192.0.2.1:9001", "[2001:db8::1]:9001", "[::1]:1",
    "h.example", "h.example:0", "h.example:65536", "h.example:", ":9001", "h_x:9001", "-h:9001",
    "h-.example:9001", "2001:db8::1:9001", "[2001:db8::1]", "[2001:db8::1]9001", "[10.0.0.1]:9001",
    "[nope]:9001", "h.example:9a", "h.example:٣", "h.example: 9001", "a" * 64 + ":1", "", "[]:1",
]


def test_parse_address_matches_daemon():
    from ots_federation_daemon.federations import InvalidFederations
    from ots_federation_daemon.federations import parse_address as daemon_parse
    from ots_federation.web import parse_address as plugin_parse
    from ots_federation.web import Rejected
    for case in ADDRESS_CASES:
        try:
            expected = daemon_parse(case)
        except InvalidFederations:
            expected = None
        try:
            got = plugin_parse(case)
        except Rejected as error:
            assert error.code == "bad_address"
            got = None
        assert got == expected, case


NEW_KEYS = (
    "bad_link", "bad_direction", "bad_address", "bad_partner_server_name", "partner_ca_taken",
    "server_role_disabled", "bad_port", "bad_server_role", "inbound_federations_exist", "not_direct",
    "link_kind", "link_direct", "link_hub", "who_connects", "direction_outbound", "direction_inbound",
    "partner_address", "partner_server_name", "partner_ca_hint", "server_role", "server_role_enable",
    "server_port", "partner_details", "partner_details_hint", "link_connected", "link_disconnected",
    "link_last_error", "probe_partner", "inbound_needs_role", "save_link",
)


def test_new_texts_have_both_languages(client_admin):
    assert set(MESSAGES["en"]) == set(MESSAGES["pl"])
    for key in NEW_KEYS:
        assert MESSAGES["en"].get(key) and MESSAGES["pl"].get(key), key
        assert MESSAGES["en"][key] != MESSAGES["pl"][key] or key in ("server_port",), key
    english = client_admin.get("/ui", **{"Accept-Language": "en"}).get_data(as_text=True)
    polish = client_admin.get("/ui", **{"Accept-Language": "pl"}).get_data(as_text=True)
    for key in ("link_direct", "who_connects", "server_role", "partner_details", "partner_ca_hint"):
        assert str(escape(MESSAGES["en"][key])) in english and str(escape(MESSAGES["pl"][key])) in polish, key


def test_reconnect_hint_in_both_languages_on_the_screen(client_admin):
    # OTS 1.8.3 assigns a device's groups on its first event: connected devices need a reconnect.
    assert MESSAGES["en"]["viewers_reconnect_hint"] and MESSAGES["pl"]["viewers_reconnect_hint"]
    assert MESSAGES["en"]["viewers_reconnect_hint"] != MESSAGES["pl"]["viewers_reconnect_hint"]
    english = client_admin.get("/ui", **{"Accept-Language": "en"}).get_data(as_text=True)
    polish = client_admin.get("/ui", **{"Accept-Language": "pl"}).get_data(as_text=True)
    assert str(escape(MESSAGES["en"]["viewers_reconnect_hint"])) in english
    assert str(escape(MESSAGES["pl"]["viewers_reconnect_hint"])) in polish


def test_partner_ca_overlapping_bundles_taken(client_admin, env, tmp_path):
    """The daemon maps a partner by its CA bundle; a shared certificate would deny both forever."""
    root = _ca(tmp_path, "shared-root")[0].decode()
    first = _ca(tmp_path, "inter-one")[0].decode() + root
    assert _direct(client_admin, first).status_code == 201
    # Different first certificate, shared root further down: still the same CA.
    second = _ca(tmp_path, "inter-two")[0].decode() + root
    _assert_error(_direct(client_admin, second, incoming_group="second"), 409, "partner_ca_taken")
    other = _direct(client_admin, _ca(tmp_path, "unrelated")[0].decode(), incoming_group="other")
    assert other.status_code == 201
    group = other.get_json()["federation"]["group"]
    _assert_error(client_admin.send("PUT", f"/federations/{group}/link", {"partner_ca_pem": root}),
                  409, "partner_ca_taken")
    assert len(StateStore(env["root"]).load().federations) == 2


def test_partner_ca_cannot_be_our_ca_or_hub_ca(client_admin, env, partner_ca, tmp_path):
    hub_ca = _ca(tmp_path, "hub")[0].decode()
    assert client_admin.send("PUT", "/hub", {"address": "hub.example:9102", "server_name": "hub.example",
                                             "ca_pem": hub_ca}).status_code == 200
    _direct(client_admin, partner_ca)  # creates our federation CA
    ours = (env["root"] / "ca" / "ca.pem").read_text()
    for bad in (ours, partner_ca + ours, hub_ca, _ca(tmp_path, "x")[0].decode() + hub_ca):
        _assert_error(_direct(client_admin, bad, incoming_group="bad"), 409, "partner_ca_own")
    assert len(StateStore(env["root"]).load().federations) == 1


def test_state_survives_daemon_status_that_is_not_an_object(client_admin, env, partner_ca):
    _direct(client_admin, partner_ca)
    for raw in (["not", "a", "dict"], {"links": ["x"]}, "text"):
        env["daemon"].raw_status = raw
        response = client_admin.get("/state")
        assert response.status_code == 200, raw
        assert response.get_json()["federations"][0]["group"]


def test_ui_hides_server_name_note_when_federations_without_name_problem_shown(client_admin):
    """Both the settings problem and the older note would say the same thing: the screen shows
    server_name_missing only when federations_without_name is not among the problems."""
    html = client_admin.get("/ui", **{"Accept-Language": "en"}).get_data(as_text=True)
    assert '"federations_without_name"' in html
    line = next(l for l in html.splitlines() if "T.server_name_missing" in l)
    assert "withoutName" in line, line
