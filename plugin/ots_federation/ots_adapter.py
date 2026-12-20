"""Accounts, groups and certificates through OpenTAK Server's own models.

OTS modules are imported inside methods so a missing OTS disables the plugin
instead of breaking the import of this package.
"""

import logging
import os
import secrets
from pathlib import Path

TECH_PREFIX = "fed_"
DAEMON_LOGIN = "fed_daemon"
DAEMON_SECRET_FILE = "daemon-admin.secret"
ANON_GROUP = "__ANON__"
MIN_SECRET_LENGTH = 32

logger = logging.getLogger(__name__)


class OtsAdapter:
    def __init__(self, app):
        self._app = app

    # -- reading -----------------------------------------------------------------

    def list_users(self) -> list[str]:
        from opentakserver.extensions import db
        from opentakserver.models.user import User

        names = db.session.execute(db.select(User.username)).scalars()
        return sorted(n for n in names if n and not n.startswith(TECH_PREFIX))

    def list_groups(self) -> list[str]:
        from opentakserver.extensions import db
        from opentakserver.models.Group import Group

        return sorted(db.session.execute(db.select(Group.name)).scalars())

    def list_missions(self) -> list[dict]:
        """Every mission, partner copies included: [{"name", "password_protected"}]."""
        from opentakserver.extensions import db
        from opentakserver.models.Mission import Mission

        rows = db.session.execute(db.select(Mission.name, Mission.password_protected)).all()
        return sorted(({"name": name, "password_protected": bool(protected)}
                       for name, protected in rows if name), key=lambda m: m["name"])

    def get_viewers(self, group: str) -> list[str]:
        """Accounts with an OUT membership in group (they see what arrives there)."""
        from opentakserver.extensions import db
        from opentakserver.models.Group import Group
        from opentakserver.models.GroupUser import GroupUser

        target = db.session.execute(db.select(Group).filter_by(name=group)).scalar_one_or_none()
        if target is None:
            return []
        rows = db.session.execute(
            db.select(GroupUser).filter_by(group_id=target.id, direction="OUT")
        ).scalars()
        return sorted(row.user.username for row in rows)

    def ots_ca_pem(self) -> bytes:
        return (Path(self._app.config["OTS_CA_FOLDER"]) / "ca.pem").read_bytes()

    # -- internals ---------------------------------------------------------------

    def _find_user(self, username):
        from opentakserver.extensions import db
        from opentakserver.models.user import User

        return db.session.execute(db.select(User).filter_by(username=username)).scalar_one_or_none()

    def _ensure_group(self, name):
        from opentakserver.extensions import db
        from opentakserver.models.Group import Group, GroupTypeEnum

        group = db.session.execute(db.select(Group).filter_by(name=name)).scalar_one_or_none()
        if group is None:
            group = Group()
            group.name = name
            group.type = GroupTypeEnum.SYSTEM
            db.session.add(group)
            db.session.flush()
        return group

    def _ensure_membership(self, user, group, direction):
        from opentakserver.extensions import db
        from opentakserver.models.GroupUser import GroupUser

        row = db.session.execute(
            db.select(GroupUser).filter_by(user_id=user.id, group_id=group.id, direction=direction)
        ).scalar_one_or_none()
        if row is None:
            db.session.add(
                GroupUser(user_id=user.id, group_id=group.id, direction=direction, enabled=True)
            )
        elif not row.enabled:
            row.enabled = True

    def _create_user(self, username, password, role):
        from flask_security import hash_password

        datastore = self._app.security.datastore
        user = datastore.create_user(
            username=username, password=hash_password(password), roles=[role]
        )
        return user

    # -- technical accounts ------------------------------------------------------

    def ensure_tech_user(self, username: str, incoming_group: str) -> tuple[bytes, bytes]:
        from flask import has_request_context
        from opentakserver.certificate_authority import CertificateAuthority
        from opentakserver.extensions import db

        user = self._find_user(username)
        if user is None:
            # Random password nobody ever sees: the account can only use its certificate.
            user = self._create_user(username, secrets.token_urlsafe(32), "user")
            db.session.flush()
        group = self._ensure_group(incoming_group)
        self._ensure_membership(user, group, "IN")
        # The account writes partner data into exactly one local group: drop any other.
        for membership in list(user.group_memberships):
            if membership.group_id != group.id:
                db.session.delete(membership)
        db.session.commit()

        cert_dir = Path(self._app.config["OTS_CA_FOLDER"]) / "certs" / username
        cert_file, key_file = cert_dir / f"{username}.pem", cert_dir / f"{username}.nopass.key"
        if not (cert_file.is_file() and key_file.is_file()):
            authority = CertificateAuthority(logger, self._app)
            if has_request_context():
                authority.issue_certificate(username)
            else:
                # generate_zip() reads request.url_root; the data package is not used here.
                with self._app.test_request_context("/"):
                    authority.issue_certificate(username)
        return cert_file.read_bytes(), key_file.read_bytes()

    def remove_tech_user(self, username: str) -> None:
        import shutil

        from opentakserver.extensions import db

        user = self._find_user(username)
        if user is not None:
            for membership in list(user.group_memberships):
                db.session.delete(membership)
            db.session.flush()
            self._app.security.datastore.delete_user(user)
            db.session.commit()
        shutil.rmtree(Path(self._app.config["OTS_CA_FOLDER"]) / "certs" / username, ignore_errors=True)

    def ensure_daemon_admin(self, root: Path) -> tuple[str, str]:
        from opentakserver.extensions import db

        root = Path(root)
        secret_file = root / DAEMON_SECRET_FILE
        password = secret_file.read_text().strip() if secret_file.is_file() else ""
        if len(password) < MIN_SECRET_LENGTH:
            # Missing, empty or truncated file: never log in with a weak or empty password.
            password = secrets.token_urlsafe(32)
            root.mkdir(parents=True, exist_ok=True)
            fd = os.open(secret_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as handle:
                handle.write(password)
            os.chmod(secret_file, 0o600)

        user = self._find_user(DAEMON_LOGIN)
        if user is None:
            self._create_user(DAEMON_LOGIN, password, "administrator")
        else:
            if not user.verify_and_update_password(password):
                from flask_security import hash_password

                user.password = hash_password(password)
            # The daemon reads missions through the Marti API as an administrator: someone may
            # have changed the role by hand.
            if not user.has_role("administrator"):
                self._app.security.datastore.add_role_to_user(user, "administrator")
        db.session.commit()
        return DAEMON_LOGIN, password

    # -- visibility --------------------------------------------------------------

    def set_viewers(self, group: str, usernames: list[str]) -> None:
        from opentakserver.extensions import db
        from opentakserver.models.GroupUser import GroupUser

        target = self._ensure_group(group)
        wanted = set(usernames)
        anon = None
        for name in sorted(wanted):
            user = self._find_user(name)
            if user is None:
                continue
            # A user without any membership sees __ANON__ implicitly; once it gets an
            # explicit membership that default disappears, so make __ANON__ explicit.
            had_none = not db.session.execute(
                db.select(GroupUser).filter_by(user_id=user.id)
            ).first()
            if had_none:
                anon = anon or self._ensure_group(ANON_GROUP)
                self._ensure_membership(user, anon, "IN")
                self._ensure_membership(user, anon, "OUT")
            self._ensure_membership(user, target, "OUT")

        rows = db.session.execute(
            db.select(GroupUser).filter_by(group_id=target.id, direction="OUT")
        ).scalars()
        for row in list(rows):
            if row.user.username not in wanted:
                db.session.delete(row)
        db.session.commit()
