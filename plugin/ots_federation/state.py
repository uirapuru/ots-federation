"""Plugin state: <root>/state.json (written atomically, mode 0600).

Version 2 keeps only the server settings saved on the screen (layer 3, see settings.py) and the
federations. Version 1 files are read as before: the values they hold become saved settings.
"""

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path

STATE_VERSION = 2
READABLE_VERSIONS = (1, 2)
V1_COPY = "state.v1.json"  # version 1 file kept once, before the first version 2 write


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
class Saved:
    """Server settings saved on the screen or through the token API (layer 3). None (and
    hub_saved False) means "not saved": the default applies. hub_saved with hub None means the
    administrator removed the hub on purpose, even when a deployment variable sets one."""
    server_name: str | None = None
    hub: HubSettings | None = None
    hub_saved: bool = False
    server_role: ServerRole | None = None

    def keys(self) -> list[str]:
        return [name for name, present in (("server_name", self.server_name is not None),
                                           ("hub", self.hub_saved),
                                           ("server_role", self.server_role is not None)) if present]


@dataclass
class State:
    """server_name, hub and server_role are the values in force. StateStore.load() fills them
    from the saved layer only; FederationService.load() resolves them over the defaults
    (settings.resolve), which also sets sources and problems."""
    server_name: str = ""
    hub: HubSettings | None = None
    federations: list[Federation] = field(default_factory=list)
    server_role: ServerRole = field(default_factory=ServerRole)
    saved: Saved = field(default_factory=Saved)
    sources: dict = field(default_factory=dict, compare=False)
    problems: list = field(default_factory=list, compare=False)
    default_server_name: str = field(default="", compare=False)  # layers 1 and 2 only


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
        self.v1_copy = self.root / V1_COPY

    def load(self) -> State:
        try:
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return State()
        except OSError as exc:
            raise StateError(f"cannot read {self.path}: {exc}") from exc
        try:
            raw = json.loads(text)
            if not isinstance(raw, dict) or raw.get("version") not in READABLE_VERSIONS:
                raise ValueError("unsupported state version")
            saved = _saved_v1(raw) if raw["version"] == 1 else _saved_v2(raw.get("settings") or {})
            return State(
                server_name=saved.server_name or "", hub=saved.hub,
                server_role=saved.server_role or ServerRole(), saved=saved,
                federations=[_federation_from(f) for f in raw.get("federations", [])])
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise StateError(f"{self.path} is corrupted: {exc}") from exc

    def save(self, state: State) -> None:
        """Writes the saved layer (state.saved) and the federations, never the defaults."""
        saved = state.saved
        settings: dict = {}
        if saved.server_name is not None:
            settings["server_name"] = saved.server_name
        if saved.hub_saved:
            settings["hub"] = asdict(saved.hub) if saved.hub else None
        if saved.server_role is not None:
            settings["server_role"] = asdict(saved.server_role)
        data = {"version": STATE_VERSION, "settings": settings,
                "federations": [asdict(f) for f in state.federations]}
        private_dir(self.root)
        self._keep_v1()
        atomic_write(self.path, json.dumps(data, indent=2).encode("utf-8"))

    def _keep_v1(self) -> None:
        """Before version 2 replaces a version 1 file, copy it once to state.v1.json (0600):
        plugin 0.2 reads only version 1, so going back needs that copy."""
        if self.v1_copy.exists():
            return
        try:
            old = self.path.read_bytes()
            version = json.loads(old).get("version")
        except (OSError, ValueError, AttributeError):
            return
        if version == 1:
            atomic_write(self.v1_copy, old, 0o600)


def _role(raw: dict) -> ServerRole:
    port = int(raw.get("port", 9001))
    if not 1 <= port <= 65535:
        raise ValueError(f"server role port out of range: {port}")
    return ServerRole(bool(raw.get("enabled", False)), port)


def _hub(raw) -> HubSettings | None:
    return HubSettings(raw["address"], raw["server_name"], raw["ca_pem"]) if raw else None


def _saved_v1(raw: dict) -> Saved:
    """Version 1 had no layers: what it holds stays in force as saved settings. Its server role
    was always written (off unless turned on), so it stays saved too and the role does not
    switch on by itself after an upgrade. An empty name and a missing hub were "not set"."""
    return Saved(server_name=raw.get("server_name") or None, hub=_hub(raw.get("hub")),
                 hub_saved=raw.get("hub") is not None, server_role=_role(raw.get("server_role") or {}))


def _saved_v2(raw: dict) -> Saved:
    if not isinstance(raw, dict):
        raise ValueError("settings is not an object")
    name = raw.get("server_name")
    if name is not None and not isinstance(name, str):
        raise ValueError("server_name is not a string")
    return Saved(server_name=name, hub=_hub(raw.get("hub")), hub_saved="hub" in raw,
                 server_role=_role(raw["server_role"]) if "server_role" in raw else None)
