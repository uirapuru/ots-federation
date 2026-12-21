"""FederationPlugin as OpenTAK Server sees it: metadata, entry point, activation and roles."""

from importlib import metadata

import pytest

pytest.importorskip("opentakserver", reason="OpenTAKServer not installed (install the 'dev' extra)")
pytest.importorskip("flask_security", reason="Flask-Security-Too not installed")

from ots_federation import plugin as plugin_module  # noqa: E402
from ots_federation.plugin import FederationPlugin  # noqa: E402
from ots_federation.web import BASE  # noqa: E402
from tests.plugin.test_ots_adapter import _plain_user, app  # noqa: E402,F401 - fixture


class FakeSupervisor:
    instances = []

    def __init__(self, root, config, env, **_):
        self.root, self.config, self.env = root, config, env
        self.started = self.stopped = False
        FakeSupervisor.instances.append(self)

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True

    def status(self):
        return {"mode": "subprocess", "running": self.started and not self.stopped}


def test_metadata_fields_for_ots_ui():
    meta = FederationPlugin().load_metadata()
    assert meta["project_url"] == []
    assert "author_email" in meta and meta["author_email"] == ""
    assert meta["license"] == "GPL-3.0-or-later"
    assert meta["description"]
    assert meta["distro"] == "ots-federation"
    info = FederationPlugin().get_info()
    assert info["routes"] == [BASE + "/ui"]


def test_entry_point_in_ots_plugin_group():
    from opentakserver.plugins.Plugin import Plugin

    points = [ep for ep in metadata.entry_points(group=Plugin.group) if ep.value == "ots_federation.plugin:FederationPlugin"]
    assert len(points) == 1
    assert points[0].load() is FederationPlugin


@pytest.fixture
def activated(app, tmp_path, monkeypatch):  # noqa: F811
    FakeSupervisor.instances = []
    monkeypatch.setattr(plugin_module, "Supervisor", FakeSupervisor)
    monkeypatch.setattr(plugin_module.atexit, "register", lambda fn: None)
    app.config.update(OTS_DATA_FOLDER=str(tmp_path / "ots"), OTS_FQDN="ots.example",
                      SECURITY_PASSWORD_HASH="plaintext", WTF_CSRF_ENABLED=False)
    plugin = FederationPlugin()
    plugin.activate(app, True)
    app.register_blueprint(plugin.blueprint)
    with app.app_context():
        _plain_user(app, "operator")
        app.security.datastore.create_user(username="boss", password="x" * 12, roles=["administrator"])
        from opentakserver.extensions import db

        db.session.commit()
    return plugin


def _fresh_user():
    """The app fixture keeps one app context open, so Flask-Login's cached user in g would
    leak between requests; drop it before each request."""
    from flask import g

    g.pop("_login_user", None)


def _get(client, path):
    _fresh_user()
    return client.get(path)


def _login(app, username):  # noqa: F811
    from opentakserver.extensions import db
    from opentakserver.models.user import User

    client = app.test_client()
    with app.app_context():
        user = db.session.execute(db.select(User).filter_by(username=username)).scalar_one()
        uniquifier = user.fs_uniquifier
    with client.session_transaction() as session:
        session["_user_id"] = uniquifier
        session["_fresh"] = True
    return client


def test_activate_starts_daemon_and_prepares_files(activated, tmp_path):
    root = tmp_path / "ots" / "federation"
    supervisor = FakeSupervisor.instances[-1]
    assert supervisor.started and supervisor.root == root
    assert supervisor.env["FED_ENV_NAME"] == "ots.example"
    assert supervisor.env["FED_OTS_ADMIN_USERNAME"] == "fed_daemon"
    assert (root / "ca" / "ca.pem").is_file()
    assert (root / "daemon" / "federations.json").is_file()


def test_routes_need_administrator_role(activated, app):  # noqa: F811
    assert _get(app.test_client(), BASE + "/state").status_code in (401, 403)
    assert _get(_login(app, "operator"), BASE + "/state").status_code == 403
    admin = _login(app, "boss")
    response = _get(admin, BASE + "/state")
    assert response.status_code == 200, response.get_data(as_text=True)
    assert response.get_json()["server_name"] == "ots.example"
    assert _get(admin, BASE + "/config").get_json() == {}


def test_disabled_plugin_answers_404_and_stops_daemon(activated, app):  # noqa: F811
    activated.activate(app, False)
    assert FakeSupervisor.instances[-1].stopped
    assert _get(_login(app, "boss"), BASE + "/state").status_code == 404
    activated.activate(app, True)
    assert FakeSupervisor.instances[-1].started
    assert _get(_login(app, "boss"), BASE + "/state").status_code == 200


def test_new_federation_through_real_ots_models(activated, app, tmp_path):  # noqa: F811
    import re

    from ots_federation.pki import ensure_federation_ca

    partner_ca = ensure_federation_ca(tmp_path / "partner", has_federations=False)[0].decode()
    admin = _login(app, "boss")
    html = _get(admin, BASE + "/ui").get_data(as_text=True)
    token = re.search(r'var csrfToken = "([^"]+)"', html).group(1)
    _fresh_user()
    response = admin.post(BASE + "/federations", headers={"X-CSRFToken": token},
                          json={"partner": "Bravo", "partner_ca_pem": partner_ca, "viewers": ["operator"]})
    assert response.status_code == 201, response.get_data(as_text=True)
    group = response.get_json()["federation"]["group"]
    assert response.get_json()["federation"]["viewers"] == ["operator"]
    assert response.get_json()["federation"]["created_by"] == "ots:boss"
    users = tmp_path / "ots" / "federation" / "daemon" / "users"
    assert b"BEGIN CERTIFICATE" in (users / f"{group}.pem").read_bytes()
    _fresh_user()
    response = admin.delete(BASE + f"/federations/{group}", headers={"X-CSRFToken": token})
    assert response.status_code == 200
    assert not (users / f"{group}.pem").exists()


@pytest.mark.parametrize("fqdn, expected", [(None, ""), ("", ""), ("_", ""), (" _ ", ""),
                                            ("ots.example.org", "ots.example.org")])
def test_default_server_name_never_uses_hostname(fqdn, expected):
    class App:
        config = {} if fqdn is None else {"OTS_FQDN": fqdn}

    assert plugin_module.default_server_name(App(), {}) == expected


class _NoConfig:
    config = {}


@pytest.mark.parametrize("config, env, expected", [
    ({}, {"OTS_FQDN": "ots.example.org"}, "ots.example.org"),   # OTS 1.8.x: only the environment
    ({}, {"OTS_FQDN": "_"}, ""),
    ({"OTS_FQDN": "_"}, {"OTS_FQDN": "env.example.org"}, "env.example.org"),
    ({"OTS_FQDN": "cfg.example.org"}, {"OTS_FQDN": "env.example.org"}, "cfg.example.org"),
])
def test_default_server_name_falls_back_to_the_environment(config, env, expected):
    class App:
        pass
    App.config = config
    assert plugin_module.default_server_name(App(), env) == expected


def test_default_server_name_reads_os_environ(monkeypatch):
    monkeypatch.setenv("OTS_FQDN", "ots.example.org")
    assert plugin_module.default_server_name(_NoConfig()) == "ots.example.org"
