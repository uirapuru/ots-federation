"""Routes of the Federation screen under /api/plugins/ots-federation/.

Every route requires the OTS administrator role (admin_guard); every change also needs the CSRF
token of the screen. Routes registered with token=True also accept the optional token API
(api_token.py). Each change follows one path (FederationService.change): CA check, state
mutation, save, hub identity, technical accounts, daemon files. The daemon polls those files, so
scope and incoming changes need no restart.
"""

from __future__ import annotations

import datetime
import io
import ipaddress
import json
import logging
import re
import secrets
import tarfile
import unicodedata
import threading
import urllib.error
import urllib.parse
import urllib.request
from functools import wraps
from pathlib import Path
from typing import Callable

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.serialization import Encoding
from cryptography.x509.oid import NameOID
from flask import Blueprint, Response, jsonify, render_template, request
from markupsafe import Markup

from . import api_token
from .daemon_files import write_daemon_files
from .i18n import MESSAGES, pick_language, text
from .pki import CaMissing, ensure_federation_ca, fingerprint, issue_hub_identity, issue_server_identity
from . import settings as layers
from .settings import SERVER_NAME_PATTERN, Defaults, ca_digests, hub_ca_bundle, hub_conflicts, normalize_server_name
from .state import Federation, HubSettings, Saved, Scope, ServerRole, State, StateError, StateStore

logger = logging.getLogger(__name__)

DISTRO = "ots-federation"
BASE = f"/api/plugins/{DISTRO}"
CSRF_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

# Same expressions as ots_federation_daemon.federations (the plugin must not import the daemon).
GROUP_PATTERN = re.compile(r"^FED-[0-9A-HJKMNP-TV-Z]{4}$")
PARTNER_GROUP_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
LOCAL_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
MAX_MISSION_NAME = 128  # same rule as ots_federation_daemon.federations.valid_mission_name
TECH_PREFIX = "fed_"
# Same as ots_federation_daemon.federations.HOSTNAME_PATTERN (RFC 1123 host name).
HOSTNAME_PATTERN = re.compile(
    r"^(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$")
LINKS = ("hub", "direct")
DIRECTIONS = ("outbound", "inbound")
INCOMING_PREFIX = "partner-"
MAX_PARTNER = 64
MAX_PEM = 16384
MAX_PEM_BUNDLE = 65536  # root plus intermediates of a direct partner
IDENTITY_RENEW_DAYS = 30
DIAG_TIMEOUT = 4
PROBE_TIMEOUT = 8
# The backup holds what cannot be rebuilt: the plugin state and the federation CA. Daemon files,
# technical certificates and the daemon password are written again from them.
BACKUP_INCLUDE = ("state.json", "ca")
ANON_GROUP = "__ANON__"

try:
    from flask_wtf.csrf import ValidationError as CsrfValidationError
    from flask_wtf.csrf import generate_csrf, validate_csrf

    _FLASK_WTF = True
except ImportError:  # pragma: no cover - OTS always ships flask_wtf
    _FLASK_WTF = False


class Rejected(Exception):
    """A request the plugin refuses: HTTP status and an i18n message key."""

    def __init__(self, status: int, code: str, **values) -> None:
        super().__init__(code)
        self.status, self.code, self.values = status, code, values


class DaemonUnavailable(Exception):
    def __init__(self, code: str = "daemon_unreachable") -> None:
        super().__init__(code)
        self.code = code


# -- validation ------------------------------------------------------------------

def tech_user_for(group: str) -> str:
    return "fed_" + group.replace("-", "_")


def new_group_name(taken: set[str], *, choice=secrets.choice) -> str:
    for _ in range(1000):
        name = "FED-" + "".join(choice(CROCKFORD) for _ in range(4))
        if name not in taken:
            return name
    raise RuntimeError("could not draw a free federation group name")


def default_incoming_group(partner: str, group: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "-", partner).strip("-")[:64 - len(INCOMING_PREFIX)]
    return INCOMING_PREFIX + (cleaned or group.lower())


def _pem(value, code: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_PEM:
        raise Rejected(422, code)
    pem = value.strip() + "\n"
    try:
        x509.load_pem_x509_certificate(pem.encode("utf-8"))
    except ValueError:
        raise Rejected(422, code) from None
    return pem


def _ca_bundle(value) -> str:
    """Partner CA bundle of a direct federation: one or more certificates, each a CA. Stored
    re-encoded, so text around the PEM blocks never reaches the daemon."""
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_PEM_BUNDLE:
        raise Rejected(422, "bad_partner_ca")
    try:
        certificates = x509.load_pem_x509_certificates(value.strip().encode("utf-8"))
    except ValueError:
        raise Rejected(422, "bad_partner_ca") from None
    for certificate in certificates:
        try:
            constraints = certificate.extensions.get_extension_for_class(x509.BasicConstraints).value
        except (x509.ExtensionNotFound, ValueError):
            raise Rejected(422, "bad_partner_ca") from None
        if not constraints.ca:
            raise Rejected(422, "bad_partner_ca")
    return "".join(c.public_bytes(Encoding.PEM).decode("ascii") for c in certificates)


def _ca_digests(pem: str | bytes | None) -> frozenset[str]:
    """SHA-256 of every certificate of a bundle. The daemon maps an inbound partner to exactly
    one federation by its bundle, so two bundles sharing any certificate cannot coexist."""
    return ca_digests(pem)


def parse_address(value) -> tuple[str, int]:
    """Copy of ots_federation_daemon.federations.parse_address: "host:port", IPv6 as
    "[addr]:port", port 1-65535, RFC 1123 host name or IP literal. Raises Rejected(bad_address)."""
    def bad() -> Rejected:
        return Rejected(422, "bad_address")

    if not isinstance(value, str):
        raise bad()
    if value.startswith("["):
        host, sep, rest = value[1:].partition("]")
        if not sep or not rest.startswith(":"):
            raise bad()
        port_text = rest[1:]
        try:
            if ipaddress.ip_address(host).version != 6:
                raise bad()
        except ValueError:
            raise bad() from None
    else:
        host, sep, port_text = value.rpartition(":")
        if not sep or ":" in host:
            raise bad()
        if not HOSTNAME_PATTERN.fullmatch(host):
            raise bad()
    if not (port_text.isascii() and port_text.isdigit()) or not 1 <= int(port_text) <= 65535:
        raise bad()
    return host, int(port_text)


def _partner_server_name(value) -> str:
    if value in (None, ""):
        return ""
    if not isinstance(value, str) or not HOSTNAME_PATTERN.fullmatch(value.strip()):
        raise Rejected(422, "bad_partner_server_name")
    return value.strip()


def _port(value) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 65535:
        raise Rejected(422, "bad_port")
    return value


def _names(value, pattern, code: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(v, str) and pattern.fullmatch(v) for v in value):
        raise Rejected(422, code)
    return tuple(dict.fromkeys(value))


def _mission_names(value) -> tuple[str, ...]:
    """Missions are only compared: any 1-128 characters without control characters."""
    if value is None:
        return ()
    if not isinstance(value, list) or not all(
            isinstance(v, str) and 0 < len(v) <= MAX_MISSION_NAME
            and not any(unicodedata.category(c) == "Cc" for c in v) for v in value):
        raise Rejected(422, "bad_scope")
    return tuple(dict.fromkeys(value))


def _partner_groups(value) -> tuple[str, ...]:
    names = _names(value, PARTNER_GROUP_PATTERN, "bad_partner_groups")
    if any(GROUP_PATTERN.fullmatch(n) for n in names):
        raise Rejected(422, "bad_partner_groups")
    return names


def _viewers(value) -> list[str] | None:
    if value is None:
        return None
    # Technical accounts (fed_*, fed_daemon) never become viewers of partner data.
    if not isinstance(value, list) or not all(
            isinstance(v, str) and v and not v.startswith(TECH_PREFIX) for v in value):
        raise Rejected(422, "bad_viewers")
    return list(dict.fromkeys(value))


def _incoming(value) -> str:
    if not isinstance(value, str) or not LOCAL_NAME_PATTERN.fullmatch(value):
        raise Rejected(422, "bad_incoming_group")
    return value


def _hub_address(value) -> str:
    if not isinstance(value, str):
        raise Rejected(422, "bad_hub_address")
    host, sep, port = value.strip().rpartition(":")
    if not sep or not host or not port.isdigit() or not 0 < int(port) < 65536:
        raise Rejected(422, "bad_hub_address")
    return value.strip()


def _scope_dict(scope: Scope) -> dict:
    return {"all": scope.all, "groups": list(scope.groups), "missions": list(scope.missions)}


def _cn(pem: bytes) -> str | None:
    names = x509.load_pem_x509_certificate(pem).subject.get_attributes_for_oid(NameOID.COMMON_NAME)
    return names[0].value if names else None


def _safe_fingerprint(pem: str) -> str | None:
    try:
        return fingerprint(pem.encode("utf-8"))
    except ValueError:
        return None


# -- daemon diagnostics -------------------------------------------------------------

_SAMPLE_RE = re.compile(r'^(fed_sidecar_[a-z_]+)(?:\{([^}]*)\})?\s+(\S+)$')
_LABEL_RE = re.compile(r'(\w+)="((?:[^"\\]|\\.)*)"')


def parse_metrics(body: str) -> dict:
    """Daemon counters from Prometheus text, grouped by federation group."""
    groups: dict[str, dict] = {}
    hub_connected = None

    def entry(name: str) -> dict:
        return groups.setdefault(name, {"in": {}, "out": {}, "dropped": {}, "lastIn": None,
                                        "lastOut": None, "ready": None, "queueDepth": None})

    for line in body.splitlines():
        match = _SAMPLE_RE.match(line.strip())
        if not match:
            continue
        name, raw_labels, raw_value = match.groups()
        try:
            value = float(raw_value)
        except ValueError:
            continue
        labels = dict(_LABEL_RE.findall(raw_labels or ""))
        group = labels.get("group")
        if name == "fed_sidecar_hub_connected":
            hub_connected = value >= 1
        elif name == "fed_sidecar_messages_total" and group:
            if labels.get("direction") in ("in", "out"):
                entry(group)[labels["direction"]][labels.get("kind", "other")] = int(value)
        elif name == "fed_sidecar_dropped_total" and group:
            entry(group)["dropped"][labels.get("reason", "?")] = int(value)
        elif name == "fed_sidecar_last_message_timestamp_seconds" and group:
            entry(group)["lastIn" if labels.get("direction") == "in" else "lastOut"] = value
        elif name == "fed_sidecar_group_ready" and group:
            entry(group)["ready"] = value >= 1
        elif name == "fed_sidecar_outgoing_queue_depth" and group:
            entry(group)["queueDepth"] = int(value)
    return {"hubConnected": hub_connected, "groups": groups}


class DaemonClient:
    """HTTP client of the daemon's loopback diagnostics (stdlib only: no new dependency in OTS)."""

    def __init__(self, diag_url: str, metrics_url: str, *, opener=urllib.request.urlopen) -> None:
        self._diag = diag_url.rstrip("/")
        self._metrics = metrics_url
        self._open = opener

    def _call(self, url: str, *, method: str = "GET", timeout: float = DIAG_TIMEOUT) -> bytes:
        req = urllib.request.Request(url, method=method, data=b"" if method == "POST" else None)
        try:
            with self._open(req, timeout=timeout) as response:
                return response.read()
        except urllib.error.HTTPError as error:
            raise DaemonUnavailable("probe_busy" if error.code == 429 else "daemon_unreachable") from None
        except (OSError, ValueError):
            raise DaemonUnavailable() from None

    def _json(self, url: str, **kwargs) -> dict:
        try:
            return json.loads(self._call(url, **kwargs))
        except ValueError:
            raise DaemonUnavailable() from None

    def status(self) -> dict:
        return self._json(self._diag + "/status")

    def counters(self) -> dict:
        return parse_metrics(self._call(self._metrics).decode("utf-8", "replace"))

    def drops(self, limit: int) -> dict:
        return self._json(self._diag + "/drops?" + urllib.parse.urlencode({"limit": limit}))

    def probe(self, group: str | None = None) -> dict:
        query = "" if group is None else "?" + urllib.parse.urlencode({"group": group})
        return self._json(self._diag + "/probe" + query, method="POST", timeout=PROBE_TIMEOUT)


# -- core ------------------------------------------------------------------------------

def role_port(state: State) -> int:
    """Port the daemon's server role listens on; 0 = off. The role cannot run without our
    server name (its certificate carries the name), so an enabled role without one is off."""
    return state.server_role.port if state.server_role.enabled and state.server_name else 0


def identity_key(state: State) -> tuple:
    """What the daemon reads from its environment: a change means a restart."""
    hub = (state.hub.address, state.hub.server_name) if state.hub else None
    return state.server_name, hub, role_port(state)


class FederationService:
    """The single path of every change; the screen and (later) the remote API share it."""

    def __init__(self, root: Path, adapter, *, default_server_name: Callable[[], str] | None = None,
                 defaults: Callable[[], Defaults] | None = None,
                 now=lambda: datetime.datetime.now(datetime.timezone.utc)) -> None:
        """defaults: layers 1 and 2 of the server settings (settings.deployment_defaults);
        without it only the server name comes from default_server_name, the rest is built in."""
        self.root = Path(root)
        self.store = StateStore(self.root)
        self.adapter = adapter
        if defaults is None:
            name = default_server_name or (lambda: "")
            defaults = lambda: Defaults(server_name=name())  # noqa: E731
        self._defaults = defaults
        self._now = now
        self._lock = threading.RLock()
        self._reported: set = set()

    def load(self) -> State:
        state = self.store.load()
        self._resolve(state)
        return state

    def _resolve(self, state: State) -> None:
        layers.resolve(state, self._defaults())
        for problem in state.problems:
            if problem not in self._reported:  # once per problem, not on every request
                self._reported.add(problem)
                logger.error("Federation settings: %s %s", problem.code, problem.variable)

    def change(self, mutate: Callable[[State], object]):
        """Load, check the CA, mutate, save, apply. Returns what mutate returned."""
        with self._lock:
            state = self.load()
            # CA first, with the federations that exist before the change: a missing CA stops
            # the change before anything is saved, and the first federation finds its CA ready.
            ca = ensure_federation_ca(self.root, has_federations=bool(state.federations))
            result = mutate(state)
            self._resolve(state)
            self.store.save(state)
            try:
                self._apply(state, ca)
            except Exception as error:  # noqa: BLE001 - saved; the next change applies it again
                logger.exception("Federation change saved but not applied")
                raise Rejected(500, "apply_failed", detail=type(error).__name__) from error
            return result

    def sync(self) -> None:
        """Rewrite daemon files from the saved state (plugin start, restored backup)."""
        self.change(lambda state: None)

    def _identity(self, state: State, ca: tuple[bytes, bytes], needed: bool, name: str, issue):
        """Reuse tls/<name>.crt+key while it matches CA, server_name and has time left; else issue."""
        if not needed or not state.server_name:
            return None
        tls = self.root / "daemon" / "tls"
        try:
            chain, key = (tls / f"{name}.crt").read_bytes(), (tls / f"{name}.key").read_bytes()
            cert = x509.load_pem_x509_certificate(chain)
            expires = getattr(cert, "not_valid_after_utc", None) or cert.not_valid_after.replace(
                tzinfo=datetime.timezone.utc)  # cryptography < 42
            fresh = expires - self._now() > datetime.timedelta(days=IDENTITY_RENEW_DAYS)
            if chain.endswith(ca[0]) and _cn(chain) == state.server_name and fresh:
                return chain, key
        except (OSError, ValueError):
            pass
        return issue(ca[0], ca[1], state.server_name)

    def _apply(self, state: State, ca: tuple[bytes, bytes]) -> None:
        identities = {f.group: self.adapter.ensure_tech_user(f.tech_user, f.incoming_group)
                      for f in state.federations}
        client_needed = state.hub is not None or any(
            f.link == "direct" and f.direction == "outbound" for f in state.federations)
        write_daemon_files(
            self.root, state, tech_identities=identities, ots_ca_pem=self.adapter.ots_ca_pem(),
            client_identity=self._identity(state, ca, client_needed, "tls", issue_hub_identity),
            server_identity=self._identity(state, ca, state.server_role.enabled, "server",
                                           issue_server_identity))

    # -- operations ----------------------------------------------------------------------

    def _check_incoming(self, state: State, name: str) -> None:
        """Partner data may only land in a group of its own: a new one or another federation's."""
        if name == ANON_GROUP:
            raise Rejected(422, "incoming_group_anon")
        if name in {f.incoming_group for f in state.federations}:
            return
        if name in self.adapter.list_groups():
            raise Rejected(422, "incoming_group_exists", group=name)

    def _set_viewers(self, group: str, viewers: list[str]) -> None:
        try:
            self.adapter.set_viewers(group, viewers)
        except Exception as error:  # noqa: BLE001 - the federation is saved; report, not crash
            logger.exception("Federation viewers of %s not set", group)
            raise Rejected(500, "apply_failed", detail=type(error).__name__) from error

    def find(self, state: State, group: str) -> Federation:
        for federation in state.federations:
            if federation.group == group:
                return federation
        raise Rejected(404, "federation_not_found")

    def _direct_fields(self, body: dict, direction: str, current: Federation | None = None) -> dict:
        """Validated link fields of a direct federation; on update only the fields in body."""
        fields: dict = {}
        if current is None or "partner_address" in body:
            address = body.get("partner_address")
            if direction == "inbound":
                if address not in (None, ""):
                    raise Rejected(422, "bad_address")
                fields["partner_address"] = ""
            else:
                parse_address(address)
                fields["partner_address"] = address
        if current is None or "partner_server_name" in body:
            name = _partner_server_name(body.get("partner_server_name"))
            if name and direction == "inbound":
                raise Rejected(422, "bad_partner_server_name")
            fields["partner_server_name"] = name
        # An empty CA on update keeps the pinned one.
        if current is None or body.get("partner_ca_pem") not in (None, ""):
            fields["partner_ca_pem"] = _ca_bundle(body.get("partner_ca_pem"))
        if "partner_groups" in body:
            fields["partner_groups"] = _partner_groups(body.get("partner_groups"))
        return fields

    def _check_direct(self, state: State, federation: Federation) -> None:
        """Rules of a direct federation against the rest of the state (inside change())."""
        if federation.direction == "outbound" and not state.server_name:
            # The partner knows us by the name in our client certificate.
            raise Rejected(422, "server_name_required")
        if federation.direction == "inbound" and not state.server_role.enabled:
            raise Rejected(422, "server_role_disabled")
        if federation.direction == "inbound" and not state.server_name:
            # The server role presents a certificate with our name: without it nobody connects.
            raise Rejected(422, "server_name_required")
        digests = _ca_digests(federation.partner_ca_pem)
        ours = _ca_digests(state.hub.ca_pem if state.hub is not None else None)
        try:
            ours |= _ca_digests((self.root / "ca" / "ca.pem").read_bytes())
        except OSError:
            pass
        if digests & ours:
            # Trusting our own CA or the hub CA would let anyone holding one of their certificates in.
            raise Rejected(409, "partner_ca_own")
        if any(f.link == "direct" and f.group != federation.group
               and digests & _ca_digests(f.partner_ca_pem) for f in state.federations):
            raise Rejected(409, "partner_ca_taken")
        FederationService._check_partner_groups(state, federation)

    def create(self, body: dict, author: str) -> Federation:
        partner = body.get("partner")
        if not isinstance(partner, str) or not partner.strip() or len(partner.strip()) > MAX_PARTNER:
            raise Rejected(422, "bad_partner")
        partner = partner.strip()
        link = body.get("link") or "hub"
        if link not in LINKS:
            raise Rejected(422, "bad_link")
        direct: dict = {}
        if link == "direct":
            direction = body.get("direction")
            if direction not in DIRECTIONS:
                raise Rejected(422, "bad_direction")
            direct = {"direction": direction, **self._direct_fields(body, direction)}
            partner_ca = direct.pop("partner_ca_pem")
        else:
            partner_ca = _pem(body.get("partner_ca_pem"), "bad_partner_ca")
            if "partner_groups" in body:
                direct["partner_groups"] = _partner_groups(body.get("partner_groups"))
        incoming = body.get("incoming_group")
        incoming = _incoming(incoming) if incoming not in (None, "") else None
        viewers = _viewers(body.get("viewers"))
        # Joining a federation the partner created: both sides must use its FED group.
        wanted = body.get("group")
        if wanted not in (None, "") and not (isinstance(wanted, str) and GROUP_PATTERN.fullmatch(wanted)):
            raise Rejected(422, "bad_group")

        def mutate(state: State) -> Federation:
            taken = {f.group for f in state.federations}
            if wanted and wanted in taken:
                raise Rejected(422, "group_taken")
            group = wanted or new_group_name(taken)
            incoming_group = incoming or default_incoming_group(partner, group)
            self._check_incoming(state, incoming_group)
            federation = Federation(
                id=group.lower(), group=group, partner=partner, partner_ca_pem=partner_ca,
                scope=Scope(), incoming_group=incoming_group,
                tech_user=tech_user_for(group), created_by=author,
                created_at=self._now().isoformat(timespec="seconds"), link=link, **direct)
            if link == "direct":
                self._check_direct(state, federation)
            elif federation.partner_groups:
                self._check_partner_groups(state, federation)
            state.federations.append(federation)
            return federation

        federation = self.change(mutate)
        if viewers is not None:
            self._set_viewers(federation.incoming_group, viewers)
        logger.info("Federation %s with %s (%s %s) created by %s", federation.group, partner, link,
                    federation.direction or "-", author)
        return federation

    @staticmethod
    def _check_partner_groups(state: State, federation: Federation) -> None:
        taken = {g for f in state.federations if f.group != federation.group for g in f.partner_groups}
        if taken & set(federation.partner_groups):
            raise Rejected(422, "partner_group_taken")

    def set_link(self, group: str, body: dict, author: str) -> Federation:
        def mutate(state: State) -> Federation:
            federation = self.find(state, group)
            if federation.link != "direct":
                raise Rejected(422, "not_direct")
            for name, value in self._direct_fields(body, federation.direction, federation).items():
                setattr(federation, name, value)
            self._check_direct(state, federation)
            return federation

        federation = self.change(mutate)
        logger.info("Federation %s link changed by %s: %s", group, author, federation.partner_address or "inbound")
        return federation

    def set_server_role(self, body: dict, author: str) -> tuple[ServerRole, bool]:
        """Returns the role and whether the daemon must restart (its port is environment)."""
        enabled = body.get("enabled")
        if not isinstance(enabled, bool):
            raise Rejected(422, "bad_server_role")
        port = _port(body["port"]) if "port" in body else None

        def mutate(state: State) -> tuple[ServerRole, bool]:
            before = role_port(state)
            role = ServerRole(enabled, state.server_role.port if port is None else port)
            if enabled and not state.server_name:
                raise Rejected(422, "server_name_required")
            if not enabled and any(f.link == "direct" and f.direction == "inbound" for f in state.federations):
                raise Rejected(409, "inbound_federations_exist")
            state.saved.server_role = role
            self._resolve(state)
            return role, before != role_port(state)

        role, restart = self.change(mutate)
        logger.info("Federation server role set by %s: %s", author,
                    f"port {role.port}" if role.enabled else "off")
        return role, restart

    def set_scope(self, group: str, body: dict, author: str) -> Federation:
        all_ = body.get("all", False)
        if not isinstance(all_, bool):
            raise Rejected(422, "bad_scope")
        if all_ and body.get("confirm_all") is not True:
            raise Rejected(422, "confirm_all_required")
        scope = Scope(all_, _names(body.get("groups"), LOCAL_NAME_PATTERN, "bad_scope"),
                      _mission_names(body.get("missions")))

        def mutate(state: State) -> Federation:
            federation = self.find(state, group)
            federation.scope = scope
            return federation

        federation = self.change(mutate)
        logger.info("Federation %s scope set by %s: %s", group, author, _scope_dict(scope))
        return federation

    def set_incoming(self, group: str, body: dict, author: str) -> Federation:
        incoming = body.get("incoming_group")
        incoming = _incoming(incoming) if incoming is not None else None
        viewers = _viewers(body.get("viewers"))
        partner_groups = _partner_groups(body.get("partner_groups")) if "partner_groups" in body else None

        def mutate(state: State) -> Federation:
            federation = self.find(state, group)
            if partner_groups is not None:
                taken = {g for f in state.federations if f.group != group for g in f.partner_groups}
                if taken & set(partner_groups):
                    raise Rejected(422, "partner_group_taken")
                federation.partner_groups = partner_groups
            if incoming is not None:
                self._check_incoming(state, incoming)
                federation.incoming_group = incoming
            return federation

        federation = self.change(mutate)
        if viewers is not None:
            self._set_viewers(federation.incoming_group, viewers)
        logger.info("Federation %s incoming side changed by %s", group, author)
        return federation

    def delete(self, group: str, author: str) -> None:
        def mutate(state: State) -> Federation:
            federation = self.find(state, group)
            state.federations.remove(federation)
            return federation

        removed: list[Federation] = []

        def mutate_and_remember(state: State) -> Federation:
            federation = mutate(state)
            removed.append(federation)
            return federation

        try:
            self.change(mutate_and_remember)
        finally:
            # Even when applying failed after the entry left the state, the technical account
            # must not keep a valid certificate.
            if removed:
                self.adapter.remove_tech_user(removed[0].tech_user)
        federation = removed[0]
        logger.info("Federation %s with %s removed by %s", group, federation.partner, author)

    def set_hub(self, body: dict, author: str) -> HubSettings | None:
        if not any(body.get(k) for k in ("address", "server_name", "ca_pem")):
            hub = None
        else:
            server_name = body.get("server_name")
            server_name = normalize_server_name(server_name) if isinstance(server_name, str) else None
            if server_name is None or not SERVER_NAME_PATTERN.fullmatch(server_name):
                raise Rejected(422, "bad_hub_server_name")
            address = _hub_address(body.get("address"))
            # An empty CA keeps the one already set, so the address can change without re-pasting it.
            ca_pem = None
            if body.get("ca_pem"):
                ca_pem = hub_ca_bundle(body.get("ca_pem"))
                if ca_pem is None:
                    raise Rejected(422, "bad_hub_ca")
            hub = HubSettings(address, server_name.strip(), ca_pem or "")

        def mutate(state: State) -> None:
            nonlocal hub
            if hub is not None and not state.server_name:
                # The hub knows us by the name in our certificate: it must be chosen first.
                raise Rejected(422, "server_name_required")
            if hub is not None and not hub.ca_pem:
                if state.hub is None:
                    raise Rejected(422, "bad_hub_ca")
                hub = HubSettings(hub.address, hub.server_name, state.hub.ca_pem)
            if hub is not None and hub_conflicts(state, hub.ca_pem):
                # Same rule as partner_ca_own, from the other side: a partner's CA is not the hub.
                raise Rejected(409, "hub_ca_taken")
            state.saved.hub, state.saved.hub_saved = hub, True
            self._resolve(state)

        self.change(mutate)
        logger.info("Federation hub set by %s: %s", author, hub.address if hub else "none")
        return hub

    def set_server_name(self, body: dict, author: str) -> str:
        name = body.get("name")
        name = normalize_server_name(name) if isinstance(name, str) else None
        if name is None or not SERVER_NAME_PATTERN.fullmatch(name):
            raise Rejected(422, "bad_server_name")

        def mutate(state: State) -> None:
            state.saved.server_name = name
            self._resolve(state)

        self.change(mutate)
        logger.info("Federation server name set to %s by %s", name, author)
        return name

    def restore_defaults(self, author: str) -> tuple[State, bool]:
        """Drop the saved server settings (layer 3). Federations, the federation CA and the
        issued certificates stay. Returns the new state and whether the daemon must restart."""

        def mutate(state: State) -> tuple[State, bool]:
            before = identity_key(state)
            state.saved = Saved()
            self._resolve(state)
            if not state.server_role.enabled and any(
                    f.link == "direct" and f.direction == "inbound" for f in state.federations):
                raise Rejected(409, "inbound_federations_exist")
            if not state.server_name and (state.hub is not None or state.federations):
                raise Rejected(409, "restore_needs_server_name")
            return state, before != identity_key(state)

        state, restart = self.change(mutate)
        logger.info("Federation server settings restored to defaults by %s", author)
        return state, restart

    # -- reading -----------------------------------------------------------------------

    def ca_pem(self) -> bytes:
        with self._lock:
            state = self.store.load()
            return ensure_federation_ca(self.root, has_federations=bool(state.federations))[0]

    def backup(self) -> bytes:
        buffer = io.BytesIO()
        with self._lock, tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            for name in BACKUP_INCLUDE:
                path = self.root / name
                if path.exists():
                    archive.add(str(path), arcname=f"federation/{name}")
        return buffer.getvalue()


# -- blueprint ---------------------------------------------------------------------------

def _language() -> str:
    return pick_language(request.accept_languages)


def _error(status: int, code: str, **values):
    response = jsonify({"error": code, "message": text(_language(), code, **values)})
    response.status_code = status
    return response


def _script_json(value) -> Markup:
    """JSON for a <script> block that keeps Polish letters readable (tojson escapes them)."""
    raw = json.dumps(value, ensure_ascii=False)
    for char, escaped in (("<", "\\u003c"), (">", "\\u003e"), ("&", "\\u0026"), ("'", "\\u0027")):
        raw = raw.replace(char, escaped)
    return Markup(raw)


def _csrf_guard(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        # A request that passed the API token check carries no session, so no CSRF risk.
        if request.method in CSRF_METHODS and api_token.token_actor() is None:
            if not _FLASK_WTF:
                return _error(400, "csrf")
            try:
                validate_csrf(request.headers.get("X-CSRFToken", ""))
            except CsrfValidationError:
                logger.warning("Federation: %s %s refused without a valid CSRF token", request.method, request.path)
                return _error(400, "csrf")
        return view(*args, **kwargs)

    return wrapped


def _handled(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        try:
            return view(*args, **kwargs)
        except Rejected as error:
            return _error(error.status, error.code, **error.values)
        except CaMissing as error:
            logger.error("Federation CA problem: %s", error)
            return _error(409, "ca_missing")
        except StateError as error:
            logger.error("Federation state problem: %s", error)
            return _error(500, "state_error")
        except DaemonUnavailable as error:
            return _error(503 if error.code == "daemon_unreachable" else 429, error.code)

    return wrapped


def _federation_dict(federation: Federation, viewers: list[str] | None = None,
                     link_status: dict | None = None) -> dict:
    viewers = [v for v in viewers or [] if not v.startswith(TECH_PREFIX)]
    return {
        "link": federation.link, "direction": federation.direction,
        "partner_address": federation.partner_address,
        "partner_server_name": federation.partner_server_name, "link_status": link_status,
        "id": federation.id, "group": federation.group, "partner": federation.partner,
        "partner_ca_fingerprint": _safe_fingerprint(federation.partner_ca_pem),
        "scope": _scope_dict(federation.scope), "incoming_group": federation.incoming_group,
        "partner_groups": list(federation.partner_groups), "viewers": viewers or [],
        "tech_user": federation.tech_user, "created_by": federation.created_by,
        "created_at": federation.created_at,
    }


def _settings_dict(state: State, language: str) -> dict:
    """Where each server setting comes from, what is saved, what is wrong (for /state)."""
    return {"server_role_active": role_port(state) != 0, "sources": dict(state.sources),
            # What "restore defaults" would set: the screen warns before our name changes.
            "default_server_name": state.default_server_name,
            "saved_settings": state.saved.keys(),
            "settings_problems": [{"code": p.code, "variable": p.variable,
                                   "message": text(language, p.code, variable=p.variable)}
                                  for p in state.problems]}


def create_blueprint(*, root: Path, adapter, admin_guard, current_username: Callable[[], str | None],
                     daemon, status: Callable[[], dict | None],
                     on_identity_change: Callable[[State], None],
                     default_server_name: Callable[[], str] | None = None,
                     defaults: Callable[[], Defaults] | None = None,
                     token_source: Callable[[], str | None] | None = None,
                     actor_prefix: str = api_token.DEFAULT_ACTOR_PREFIX) -> Blueprint:
    """daemon: DaemonClient-like; status: supervisor status; on_identity_change: hub, our name or
    the server role port changed (the daemon reads those from its environment, so it must restart);
    defaults: layers 1 and 2 of the server settings (default_server_name alone: name only);
    token_source: api_token.token_source(), None keeps the routes session-only."""
    blueprint = Blueprint("ots_federation", __name__, template_folder="templates")
    service = FederationService(root, adapter, default_server_name=default_server_name, defaults=defaults)
    blueprint.service = service  # for the plugin (start-up sync)

    token_guard = api_token.guard(admin_guard, token_source, _error)

    def author() -> str:
        actor = api_token.token_actor()
        if actor is not None:
            return f"{actor_prefix}:{actor}"
        return "ots:" + (current_username() or "administrator")

    def route(rule: str, methods=("GET",), token: bool = False):
        """token: the route also accepts the token API (never for secrets or the screen)."""
        def register(view):
            guarded = (token_guard if token else admin_guard)(_csrf_guard(_handled(view)))
            blueprint.add_url_rule(BASE + rule, view.__name__, guarded, methods=list(methods))
            return view
        return register

    def body() -> dict:
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            raise Rejected(400, "bad_request")
        return data

    @route("/ui")
    def ui():
        language = _language()
        return render_template("federation.html", lang=language, t=MESSAGES[language], base=BASE,
                               t_json=_script_json(MESSAGES[language]),
                               csrf_value=generate_csrf() if _FLASK_WTF else None)

    @route("/config")
    def config():
        # The OTS plugin page reads this route; without it it asks for an OTS restart.
        return jsonify({})

    @route("/state", token=True)
    def state():
        result: dict = {"server_name": None, "hub": None, "server_role": None, "federations": [],
                        "server_role_active": False, "sources": None, "saved_settings": [],
                        "settings_problems": [], "ca_fingerprint": None,
                        "ca_error": None, "state_error": None, "daemon": status(),
                        "users": adapter.list_users(), "groups": adapter.list_groups(),
                        "missions": adapter.list_missions()}
        try:
            current = service.load()
        except StateError as error:
            logger.error("Federation state problem: %s", error)
            result["state_error"] = text(_language(), "state_error")
            return jsonify(result)
        result["server_name"] = current.server_name
        if current.hub:
            result["hub"] = {"address": current.hub.address, "server_name": current.hub.server_name,
                             "ca_fingerprint": _safe_fingerprint(current.hub.ca_pem)}
        result["server_role"] = {"enabled": current.server_role.enabled, "port": current.server_role.port}
        result.update(_settings_dict(current, _language()))
        links: dict = {}
        if current.federations:
            try:
                daemon_status = daemon.status()
            except DaemonUnavailable:
                daemon_status = None
            links = daemon_status.get("links") if isinstance(daemon_status, dict) else None
            if not isinstance(links, dict):
                links = {}
        result["federations"] = [_federation_dict(f, adapter.get_viewers(f.incoming_group), links.get(f.group))
                                 for f in current.federations]
        try:
            result["ca_fingerprint"] = fingerprint(service.ca_pem())
        except CaMissing as error:
            logger.error("Federation CA problem: %s", error)
            result["ca_error"] = text(_language(), "ca_missing")
        return jsonify(result)

    @route("/server", methods=("PUT",), token=True)
    def server():
        name = service.set_server_name(body(), author())
        on_identity_change(service.load())
        return jsonify({"server_name": name})

    @route("/hub", methods=("PUT",), token=True)
    def hub():
        settings = service.set_hub(body(), author())
        on_identity_change(service.load())
        return jsonify({"hub": None if settings is None else {
            "address": settings.address, "server_name": settings.server_name,
            "ca_fingerprint": _safe_fingerprint(settings.ca_pem)}})

    @route("/federations", methods=("POST",), token=True)
    def create():
        federation = service.create(body(), author())
        response = jsonify({"federation": _federation_dict(
            federation, adapter.get_viewers(federation.incoming_group))})
        response.status_code = 201
        return response

    @route("/federations/<group>/scope", methods=("PUT",), token=True)
    def scope(group: str):
        federation = service.set_scope(group, body(), author())
        return jsonify({"federation": _federation_dict(federation, adapter.get_viewers(federation.incoming_group))})

    @route("/federations/<group>/incoming", methods=("PUT",), token=True)
    def incoming(group: str):
        federation = service.set_incoming(group, body(), author())
        return jsonify({"federation": _federation_dict(federation, adapter.get_viewers(federation.incoming_group))})

    @route("/federations/<group>/link", methods=("PUT",), token=True)
    def link(group: str):
        federation = service.set_link(group, body(), author())
        return jsonify({"federation": _federation_dict(federation, adapter.get_viewers(federation.incoming_group))})

    @route("/server-role", methods=("PUT",), token=True)
    def server_role():
        role, restart = service.set_server_role(body(), author())
        if restart:
            on_identity_change(service.load())
        return jsonify({"server_role": {"enabled": role.enabled, "port": role.port}})

    @route("/restore-defaults", methods=("POST",), token=True)
    def restore_defaults():
        current, restart = service.restore_defaults(author())
        if restart:
            on_identity_change(current)
        hub = None if current.hub is None else {
            "address": current.hub.address, "server_name": current.hub.server_name,
            "ca_fingerprint": _safe_fingerprint(current.hub.ca_pem)}
        return jsonify({"server_name": current.server_name, "hub": hub,
                        "server_role": {"enabled": current.server_role.enabled, "port": current.server_role.port},
                        **_settings_dict(current, _language())})

    @route("/connection", token=True)
    def connection():
        """What the partner's administrator needs to point their server at ours."""
        current = service.load()
        ca = service.ca_pem()
        return jsonify({"server_name": current.server_name, "port": current.server_role.port,
                        "enabled": current.server_role.enabled, "active": role_port(current) != 0,
                        "ca_pem": ca.decode("ascii"),
                        "ca_fingerprint": fingerprint(ca)})

    @route("/federations/<group>", methods=("DELETE",), token=True)
    def delete(group: str):
        before = identity_key(service.load())
        service.delete(group, author())
        after = service.load()
        if identity_key(after) != before:
            # A hub from deployment variables left out for clashing with this partner's CA is back.
            on_identity_change(after)
        return jsonify({"deleted": group})

    @route("/diag")
    def diag():
        return jsonify({"status": daemon.status(), "counters": daemon.counters(), "daemon": status()})

    @route("/drops")
    def drops():
        try:
            limit = max(1, min(int(request.args.get("limit", "50")), 200))
        except ValueError:
            limit = 50
        return jsonify(daemon.drops(limit))

    @route("/probe", methods=("POST",))
    def probe():
        data = request.get_json(silent=True)
        group = data.get("group") if isinstance(data, dict) else None
        if group is None:
            return jsonify(daemon.probe())
        if not isinstance(group, str) or not GROUP_PATTERN.fullmatch(group):
            raise Rejected(422, "bad_group")
        return jsonify(daemon.probe(group))

    @route("/backup")
    def backup():
        stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d-%H%M%S")
        return Response(service.backup(), mimetype="application/gzip", headers={
            "Content-Disposition": f'attachment; filename="ots-federation-backup-{stamp}.tar.gz"'})

    @route("/export-ca", token=True)
    def export_ca():
        return Response(service.ca_pem(), mimetype="application/x-pem-file", headers={
            "Content-Disposition": 'attachment; filename="ots-federation-ca.pem"'})

    return blueprint

