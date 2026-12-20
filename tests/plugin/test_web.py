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
from ots_federation.state import Federation, HubSettings, ServerRole, State, StateStore
from ots_federation.web import BASE, FederationService, create_blueprint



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

    def status(self):
        return {"hub": {"connected": True}}

    def counters(self):
        return {"hubConnected": True, "groups": {}}

    def drops(self, limit):
        return {"drops": [], "limit": limit}

    def probe(self):
        self.probed += 1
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
    app.register_blueprint(create_blueprint(
        root=root, adapter=adapter, admin_guard=admin_guard,
        current_username=lambda: "admin1", default_server_name=lambda: "ots.example",
        daemon=FakeDaemon(), status=lambda: {"mode": "subprocess", "running": True},
        on_identity_change=identity_changes.append))
    return {"app": app, "root": root, "adapter": adapter, "identity_changes": identity_changes}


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
    root = tmp_path / "federation"
    ensure_federation_ca(root, has_federations=False)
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
    state.server_name = "alpha.example"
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
