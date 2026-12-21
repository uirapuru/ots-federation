"""Files the daemon polls (every 5 s): federations.json, tls/, users/. Each written atomically."""

import json
from pathlib import Path
from typing import Mapping

from .state import State, atomic_write, private_dir

FORMAT_VERSION = 2


def write_daemon_files(root: Path, state: State, *,
                       tech_identities: Mapping[str, tuple[bytes, bytes]],
                       ots_ca_pem: bytes,
                       client_identity: tuple[bytes, bytes] | None = None,
                       server_identity: tuple[bytes, bytes] | None = None) -> None:
    """tech_identities: group -> (cert pem, key pem). client_identity: client (chain, key) for tls/tls.*
    (hub and outbound direct links). server_identity: (chain, key) for tls/server.* (server role)."""
    daemon = Path(root) / "daemon"
    users, tls, partners = daemon / "users", daemon / "tls", daemon / "partners"
    entries = [{
        "group": f.group, "federation": f.id, "partner": f.partner,
        "scope": {"all": f.scope.all, "groups": list(f.scope.groups),
                  "missions": list(f.scope.missions)},
        "incoming_group": f.incoming_group, "partner_groups": list(f.partner_groups),
        "link": f.link,
        **({"direction": f.direction} if f.link == "direct" else {}),
        **({"partner_address": f.partner_address} if f.link == "direct" and f.direction == "outbound"
           and f.partner_address else {}),
        **({"partner_server_name": f.partner_server_name} if f.link == "direct"
           and f.direction == "outbound" and f.partner_server_name else {}),
    } for f in sorted(state.federations, key=lambda f: f.group)]
    for directory in (Path(root), daemon, tls, users, partners):
        private_dir(directory)
    # Identities first, list last: the daemon never sees a federation without its identity.
    atomic_write(users / "ca.pem", ots_ca_pem, 0o644)
    for group, (cert, key) in tech_identities.items():
        atomic_write(users / f"{group}.key", key)
        atomic_write(users / f"{group}.pem", cert, 0o644)
    direct = {f.group: f.partner_ca_pem for f in state.federations if f.link == "direct"}
    for group, pem in direct.items():
        atomic_write(partners / f"{group}.pem", pem.encode("utf-8"), 0o644)
    if server_identity is not None:
        atomic_write(tls / "server.key", server_identity[1])
        atomic_write(tls / "server.crt", server_identity[0], 0o644)
    if client_identity is not None:
        atomic_write(tls / "tls.key", client_identity[1])
        atomic_write(tls / "tls.crt", client_identity[0], 0o644)
    if state.hub is not None:
        atomic_write(tls / "hub-ca.pem", state.hub.ca_pem.encode("utf-8"), 0o644)
    atomic_write(daemon / "federations.json",
                 json.dumps({"version": FORMAT_VERSION, "federations": entries}, indent=2).encode("utf-8"),
                 0o644)
    # Retention: only after federations.json stopped referencing a group is its identity deleted.
    for path in sorted(users.glob("*.key")) + sorted(users.glob("*.pem")):
        if path.stem != "ca" and path.stem not in tech_identities:
            path.unlink(missing_ok=True)
    for path in sorted(partners.glob("*.pem")):
        if path.stem not in direct:
            path.unlink(missing_ok=True)
    if state.hub is None:
        (tls / "hub-ca.pem").unlink(missing_ok=True)
    if state.hub is None and not any(f.link == "direct" and f.direction == "outbound"
                                     for f in state.federations):
        # Neither hub nor outbound direct link: our client identity is no longer used.
        for name in ("tls.key", "tls.crt"):
            (tls / name).unlink(missing_ok=True)
    if not state.server_role.enabled or not state.server_name:
        # Off, or on but waiting for our server name (no name, no certificate).
        for name in ("server.key", "server.crt"):
            (tls / name).unlink(missing_ok=True)
