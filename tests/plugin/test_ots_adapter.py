"""OtsAdapter against real OpenTAK Server models on throwaway SQLite.

Needs OpenTAKServer importable (``pip install -e .[dev]`` brings opentakserver==1.8.3);
without it the whole module is skipped.
"""

import importlib
import os
import pkgutil
import stat

import pytest

pytest.importorskip(
    "opentakserver", reason="OpenTAKServer not installed (install the 'dev' extra)"
)
pytest.importorskip("flask_security", reason="Flask-Security-Too not installed")

from ots_federation.ots_adapter import OtsAdapter  # noqa: E402


@pytest.fixture
def app(tmp_path):
    import logging

    from flask import Flask
    from flask_security import Security, SQLAlchemyUserDatastore

    from flask_security.models import fsqla_v3 as fsqla

    import opentakserver.models as models_pkg
    from opentakserver.certificate_authority import CertificateAuthority
    from opentakserver.extensions import db

    if fsqla.FsModels.db is None:  # once per process: re-running redefines roles_users
        fsqla.FsModels.set_db_info(db)  # same call OTS makes before importing User/Role
    from opentakserver.models.Group import Group, GroupTypeEnum
    from opentakserver.models.role import Role
    from opentakserver.models.user import User
    from opentakserver.models.WebAuthn import WebAuthn

    for mod in pkgutil.iter_modules(models_pkg.__path__):
        importlib.import_module(f"opentakserver.models.{mod.name}")

    app = Flask(__name__)
    ca_folder = tmp_path / "ca"
    app.config.update(
        SECRET_KEY="test",
        SECURITY_PASSWORD_SALT="salt",
        SECURITY_PASSWORD_HASH="plaintext",
        SQLALCHEMY_ENGINE_OPTIONS={"plugins": []},  # OTS enables geoalchemy2/spatialite; not needed here
        SQLALCHEMY_DATABASE_URI=f"sqlite:///{tmp_path / 'ots.db'}",
        OTS_CA_FOLDER=str(ca_folder),
        OTS_CA_PASSWORD="atakatak",
        OTS_CA_EXPIRATION_TIME=30,
        OTS_CA_NAME="Test-CA",
        OTS_CA_SUBJECT="/C=WW/ST=XX/L=YY/O=ZZ/OU=Test",
    )
    db.init_app(app)
    app.security = Security(app, SQLAlchemyUserDatastore(db, User, Role, WebAuthn))
    with app.app_context():
        # Point/Geometry columns need spatialite; create only the tables the adapter touches.
        needed = ("user", "role", "roles_users", "groups", "groups_users", "missions", "web_authn", "tokens", "video_streams", "euds", "data_packages", "certificates", "mission_invitations")
        db.metadata.create_all(
            db.engine, tables=[t for n, t in db.metadata.tables.items() if n in needed]
        )
        anon = Group()
        anon.name = "__ANON__"
        anon.type = GroupTypeEnum.SYSTEM
        anon.bitpos = 2
        db.session.add(anon)
        db.session.commit()
        app.security.datastore.find_or_create_role(name="user", permissions={"user-read"})
        app.security.datastore.find_or_create_role(
            name="administrator", permissions={"administrator"}
        )
        db.session.commit()
        CertificateAuthority(logging.getLogger("test"), app).create_ca()
        yield app


def _memberships(app, username):
    from opentakserver.extensions import db
    from opentakserver.models.GroupUser import GroupUser
    from opentakserver.models.user import User

    user = db.session.execute(db.select(User).filter_by(username=username)).scalar_one()
    return {
        (m.group.name, m.direction)
        for m in db.session.execute(db.select(GroupUser).filter_by(user_id=user.id)).scalars()
    }


def _plain_user(app, name, groups=()):
    from opentakserver.extensions import db
    from opentakserver.models.Group import Group
    from opentakserver.models.GroupUser import GroupUser

    user = app.security.datastore.create_user(
        username=name, password="x" * 12, roles=["user"]
    )
    db.session.commit()
    for gname, direction in groups:
        group = db.session.execute(db.select(Group).filter_by(name=gname)).scalar_one()
        db.session.add(GroupUser(user_id=user.id, group_id=group.id, direction=direction, enabled=True))
    db.session.commit()
    return user


def test_ensure_tech_user_creates_in_membership(app):
    from opentakserver.extensions import db
    from opentakserver.models.user import User

    adapter = OtsAdapter(app)
    cert, key = adapter.ensure_tech_user("fed_FED_AB12", "FED-AB12-in")
    assert b"BEGIN CERTIFICATE" in cert
    assert b"PRIVATE KEY" in key and b"ENCRYPTED" not in key
    assert _memberships(app, "fed_FED_AB12") == {("FED-AB12-in", "IN")}
    user = db.session.execute(db.select(User).filter_by(username="fed_FED_AB12")).scalar_one()
    assert [r.name for r in user.roles] == ["user"]
    assert user.active
    assert user.password  # random hash nobody knows; login is by certificate only
    assert not user.verify_and_update_password("password")
    assert "FED-AB12-in" in adapter.list_groups()


def test_ensure_tech_user_is_idempotent(app):
    adapter = OtsAdapter(app)
    first = adapter.ensure_tech_user("fed_FED_AB12", "FED-AB12-in")
    second = adapter.ensure_tech_user("fed_FED_AB12", "FED-AB12-in")
    assert first == second
    assert _memberships(app, "fed_FED_AB12") == {("FED-AB12-in", "IN")}


def test_ensure_tech_user_moves_to_new_incoming_group(app):
    adapter = OtsAdapter(app)
    adapter.ensure_tech_user("fed_FED_AB12", "FED-AB12-in")
    adapter.ensure_tech_user("fed_FED_AB12", "guests")
    # Partner data lands in exactly one local group: the old one stops receiving it.
    assert _memberships(app, "fed_FED_AB12") == {("guests", "IN")}


def test_add_viewer_without_groups_keeps_anon(app):
    adapter = OtsAdapter(app)
    adapter.ensure_tech_user("fed_FED_AB12", "FED-AB12-in")
    _plain_user(app, "alice")
    adapter.set_viewers("FED-AB12-in", ["alice"])
    assert _memberships(app, "alice") == {
        ("FED-AB12-in", "OUT"),
        ("__ANON__", "IN"),
        ("__ANON__", "OUT"),
    }


def test_viewer_with_groups_does_not_get_anon(app):
    adapter = OtsAdapter(app)
    adapter.ensure_tech_user("fed_FED_AB12", "FED-AB12-in")
    _plain_user(app, "bob", [("__ANON__", "IN")])
    adapter.set_viewers("FED-AB12-in", ["bob"])
    assert _memberships(app, "bob") == {("FED-AB12-in", "OUT"), ("__ANON__", "IN")}


def test_set_viewers_removes_out_from_others(app):
    adapter = OtsAdapter(app)
    adapter.ensure_tech_user("fed_FED_AB12", "FED-AB12-in")
    _plain_user(app, "alice")
    _plain_user(app, "bob")
    adapter.set_viewers("FED-AB12-in", ["alice", "bob"])
    adapter.set_viewers("FED-AB12-in", ["bob"])
    assert ("FED-AB12-in", "OUT") not in _memberships(app, "alice")
    assert ("FED-AB12-in", "OUT") in _memberships(app, "bob")
    # the technical account keeps its IN
    assert ("FED-AB12-in", "IN") in _memberships(app, "fed_FED_AB12")


def test_list_users_hides_tech_accounts(app, tmp_path):
    adapter = OtsAdapter(app)
    adapter.ensure_tech_user("fed_FED_AB12", "FED-AB12-in")
    adapter.ensure_daemon_admin(tmp_path / "root")
    _plain_user(app, "alice")
    assert adapter.list_users() == ["alice"]


def test_daemon_admin_password_persisted(app, tmp_path):
    from opentakserver.extensions import db
    from opentakserver.models.user import User

    adapter = OtsAdapter(app)
    root = tmp_path / "root"
    login, password = adapter.ensure_daemon_admin(root)
    assert login == "fed_daemon"
    assert len(password) >= 40
    secret = root / "daemon-admin.secret"
    assert stat.S_IMODE(os.stat(secret).st_mode) == 0o600
    assert adapter.ensure_daemon_admin(root) == (login, password)
    user = db.session.execute(db.select(User).filter_by(username="fed_daemon")).scalar_one()
    assert [r.name for r in user.roles] == ["administrator"]
    assert user.verify_and_update_password(password)


def test_remove_tech_user_and_ca_pem(app):
    adapter = OtsAdapter(app)
    adapter.ensure_tech_user("fed_FED_AB12", "FED-AB12-in")
    adapter.remove_tech_user("fed_FED_AB12")
    adapter.remove_tech_user("fed_FED_AB12")  # idempotent
    from opentakserver.extensions import db
    from opentakserver.models.user import User

    assert db.session.execute(db.select(User).filter_by(username="fed_FED_AB12")).first() is None
    assert adapter.ots_ca_pem().startswith(b"-----BEGIN CERTIFICATE-----")
    assert not os.path.exists(os.path.join(app.config["OTS_CA_FOLDER"], "certs", "fed_FED_AB12"))


def test_list_missions(app):
    from opentakserver.extensions import db
    from opentakserver.models.Mission import Mission

    m = Mission()
    m.name = "alpha"
    db.session.add(m)
    locked = Mission()
    locked.name = "bravo"
    locked.password_protected = True
    db.session.add(locked)
    db.session.commit()
    assert OtsAdapter(app).list_missions() == [
        {"name": "alpha", "password_protected": False},
        {"name": "bravo", "password_protected": True},
    ]


def test_get_viewers_lists_out_members(app):
    _plain_user(app, "alice")
    _plain_user(app, "bob")
    adapter = OtsAdapter(app)
    assert adapter.get_viewers("FED-AB12-in") == []
    adapter.set_viewers("FED-AB12-in", ["bob", "alice"])
    assert adapter.get_viewers("FED-AB12-in") == ["alice", "bob"]


@pytest.mark.parametrize("content", ["", "  \n", "short-secret"])
def test_daemon_admin_secret_regenerated_when_empty_or_short(app, tmp_path, content):
    adapter = OtsAdapter(app)
    root = tmp_path / "root"
    root.mkdir()
    secret = root / "daemon-admin.secret"
    secret.write_text(content)
    _, password = adapter.ensure_daemon_admin(root)
    assert len(password) >= 32 and password != content.strip()
    assert secret.read_text() == password
    assert stat.S_IMODE(os.stat(secret).st_mode) == 0o600


def test_daemon_admin_role_reasserted(app, tmp_path):
    from opentakserver.extensions import db
    from opentakserver.models.user import User

    adapter = OtsAdapter(app)
    root = tmp_path / "root"
    adapter.ensure_daemon_admin(root)
    datastore = app.security.datastore
    user = db.session.execute(db.select(User).filter_by(username="fed_daemon")).scalar_one()
    datastore.remove_role_from_user(user, "administrator")
    datastore.add_role_to_user(user, "user")
    db.session.commit()
    adapter.ensure_daemon_admin(root)
    user = db.session.execute(db.select(User).filter_by(username="fed_daemon")).scalar_one()
    assert "administrator" in [r.name for r in user.roles]
