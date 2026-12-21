"""Server settings in three layers, per setting (server name, hub, server role):

1. defaults the plugin works out itself (server name from OTS_FQDN, server role on at 9001),
2. deployment environment variables (OTS_FEDERATION_SERVER_NAME, OTS_FEDERATION_HUB_*,
   OTS_FEDERATION_SERVER_ROLE, OTS_FEDERATION_SERVER_PORT),
3. changes saved on the screen or through the token API (state.json, State.saved).

A higher layer wins. "Restore defaults" drops layer 3; federations, the federation CA and the
issued certificates are state, not settings, and stay. Deployment variables are read once, when
the plugin starts; an invalid value is ignored and reported on the screen, never fatal.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

from cryptography import x509
from cryptography.hazmat.primitives import hashes

from .state import HubSettings, ServerRole, State

SOURCE_DEFAULT = "default"
SOURCE_ENVIRONMENT = "environment"
SOURCE_SAVED = "saved"

ENV_SERVER_NAME = "OTS_FEDERATION_SERVER_NAME"
ENV_HUB_ADDRESS = "OTS_FEDERATION_HUB_ADDRESS"
ENV_HUB_SERVER_NAME = "OTS_FEDERATION_HUB_SERVER_NAME"
ENV_HUB_CA_FILE = "OTS_FEDERATION_HUB_CA_FILE"
ENV_HUB_CA_PEM = "OTS_FEDERATION_HUB_CA_PEM"
ENV_SERVER_ROLE = "OTS_FEDERATION_SERVER_ROLE"
ENV_SERVER_PORT = "OTS_FEDERATION_SERVER_PORT"
FQDN = "OTS_FQDN"

DEFAULT_SERVER_PORT = 9001
SERVER_NAME_PATTERN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")
MAX_PEM = 16384
TRUE_WORDS = frozenset({"1", "true", "yes", "on"})
FALSE_WORDS = frozenset({"0", "false", "no", "off"})


@dataclass(frozen=True)
class Problem:
    """A settings problem shown on the screen: an i18n key and its values."""
    code: str
    variable: str = ""


@dataclass(frozen=True)
class Defaults:
    """Layers 1 and 2 merged: what the server uses when nothing is saved on the screen."""
    server_name: str = ""
    server_name_source: str = SOURCE_DEFAULT
    hub: HubSettings | None = None
    hub_source: str = SOURCE_DEFAULT
    server_role: ServerRole = field(default_factory=lambda: ServerRole(True, DEFAULT_SERVER_PORT))
    server_role_source: str = SOURCE_DEFAULT
    problems: tuple[Problem, ...] = ()


def valid_server_name(value: str) -> bool:
    return bool(SERVER_NAME_PATTERN.fullmatch(value))


def valid_hub_address(value: str) -> bool:
    """host:port with a port 1-65535 (same rule as the PUT /hub route)."""
    host, sep, port = value.rpartition(":")
    return bool(sep and host and port.isascii() and port.isdigit() and 0 < int(port) < 65536)


def pem_certificate(value: str) -> str | None:
    """One PEM certificate, normalised as the PUT /hub route stores it; None when not valid."""
    if not value.strip() or len(value) > MAX_PEM:
        return None
    pem = value.strip() + "\n"
    try:
        x509.load_pem_x509_certificate(pem.encode("utf-8"))
    except ValueError:
        return None
    return pem


def ca_digests(pem: str | bytes | None) -> frozenset[str]:
    """SHA-256 of every certificate of a bundle."""
    if not pem:
        return frozenset()
    data = pem.encode("utf-8") if isinstance(pem, str) else pem
    try:
        return frozenset(c.fingerprint(hashes.SHA256()).hex() for c in x509.load_pem_x509_certificates(data))
    except ValueError:
        return frozenset()


def _env(env: Mapping[str, str], name: str) -> str:
    return (env.get(name) or "").strip()


def _hub_from_env(env: Mapping[str, str], problems: list[Problem]) -> HubSettings | None:
    address, name = _env(env, ENV_HUB_ADDRESS), _env(env, ENV_HUB_SERVER_NAME)
    ca_file, ca_inline = _env(env, ENV_HUB_CA_FILE), _env(env, ENV_HUB_CA_PEM)
    if not any((address, name, ca_file, ca_inline)):
        return None
    if ca_file and ca_inline:
        problems.append(Problem("env_hub_ca_both"))
        return None
    if not address or not (ca_file or ca_inline):
        problems.append(Problem("env_hub_incomplete"))
        return None
    if not valid_hub_address(address):
        problems.append(Problem("env_invalid", ENV_HUB_ADDRESS))
        return None
    # Without a TLS name the hub is known by the host of its address.
    name = name or address.rpartition(":")[0]
    if not valid_server_name(name):
        problems.append(Problem("env_invalid", ENV_HUB_SERVER_NAME))
        return None
    if ca_file:
        try:
            text = Path(ca_file).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            problems.append(Problem("env_hub_ca_unreadable", ENV_HUB_CA_FILE))
            return None
        variable = ENV_HUB_CA_FILE
    else:
        text, variable = ca_inline, ENV_HUB_CA_PEM
    pem = pem_certificate(text)
    if pem is None:
        problems.append(Problem("env_invalid", variable))
        return None
    return HubSettings(address, name, pem)


def deployment_defaults(fqdn: str, env: Mapping[str, str]) -> Defaults:
    """Layer 1 (fqdn, the OTS_FQDN value) and layer 2 (env) merged."""
    problems: list[Problem] = []
    server_name, name_source = "", SOURCE_DEFAULT
    fqdn = (fqdn or "").strip()
    if fqdn:
        if valid_server_name(fqdn):
            server_name = fqdn
        else:
            problems.append(Problem("env_invalid", FQDN))
    configured = _env(env, ENV_SERVER_NAME)
    if configured:
        if valid_server_name(configured):
            server_name, name_source = configured, SOURCE_ENVIRONMENT
        else:
            problems.append(Problem("env_invalid", ENV_SERVER_NAME))

    hub = _hub_from_env(env, problems)

    enabled, port, role_source = True, DEFAULT_SERVER_PORT, SOURCE_DEFAULT
    switch = _env(env, ENV_SERVER_ROLE).lower()
    if switch in TRUE_WORDS or switch in FALSE_WORDS:
        enabled, role_source = switch in TRUE_WORDS, SOURCE_ENVIRONMENT
    elif switch:
        problems.append(Problem("env_invalid", ENV_SERVER_ROLE))
    port_text = _env(env, ENV_SERVER_PORT)
    if port_text:
        if port_text.isascii() and port_text.isdigit() and 1 <= int(port_text) <= 65535:
            port, role_source = int(port_text), SOURCE_ENVIRONMENT
        else:
            problems.append(Problem("env_invalid", ENV_SERVER_PORT))
    return Defaults(server_name, name_source, hub, SOURCE_ENVIRONMENT if hub else SOURCE_DEFAULT,
                    ServerRole(enabled, port), role_source, tuple(problems))


def resolve(state: State, defaults: Defaults) -> None:
    """Fill the effective server name, hub and server role of state (and their sources) from
    its saved layer over the defaults. A hub whose CA is pinned as the partner CA of a direct
    federation is left out and reported: trusting it for the hub would let that partner act as
    the hub (and the daemon maps inbound partners by CA)."""
    saved = state.saved
    problems = list(defaults.problems)
    if saved.server_name is not None:
        state.server_name, name_source = saved.server_name, SOURCE_SAVED
    else:
        state.server_name, name_source = defaults.server_name, defaults.server_name_source
    if saved.hub_saved:
        hub, hub_source = saved.hub, SOURCE_SAVED
    else:
        hub, hub_source = defaults.hub, defaults.hub_source
    if hub is not None and hub_conflicts(state, hub.ca_pem):
        problems.append(Problem("hub_ca_conflict"))
        hub = None
    state.hub = hub
    if saved.server_role is not None:
        state.server_role, role_source = ServerRole(saved.server_role.enabled, saved.server_role.port), SOURCE_SAVED
    else:
        state.server_role = ServerRole(defaults.server_role.enabled, defaults.server_role.port)
        role_source = defaults.server_role_source
    state.sources = {"server_name": name_source, "hub": hub_source, "server_role": role_source}
    state.problems = problems


def hub_conflicts(state: State, hub_ca_pem: str) -> bool:
    """The hub CA shares a certificate with a CA pinned for a direct federation."""
    digests = ca_digests(hub_ca_pem)
    return bool(digests) and any(f.link == "direct" and digests & ca_digests(f.partner_ca_pem)
                                 for f in state.federations)
