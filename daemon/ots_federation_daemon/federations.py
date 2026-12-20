"""Federation list the plugin writes for the daemon: daemon/federations.json (format version 2; version 1 is still read).

Module free of cryptography dependencies. The plugin keeps its own copy of the name rules
(ots_federation.web), because it must not import the daemon.
"""

import ipaddress
import json
import re
import secrets
import unicodedata
from dataclasses import dataclass, field
from typing import Iterable

# Same expression as the federation group names the hub policy accepts.
GROUP_PATTERN = re.compile(r"^FED-[0-9A-HJKMNP-TV-Z]{4}$")
# Same as the hub PARTNER_GROUP_PATTERN.
PARTNER_GROUP_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
# Local OTS group and mission names: a dot or "#*" would break the RabbitMQ topic key.
LOCAL_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
# Mission names are only compared, never used as a routing key: ATAK names keep spaces and letters.
MAX_MISSION_NAME = 128
FEDERATIONS_KEY = "federations.json"
# Pinned partner CA bundles of direct federations: <config_dir>/partners/<group>.pem
PARTNERS_DIR = "partners"
FORMAT_VERSION = 2
SUPPORTED_VERSIONS = (1, 2)
LINKS = ("hub", "direct")
DIRECTIONS = ("outbound", "inbound")
# RFC 1123 host name: dot-separated labels of letters, digits and inner hyphens.
HOSTNAME_PATTERN = re.compile(
    r"^(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$")


class InvalidFederations(ValueError):
    pass


@dataclass(frozen=True)
class Scope:
    all: bool = False
    groups: tuple[str, ...] = ()
    missions: tuple[str, ...] = ()

    @property
    def empty(self) -> bool:
        return not self.all and not self.groups and not self.missions


@dataclass(frozen=True)
class FederationEntry:
    group: str
    federation: str
    partner: str
    scope: Scope = field(default_factory=Scope)
    incoming_group: str = ""
    partner_groups: tuple[str, ...] = ()
    link: str = "hub"
    direction: str = ""
    partner_address: str = ""
    partner_server_name: str = ""


def parse_address(value: str) -> tuple[str, int]:
    """Split "host:port" (IPv6 as "[addr]:port") into (host, port); raises InvalidFederations."""
    def bad() -> InvalidFederations:
        return InvalidFederations(f"bad address (expected host:port): {value!r}")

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


def _bad(item) -> InvalidFederations:
    return InvalidFederations(f"bad entry in {FEDERATIONS_KEY}: {item!r}")


def _names(item, value, pattern=LOCAL_NAME_PATTERN) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(
            isinstance(v, str) and pattern.fullmatch(v) for v in value):
        raise _bad(item)
    return tuple(value)


def valid_mission_name(value) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= MAX_MISSION_NAME
            and not any(unicodedata.category(c) == "Cc" for c in value))


def _missions(item, value) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(valid_mission_name(v) for v in value):
        raise _bad(item)
    return tuple(value)


def _parse_scope(item, raw) -> Scope:
    if raw is None:
        return Scope()
    if not isinstance(raw, dict):
        raise _bad(item)
    all_ = raw.get("all", False)
    if not isinstance(all_, bool):
        raise _bad(item)
    return Scope(all_, _names(item, raw.get("groups")), _missions(item, raw.get("missions")))


def _parse_link(item) -> tuple[str, str, str, str]:
    link = item.get("link", "hub")
    direction = item.get("direction", "")
    address = item.get("partner_address", "")
    server_name = item.get("partner_server_name", "")
    if link not in LINKS or not all(isinstance(v, str) for v in (direction, address, server_name)):
        raise _bad(item)
    if link == "hub":
        if direction or address or server_name:
            raise _bad(item)
        return link, "", "", ""
    if direction not in DIRECTIONS:
        raise _bad(item)
    if direction == "inbound":
        if address or server_name:
            raise _bad(item)
        return link, direction, "", ""
    parse_address(address)
    if server_name and not HOSTNAME_PATTERN.fullmatch(server_name):
        raise _bad(item)
    return link, direction, address, server_name


def parse_federations(text: str) -> list[FederationEntry]:
    try:
        data = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise InvalidFederations(f"{FEDERATIONS_KEY} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise InvalidFederations(f"{FEDERATIONS_KEY} must be an object")
    version = data.get("version")
    if isinstance(version, bool) or version not in SUPPORTED_VERSIONS:
        raise InvalidFederations(f"unsupported {FEDERATIONS_KEY} version: {version!r}")
    items = data.get("federations")
    if not isinstance(items, list):
        raise InvalidFederations(f"{FEDERATIONS_KEY}: federations must be a list")
    entries: list[FederationEntry] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict) or not all(
                isinstance(item.get(k), str) for k in ("group", "federation", "partner")):
            raise _bad(item)
        group = item["group"]
        if not GROUP_PATTERN.fullmatch(group):
            raise InvalidFederations(f"bad federation group name: {group!r}")
        if group in seen:
            raise InvalidFederations(f"group {group} appears twice")
        seen.add(group)
        incoming = item.get("incoming_group", "")
        if not isinstance(incoming, str) or (incoming and not LOCAL_NAME_PATTERN.fullmatch(incoming)):
            raise _bad(item)
        partner_groups = item.get("partner_groups")
        if partner_groups is None:
            partner_groups = []
        if not isinstance(partner_groups, list) or not all(
                isinstance(g, str) and PARTNER_GROUP_PATTERN.fullmatch(g)
                and not GROUP_PATTERN.fullmatch(g) for g in partner_groups):
            raise _bad(item)
        link, direction, address, server_name = _parse_link(item)
        entries.append(FederationEntry(group, item["federation"], item["partner"],
                                       _parse_scope(item, item.get("scope")), incoming,
                                       tuple(partner_groups), link, direction, address,
                                       server_name))
    aliases = [g for e in entries for g in e.partner_groups]
    if len(set(aliases)) != len(aliases):
        raise InvalidFederations("partner group assigned to two federation groups")
    return entries


def dump_federations(entries: Iterable[FederationEntry]) -> str:
    out = []
    for e in sorted(entries, key=lambda entry: entry.group):
        out.append({
            "group": e.group, "federation": e.federation, "partner": e.partner,
            "scope": {"all": e.scope.all, "groups": list(e.scope.groups),
                      "missions": list(e.scope.missions)},
            "incoming_group": e.incoming_group,
            "partner_groups": list(e.partner_groups),
            "link": e.link,
            **({"direction": e.direction} if e.link == "direct" else {}),
            **({"partner_address": e.partner_address} if e.partner_address else {}),
            **({"partner_server_name": e.partner_server_name} if e.partner_server_name else {}),
        })
    return json.dumps({"version": FORMAT_VERSION, "federations": out}, indent=2)


def new_group_name(taken: set[str], *, choice=secrets.choice) -> str:
    for _ in range(1000):
        name = "FED-" + "".join(choice(CROCKFORD) for _ in range(4))
        if name not in taken:
            return name
    raise RuntimeError("could not draw a free federation group name")
