"""The "Federation" plugin as OpenTAK Server loads it (entry point group opentakserver.plugin).

OTS 1.8.3 loads plugins inside the single web process (opentakserver.app.main, then
socketio.run under gevent); nothing forks after activate(), so the daemon supervisor starts
right here. A flock in Supervisor keeps one daemon even if a deployment runs several workers.
"""

import atexit
import os
from pathlib import Path

import gevent.lock

from flask import jsonify
from flask_security import current_user, roles_required
from opentakserver.extensions import logger
from opentakserver.plugins.Plugin import Plugin

from .ots_adapter import OtsAdapter
from .settings import deployment_defaults
from .supervisor import DaemonConfig, Supervisor, daemon_environment
from . import api_token
from .web import BASE, DISTRO, DaemonClient, create_blueprint, role_port

VERSION = "0.3.0"
BLUEPRINT_NAME = "ots_federation"
ROOT_NAME = "federation"
# Longest wait for the daemon lock when stopping (atexit must not hang at interpreter shutdown).
STOP_LOCK_TIMEOUT = 5


def default_server_name(app, env=None) -> str:
    """OTS_FQDN from the OTS configuration, else from the process environment: OTS 1.8.3 and
    1.8.4 have no OTS_FQDN in DefaultConfig and create_app does not copy the environment into
    app.config, so in a container the variable usually arrives only as an environment variable.
    "_" (the nginx catch-all of the OTS images) means not set. A container hostname is never a
    good certificate name: without OTS_FQDN the name stays empty and the admin sets it."""
    env = os.environ if env is None else env
    for value in (app.config.get("OTS_FQDN"), env.get("OTS_FQDN")):
        fqdn = str(value or "").strip()
        if fqdn and fqdn != "_":
            return fqdn
    return ""


class FederationPlugin(Plugin):
    def __init__(self):
        super().__init__()
        self.name = "Federation"
        self.distro = DISTRO
        self.routes = [BASE + "/ui"]
        self.blueprint = None
        self._app = None
        self._root = None
        self._adapter = None
        self._config = None
        self._supervisor = None
        self._atexit = False
        # Flask cannot unregister a blueprint: a disabled plugin answers 404 (before_request).
        self._enabled = False
        # Start, stop and restart one at a time. They yield (database, waiting for the old
        # daemon to exit), and two quick identity changes used to interleave: both saw no
        # supervisor, both created one, the first was overwritten and never stopped.
        # A gevent lock: owned per greenlet, and waiting yields instead of blocking the server.
        self._daemon_lock = gevent.lock.RLock()

    def load_metadata(self) -> dict:
        # The OTS plugin page (OpenTAKServer-UI, pages/Plugin.tsx) calls about.project_url.forEach;
        # without project_url the page script fails and stays blank.
        self.metadata = {
            "name": self.name, "distro": self.distro, "author": "Grzegorz Kaszuba", "version": VERSION,
            "author_email": "", "license": "GPL-3.0-or-later", "project_url": [],
            "summary": "Federation of OpenTAK Server instances",
            "description": "Federation with partner TAK servers: what goes out (nothing, everything, "
                           "groups or Data Sync missions), which local group receives the partner, "
                           "diagnostics and a backup of the federation CA. Open the plugin UI tab.",
        }
        return self.metadata

    def get_info(self) -> dict:
        info = dict(self.load_metadata())
        info["routes"] = self.routes
        return info

    # -- lifecycle -------------------------------------------------------------------

    def activate(self, app, enabled: bool) -> None:
        self._app = app
        self._enabled = False
        if not enabled:
            self._stop_daemon()
            logger.info("Federation plugin disabled, routes answer 404.")
            return
        try:
            self._activate(app)
        except Exception as error:  # noqa: BLE001 - a plugin failure must not take OTS down
            logger.error("Federation plugin failed to start: %s: %s", type(error).__name__, error)

    def _activate(self, app) -> None:
        if BLUEPRINT_NAME in app.blueprints:
            self._enabled = True
            self._start_daemon()
            logger.info("Federation plugin enabled again.")
            return
        if getattr(app, "_got_first_request", False):
            logger.warning("Federation plugin enabled after OTS start: restart OTS to use it.")
            return
        self._root = Path(app.config["OTS_DATA_FOLDER"]) / ROOT_NAME
        self._adapter = OtsAdapter(app)
        self._config = DaemonConfig.from_env(os.environ, self._root)
        # Layers 1 and 2 of the server settings, read once: deployment variables change only
        # with a restart anyway.
        defaults = deployment_defaults(default_server_name(app), os.environ)
        blueprint = create_blueprint(
            root=self._root, adapter=self._adapter, admin_guard=roles_required("administrator"),
            current_username=lambda: getattr(current_user, "username", None),
            defaults=lambda: defaults,
            daemon=DaemonClient(self._config.diag_url, self._config.metrics_url),
            status=self.daemon_status, on_identity_change=lambda state: self._restart_daemon(),
            token_source=api_token.token_source(os.environ), actor_prefix=api_token.actor_prefix(os.environ))

        @blueprint.before_request
        def refuse_when_disabled():
            if not self._enabled:
                response = jsonify({"error": "not_found"})
                response.status_code = 404
                return response
            return None

        self.blueprint = blueprint
        self._enabled = True
        # The first sync of a fresh install sets everything up: the federation CA (partner data
        # can be downloaded at once), the server certificate when the role is on and our name
        # is known, and the daemon files.
        try:
            with app.app_context():
                blueprint.service.sync()
        except Exception as error:  # noqa: BLE001 - the screen shows the problem
            logger.error("Federation plugin could not prepare daemon files: %s: %s",
                         type(error).__name__, error)
        self._start_daemon()
        logger.info("Federation plugin ready, screen at %s/ui.", BASE)

    # -- daemon ----------------------------------------------------------------------

    def _start_daemon(self) -> None:
        with self._daemon_lock:
            self._start_daemon_locked()

    def _start_daemon_locked(self) -> None:
        if self._supervisor is not None or self.blueprint is None:
            return
        try:
            with self._app.app_context():
                admin = self._adapter.ensure_daemon_admin(self._root)
                state = self.blueprint.service.load()
        except Exception as error:  # noqa: BLE001
            logger.error("Federation daemon not started: %s: %s", type(error).__name__, error)
            return
        env = daemon_environment(self._app.config, os.environ, self._root, state.server_name, state.hub, admin,
                                 role_port(state))
        self._supervisor = Supervisor(self._root, self._config, env)
        self._supervisor.start()
        if not self._atexit:
            atexit.register(self._stop_daemon)
            self._atexit = True

    def _stop_daemon(self) -> None:
        locked = self._daemon_lock.acquire(timeout=STOP_LOCK_TIMEOUT)
        if not locked:
            logger.warning("Federation daemon lock still held after %ss; stopping the daemon without it",
                           STOP_LOCK_TIMEOUT)
        try:
            supervisor, self._supervisor = self._supervisor, None
            if supervisor is not None:
                supervisor.stop()
        finally:
            if locked:
                self._daemon_lock.release()

    def _restart_daemon(self) -> None:
        """Hub and our name reach the daemon through its environment: restart it. The state
        is read after the stop, so the last of several quick changes wins."""
        with self._daemon_lock:
            self._stop_daemon()
            self._start_daemon()

    def daemon_status(self) -> dict | None:
        return self._supervisor.status() if self._supervisor is not None else None

    def stop(self) -> None:
        self._enabled = False
        self._stop_daemon()
        logger.info("Federation plugin stopped.")
