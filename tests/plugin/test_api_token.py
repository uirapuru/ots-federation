"""Optional API token on the management routes (api_token.py)."""

from functools import wraps

import pytest
from flask import Flask, abort, request

from ots_federation import api_token
from ots_federation.pki import ensure_federation_ca
from ots_federation.web import BASE, create_blueprint

from tests.plugin.test_web import FakeAdapter, FakeDaemon

TOKEN = "t" * 40


def _session_guard(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if request.headers.get("X-Test-Role") != "administrator":
            abort(403)
        return view(*args, **kwargs)
    return wrapped


def _app(tmp_path, source, prefix="taklab"):
    app = Flask(__name__)
    app.config.update(SECRET_KEY="test", TESTING=True)
    adapter = FakeAdapter()
    app.register_blueprint(create_blueprint(
        root=tmp_path / "federation", adapter=adapter, admin_guard=_session_guard,
        current_username=lambda: "admin1", default_server_name=lambda: "ots.example",
        daemon=FakeDaemon(), status=lambda: {"mode": "subprocess", "running": True},
        on_identity_change=lambda state: None, token_source=source, actor_prefix=prefix))
    return app, adapter


@pytest.fixture
def partner_ca(tmp_path):
    pem, _ = ensure_federation_ca(tmp_path / "partner", has_federations=False)
    return pem.decode()


@pytest.fixture
def token_file(tmp_path):
    path = tmp_path / "token"
    path.write_text(TOKEN + "\n")
    return path


def _bearer(token=TOKEN, **extra):
    return {"Authorization": f"Bearer {token}", **extra}


def test_off_by_default_bearer_header_is_ignored(tmp_path):
    assert api_token.token_source({}) is None
    app, _ = _app(tmp_path, None)
    client = app.test_client()
    # A proxy may add its own Authorization header: with the feature off the session decides.
    assert client.get(BASE + "/state", headers={**_bearer(), "X-Test-Role": "administrator"}).status_code == 200
    assert client.get(BASE + "/state", headers=_bearer()).status_code == 403


def test_session_path_unchanged_when_token_enabled(tmp_path, token_file):
    app, _ = _app(tmp_path, api_token.token_source({api_token.TOKEN_FILE_ENV: str(token_file)}))
    client = app.test_client()
    assert client.get(BASE + "/state").status_code == 403
    assert client.get(BASE + "/state", headers={"X-Test-Role": "administrator"}).status_code == 200


def test_valid_token_reads_and_changes_without_csrf(tmp_path, token_file, partner_ca):
    app, _ = _app(tmp_path, api_token.token_source({api_token.TOKEN_FILE_ENV: str(token_file)}))
    client = app.test_client()
    assert client.get(BASE + "/state", headers=_bearer()).status_code == 200
    response = client.post(BASE + "/federations", headers=_bearer(**{api_token.ACTOR_HEADER: "operator1"}),
                           json={"partner": "Unit Bravo", "partner_ca_pem": partner_ca, "group": "FED-AB12"})
    assert response.status_code == 201, response.get_json()
    federation = response.get_json()["federation"]
    assert federation["group"] == "FED-AB12"
    assert federation["created_by"] == "taklab:operator1"


def test_session_change_still_needs_csrf(tmp_path, token_file, partner_ca):
    app, _ = _app(tmp_path, api_token.token_source({api_token.TOKEN_FILE_ENV: str(token_file)}))
    response = app.test_client().post(BASE + "/federations", headers={"X-Test-Role": "administrator"},
                                      json={"partner": "Unit Bravo", "partner_ca_pem": partner_ca})
    assert response.status_code == 400
    assert response.get_json()["error"] == "csrf"


def test_wrong_token_is_refused(tmp_path, token_file):
    app, _ = _app(tmp_path, api_token.token_source({api_token.TOKEN_FILE_ENV: str(token_file)}))
    client = app.test_client()
    for header in (_bearer("x" * 40), _bearer(TOKEN[:-1]), _bearer("")):
        assert client.get(BASE + "/state", headers=header).status_code == 401


def test_short_or_missing_token_file_refuses_everything(tmp_path):
    short = tmp_path / "short"
    short.write_text("abc")
    for path in (short, tmp_path / "missing"):
        source = api_token.token_source({api_token.TOKEN_FILE_ENV: str(path)})
        assert source() is None
        app, _ = _app(tmp_path / path.name, source)
        assert app.test_client().get(BASE + "/state", headers=_bearer("abc")).status_code == 401


def test_token_rotation_needs_no_restart(tmp_path, token_file):
    app, _ = _app(tmp_path, api_token.token_source({api_token.TOKEN_FILE_ENV: str(token_file)}))
    client = app.test_client()
    assert client.get(BASE + "/state", headers=_bearer()).status_code == 200
    token_file.write_text("n" * 40)
    assert client.get(BASE + "/state", headers=_bearer()).status_code == 401
    assert client.get(BASE + "/state", headers=_bearer("n" * 40)).status_code == 200


@pytest.mark.parametrize("actor", ["a b", "x" * 65, "operator1/x", "taklab:operator1"])
def test_bad_actor_is_rejected(tmp_path, token_file, actor):
    app, _ = _app(tmp_path, api_token.token_source({api_token.TOKEN_FILE_ENV: str(token_file)}))
    response = app.test_client().get(BASE + "/state", headers=_bearer(**{api_token.ACTOR_HEADER: actor}))
    assert response.status_code == 422
    assert response.get_json()["error"] == "bad_actor"


def test_actor_prefix_falls_back_to_default():
    assert api_token.actor_prefix({}) == "api"
    assert api_token.actor_prefix({api_token.ACTOR_PREFIX_ENV: "taklab"}) == "taklab"
    assert api_token.actor_prefix({api_token.ACTOR_PREFIX_ENV: "bad prefix:"}) == "api"
    # "ots:" marks session changes: a token change must never look like one.
    assert api_token.actor_prefix({api_token.ACTOR_PREFIX_ENV: "ots"}) == "api"
    assert api_token.actor_prefix({api_token.ACTOR_PREFIX_ENV: "OTS"}) == "api"


@pytest.mark.parametrize("method,path", [("GET", "/backup"), ("GET", "/ui"), ("POST", "/probe"),
                                         ("GET", "/diag"), ("GET", "/drops"), ("GET", "/config")])
def test_token_does_not_open_session_only_routes(tmp_path, token_file, method, path):
    app, _ = _app(tmp_path, api_token.token_source({api_token.TOKEN_FILE_ENV: str(token_file)}))
    response = app.test_client().open(BASE + path, method=method, headers=_bearer(), json={})
    assert response.status_code in (401, 403)


def test_token_reads_public_ca_only(tmp_path, token_file):
    app, _ = _app(tmp_path, api_token.token_source({api_token.TOKEN_FILE_ENV: str(token_file)}))
    response = app.test_client().get(BASE + "/export-ca", headers=_bearer())
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "BEGIN CERTIFICATE" in body and "PRIVATE KEY" not in body


def test_token_marker_does_not_leak_through_shared_app_context(tmp_path, token_file, partner_ca):
    app, _ = _app(tmp_path, api_token.token_source({api_token.TOKEN_FILE_ENV: str(token_file)}))
    client = app.test_client()
    with app.app_context():
        assert client.get(BASE + "/state", headers=_bearer()).status_code == 200
        response = client.post(BASE + "/federations", headers={"X-Test-Role": "administrator"},
                               json={"partner": "Unit Bravo", "partner_ca_pem": partner_ca})
    assert response.status_code == 400
    assert response.get_json()["error"] == "csrf"


def test_session_post_with_bogus_bearer_and_no_csrf_is_refused(tmp_path, token_file, partner_ca):
    app, _ = _app(tmp_path, api_token.token_source({api_token.TOKEN_FILE_ENV: str(token_file)}))
    response = app.test_client().post(
        BASE + "/federations", headers={**_bearer("x" * 40), "X-Test-Role": "administrator"},
        json={"partner": "Unit Bravo", "partner_ca_pem": partner_ca})
    assert response.status_code == 401


def test_default_actor_is_token(tmp_path, token_file, partner_ca):
    app, _ = _app(tmp_path, api_token.token_source({api_token.TOKEN_FILE_ENV: str(token_file)}))
    response = app.test_client().post(BASE + "/federations", headers=_bearer(),
                                      json={"partner": "Unit Bravo", "partner_ca_pem": partner_ca})
    assert response.status_code == 201
    assert response.get_json()["federation"]["created_by"] == "taklab:token"


def test_token_file_problem_is_logged_once(tmp_path, caplog):
    path = tmp_path / "token"
    source = api_token.token_source({api_token.TOKEN_FILE_ENV: str(path)})
    with caplog.at_level("INFO", logger="ots_federation.api_token"):
        for _ in range(3):
            assert source() is None
        path.write_text(TOKEN)
        assert source() == TOKEN
        assert source() == TOKEN
        path.write_text("short")
        assert source() is None
        assert source() is None
    errors = [r for r in caplog.records if r.levelname == "ERROR"]
    assert len(errors) == 2
    assert sum("usable again" in r.getMessage() for r in caplog.records) == 1


def test_non_ascii_token_file_is_refused(tmp_path):
    path = tmp_path / "token"
    path.write_text("ż" * 40, encoding="utf-8")
    assert api_token.token_source({api_token.TOKEN_FILE_ENV: str(path)})() is None
