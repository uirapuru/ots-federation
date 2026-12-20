"""Files the daemon polls (every 5 s): federations.json, tls/, users/. Each written atomically."""

import json
from pathlib import Path
from typing import Mapping

from .state import State, atomic_write, private_dir

FORMAT_VERSION = 1


def write_daemon_files(root: Path, state: State, *,
                       tech_identities: Mapping[str, tuple[bytes, bytes]],
                       ots_ca_pem: bytes,
                       hub_identity: tuple[bytes, bytes] | None = None) -> None:
    """tech_identities: group -> (cert pem, key pem). hub_identity: (chain, key) for tls/."""
    daemon = Path(root) / "daemon"
    users, tls = daemon / "users", daemon / "tls"
    entries = [{
        "group": f.group, "federation": f.id, "partner": f.partner,
        "scope": {"all": f.scope.all, "groups": list(f.scope.groups),
                  "missions": list(f.scope.missions)},
        "incoming_group": f.incoming_group, "partner_groups": list(f.partner_groups),
    } for f in sorted(state.federations, key=lambda f: f.group)]
    for directory in (Path(root), daemon, tls, users):
        private_dir(directory)
    # Identities first, list last: the daemon never sees a federation without its identity.
    atomic_write(users / "ca.pem", ots_ca_pem, 0o644)
    for group, (cert, key) in tech_identities.items():
        atomic_write(users / f"{group}.key", key)
        atomic_write(users / f"{group}.pem", cert, 0o644)
    if hub_identity is not None:
        atomic_write(tls / "tls.key", hub_identity[1])
        atomic_write(tls / "tls.crt", hub_identity[0], 0o644)
    if state.hub is not None:
        atomic_write(tls / "hub-ca.pem", state.hub.ca_pem.encode("utf-8"), 0o644)
    atomic_write(daemon / "federations.json",
                 json.dumps({"version": FORMAT_VERSION, "federations": entries}, indent=2).encode("utf-8"),
                 0o644)
    # Retention: only after federations.json stopped referencing a group is its identity deleted.
    for path in sorted(users.glob("*.key")) + sorted(users.glob("*.pem")):
        if path.stem != "ca" and path.stem not in tech_identities:
            path.unlink(missing_ok=True)
    if state.hub is None:
        # No hub configured: its CA and our client identity are no longer usable.
        for name in ("hub-ca.pem", "tls.key", "tls.crt"):
            (tls / name).unlink(missing_ok=True)
