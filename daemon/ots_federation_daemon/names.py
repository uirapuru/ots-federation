"""Nazwy zasobow i tozsamosci federacji jednego srodowiska (spec, D2-D5)."""

from ots_federation_daemon.federations import GROUP_PATTERN

TECH_PREFIX = "fed_"
SINK_GROUP = "fed_sink"
ANON_GROUP = "__ANON__"


def _checked(group: str) -> str:
    if not GROUP_PATTERN.fullmatch(group):
        raise ValueError(f"zla nazwa grupy federacji: {group!r}")
    return group


def tech_username(group: str) -> str:
    # F10: OTS nie dopuszcza myslnika w nazwie uzytkownika.
    return TECH_PREFIX + _checked(group).replace("-", "_")


def outgoing_queue(group: str) -> str:
    return f"fed.{_checked(group)}"


def missions_queue(group: str) -> str:
    return f"fed.{_checked(group)}.missions"


def sidecar_configmap(env: str) -> str:
    return f"{env}-fed-sidecar"


def fed_ca_secret(env: str) -> str:
    return f"{env}-fed-ca"


def sidecar_tls_secret(env: str) -> str:
    return f"{env}-fed-sidecar-tls"


def users_secret(env: str) -> str:
    return f"{env}-fed-users"


def sidecar_common_name(env: str) -> str:
    return f"fed-{env}"


def server_id(env: str) -> str:
    # Server id in the hub: the "taklab-" prefix stays for compatibility with servers
    # federated by the earlier sidecar (docs/known-limitations.md).
    return f"taklab-{env}"
