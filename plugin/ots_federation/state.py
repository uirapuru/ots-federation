"""Plugin state: <root>/state.json (written atomically, mode 0600)."""

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path

STATE_VERSION = 1


class StateError(Exception):
    """state.json exists but cannot be read; the file is never overwritten."""


@dataclass(frozen=True)
class Scope:
    # Copy of ots_federation_daemon.federations.Scope: the plugin must not depend on the daemon extra.
    all: bool = False
    groups: tuple[str, ...] = ()
    missions: tuple[str, ...] = ()


@dataclass
class Federation:
    id: str
    group: str
    partner: str
    partner_ca_pem: str
    scope: Scope = field(default_factory=Scope)
    incoming_group: str = ""
    partner_groups: tuple[str, ...] = ()
    tech_user: str = ""
    created_by: str = ""
    created_at: str = ""
    link: str = "hub"  # "hub" | "direct"
    direction: str = ""  # direct only: "outbound" | "inbound"
    partner_address: str = ""  # direct outbound: "host:port", IPv6 as "[addr]:port"
    partner_server_name: str = ""  # direct outbound, optional


@dataclass
class HubSettings:
    address: str
    server_name: str
    ca_pem: str


@dataclass
class ServerRole:
    enabled: bool = False
    port: int = 9001


@dataclass
class State:
    server_name: str = ""
    hub: HubSettings | None = None
    federations: list[Federation] = field(default_factory=list)
    server_role: ServerRole = field(default_factory=ServerRole)


def private_dir(path: Path) -> None:
    """Create path (and missing parents) and force mode 0700 on path itself."""
    Path(path).mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path, 0o700)


def atomic_write(path: Path, data: bytes, mode: int = 0o600) -> None:
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def _federation_from(raw: dict) -> Federation:
    scope = raw.get("scope") or {}
    return Federation(
        id=raw["id"], group=raw["group"], partner=raw["partner"],
        partner_ca_pem=raw["partner_ca_pem"],
        scope=Scope(bool(scope.get("all", False)), tuple(scope.get("groups", ())),
                    tuple(scope.get("missions", ()))),
        incoming_group=raw.get("incoming_group", ""),
        partner_groups=tuple(raw.get("partner_groups", ())),
        tech_user=raw.get("tech_user", ""), link=raw.get("link", "hub"),
        direction=raw.get("direction", ""), partner_address=raw.get("partner_address", ""),
        partner_server_name=raw.get("partner_server_name", ""), created_by=raw.get("created_by", ""),
        created_at=raw.get("created_at", ""))


class StateStore:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.path = self.root / "state.json"

    def load(self) -> State:
        try:
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return State()
        except OSError as exc:
            raise StateError(f"cannot read {self.path}: {exc}") from exc
        try:
            raw = json.loads(text)
            if not isinstance(raw, dict) or raw.get("version") != STATE_VERSION:
                raise ValueError("unsupported state version")
            hub = raw.get("hub")
            role = raw.get("server_role") or {}
            port = int(role.get("port", 9001))
            if not 1 <= port <= 65535:
                raise ValueError(f"server role port out of range: {port}")
            return State(
                server_role=ServerRole(bool(role.get("enabled", False)), port),
                server_name=raw.get("server_name", ""),
                hub=HubSettings(hub["address"], hub["server_name"], hub["ca_pem"]) if hub else None,
                federations=[_federation_from(f) for f in raw.get("federations", [])])
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise StateError(f"{self.path} is corrupted: {exc}") from exc

    def save(self, state: State) -> None:
        data = {"version": STATE_VERSION, "server_name": state.server_name,
                "hub": asdict(state.hub) if state.hub else None,
                "server_role": asdict(state.server_role),
                "federations": [asdict(f) for f in state.federations]}
        private_dir(self.root)
        atomic_write(self.path, json.dumps(data, indent=2).encode("utf-8"))
