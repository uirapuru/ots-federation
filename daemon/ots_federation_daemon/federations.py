"""Federation list the plugin writes for the daemon: daemon/federations.json (format version 1).

Module free of cryptography dependencies. The plugin keeps its own copy of the name rules
(ots_federation.web), because it must not import the daemon.
"""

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
FORMAT_VERSION = 1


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


def parse_federations(text: str) -> list[FederationEntry]:
    try:
        data = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise InvalidFederations(f"{FEDERATIONS_KEY} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise InvalidFederations(f"{FEDERATIONS_KEY} must be an object")
    version = data.get("version")
    if isinstance(version, bool) or version != FORMAT_VERSION:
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
        entries.append(FederationEntry(group, item["federation"], item["partner"],
                                       _parse_scope(item, item.get("scope")), incoming,
                                       tuple(partner_groups)))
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
        })
    return json.dumps({"version": FORMAT_VERSION, "federations": out}, indent=2)


def new_group_name(taken: set[str], *, choice=secrets.choice) -> str:
    for _ in range(1000):
        name = "FED-" + "".join(choice(CROCKFORD) for _ in range(4))
        if name not in taken:
            return name
    raise RuntimeError("could not draw a free federation group name")
