"""Odczyt konfiguracji sidecara z zamontowanych wolumenow.

/config/federations.json - lista grup (ConfigMapa <env>-fed-sidecar),
/tls - certyfikat do huba, /users - tozsamosci uzytkownikow technicznych.
Kubelet podmienia zawartosc wolumenow przez dowiazania "..data"; pliki
zaczynajace sie od kropki pomijamy, a czytamy przez dowiazania.
Odczyt nigdy nie konczy procesu (R7): zly federations.json zostawia ostatnia
dobra liste grup, ale z pustym zakresem kazdej (nic nie wychodzi), i trafia do logu.
"""

import hashlib
import logging
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Mapping

from ots_federation_daemon.federations import (
    FEDERATIONS_KEY, PARTNERS_DIR, FederationEntry, InvalidFederations, Scope, parse_federations,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class GroupIdentity:
    cert: Path
    key: Path
    ca: Path


@dataclass(frozen=True)
class DirectPeer:
    entry: FederationEntry
    ca_pem: bytes


@dataclass(frozen=True)
class Snapshot:
    entries: tuple[FederationEntry, ...]
    identities: Mapping[str, GroupIdentity] = field(default_factory=dict)
    tls_digest: str = ""
    # active direct federations only, with the pinned partner CA bundle
    direct: Mapping[str, DirectPeer] = field(default_factory=dict)

    @property
    def hub_groups(self) -> list[str]:
        return [entry.group for entry in self.entries
                if entry.link == "hub" and entry.group in self.identities]

    @property
    def configured(self) -> list[str]:
        return [entry.group for entry in self.entries]

    @property
    def active(self) -> list[str]:
        return [group for group in self.configured if group in self.identities]

    @property
    def missions(self) -> list[str]:
        """Grupy z scope.all lub niepustym scope.missions - podzbior active (potrzebna tozsamosc)."""
        return [entry.group for entry in self.entries
                if (entry.scope.all or entry.scope.missions) and entry.group in self.identities]

    @property
    def aliases(self) -> dict[str, str]:
        """Nazwa grupy partnera -> grupa federacji (tylko aktywne federacje przez hub).

        Partner groups of direct federations are outgoing labels, never announced to the hub.
        """
        return {name: entry.group for entry in self.entries
                if entry.link == "hub" and entry.group in self.identities
                for name in entry.partner_groups}

    @property
    def missing_identity(self) -> list[str]:
        return [group for group in self.configured if group not in self.identities]


def _files(directory: Path) -> list[Path]:
    try:
        return sorted(p for p in directory.iterdir()
                      if not p.name.startswith(".") and p.is_file())
    except OSError:
        return []


def _digest(directories) -> str:
    digest = hashlib.sha256()
    for directory in directories:
        for path in _files(directory):
            digest.update(f"{directory.name}/{path.name}\0".encode())
            try:
                digest.update(path.read_bytes())
            except OSError:
                digest.update(b"\0nieczytelny")
    return digest.hexdigest()


class ConfigWatcher:
    def __init__(self, config_dir: Path, tls_dir: Path, users_dir: Path) -> None:
        self._config_dir = Path(config_dir)
        self._tls_dir = Path(tls_dir)
        self._users_dir = Path(users_dir)
        self._last_digest: str | None = None
        self._last_entries: tuple[FederationEntry, ...] = ()

    def poll(self) -> Snapshot | None:
        digest = _digest((self._config_dir, self._config_dir / PARTNERS_DIR,
                          self._tls_dir, self._users_dir))
        if digest == self._last_digest:
            return None
        self._last_digest = digest
        entries = self._read_entries()
        ca = self._users_dir / "ca.pem"
        identities: dict[str, GroupIdentity] = {}
        direct: dict[str, DirectPeer] = {}
        for entry in entries:
            cert = self._users_dir / f"{entry.group}.pem"
            key = self._users_dir / f"{entry.group}.key"
            if not (cert.is_file() and key.is_file() and ca.is_file()):
                continue
            if entry.link == "direct":
                partner_ca = self._read_partner_ca(entry.group)
                if partner_ca is None:
                    continue
                direct[entry.group] = DirectPeer(entry, partner_ca)
            identities[entry.group] = GroupIdentity(cert, key, ca)
        return Snapshot(entries, identities, _digest((self._tls_dir,)), direct)

    def _read_partner_ca(self, group: str) -> bytes | None:
        path = self._config_dir / PARTNERS_DIR / f"{group}.pem"
        try:
            data = path.read_bytes()
        except OSError as exc:
            logger.warning("Direct federation %s has no readable partner CA (%s): skipped", group, exc)
            return None
        if b"-----BEGIN CERTIFICATE-----" not in data:
            logger.warning("Direct federation %s: partner CA %s has no certificate: skipped",
                           group, path)
            return None
        return data

    def _read_entries(self) -> tuple[FederationEntry, ...]:
        path = self._config_dir / FEDERATIONS_KEY
        if not path.is_file():
            self._last_entries = ()
            return ()
        try:
            entries = tuple(parse_federations(path.read_text()))
        except (InvalidFederations, OSError, UnicodeDecodeError) as exc:
            # Fail closed: keep the groups (partner traffic still arrives), send nothing out.
            logger.error("Invalid %s: %s - previous groups kept, every outgoing scope emptied",
                         path, exc)
            return tuple(replace(entry, scope=Scope()) for entry in self._last_entries)
        self._last_entries = entries
        return entries
