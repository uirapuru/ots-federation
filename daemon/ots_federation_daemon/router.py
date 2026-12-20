"""Trasowanie wiadomosci sidecara (spec, "Ruch wychodzacy" i "Ruch przychodzacy").

Wychodzace: tresc z RabbitMQ to JSON {"uid", "cot"} (F2), gdzie uid to
urzadzenie nadawcy. Przychodzace: zdarzenie z huba trafia do gniazda
uzytkownika technicznego kazdej pasujacej grupy.

Nazwy grup od partnera nie trafiaja do etykiet metryk: zdarzenie bez
znanej grupy liczymy pod etykieta "-".

Tozsamosc lokalna ma pierwszenstwo: uid i callsigny widziane po stronie
lokalnej (w ruchu wychodzacym) sa zapamietane na REMOTE_TTL_S. Zdarzenie
od partnera, ktore podaje sie za lokalny uid albo callsign, odrzucamy
z powodem "collision" - nie trafia do pamieci zdalnych nadawcow ani do
wiazan dms, wiec partner nie przejmie ruchu lokalnego uzytkownika.
Gdy partner zglosil sie pierwszy, pierwsza wiadomosc lokalnego nadawcy
usuwa jego uid i callsign z pamieci zdalnych nadawcow (z odwiazaniem dms),
wiec juz ta wiadomosc wychodzi do huba. Kolizje callsignow sprawdzamy
doslownie: takze znacznik partnera nazwany jak lokalny uzytkownik
odpada jako "collision". Lokalne sa tez uid obiektow (znacznikow, rysunkow),
ktore wyszly do huba: echo takiego uid albo usuniecie go przez <link uid>
to rowniez "collision".

Ta sama zasada dziala miedzy federacjami: uid albo callsign, ktory
pamieta juz inna grupa srodowiska, odrzucamy jako "collision" - partner
z jednej federacji nie przejmie wiazan dms nadawcy z innej. Pierwsza grupa
zachowuje uid do jego wygasniecia.

Zdarzenie z huba trafia najwyzej do jednej grupy srodowiska: nasi nadawcy
zawsze podaja jedna grupe, wiec zdarzenie pasujace do kilku naszych grup
odrzucamy ("group"), zeby nie przenosic ruchu miedzy federacjami.

Ruch skierowany tylko dla czlonkow federacji (R9). Czlonkow grupy
(uid urzadzen, callsigny z ich pozycji) poznajemy wylacznie z wiadomosci,
ktore OTS skierowal do kolejki kluczem <grupa>.OUT - tak trafia tylko ruch
nadawcy z kierunkiem IN w grupie. Wiadomosc z dms wychodzi do huba tylko
wtedy, gdy jej nadawca (uid z F2, ustawiany przez OTS z polaczenia) jest
znanym czlonkiem. Zdarzenie od partnera z <dest> wchodzi do OTS tylko
wtedy, gdy kazdy adresat jest znanym czlonkiem. Inaczej powod "membership".

Jedna wiadomosc nigdy nie konczy petli (R7): ConversionError daje powod
"convert", kazdy inny wyjatek powod "internal". Tylko HubUnavailable
przechodzi wyzej, bo wiadomosc trzeba oddac do kolejki.

Stage 2 (per-federation links): outgoing events go through link_send(group,
event); LinkUnavailable (HubUnavailable is a subclass) propagates. Events to a
direct federation carry federateGroups = [group, *partner_groups], because the
partner accepts only its own OUT group label. An event received on a direct
link is bound to that link's group (handle_incoming(group=...)): its
federateGroups labels never choose the group, every other check stays. Events
from the hub can never reach a direct federation's group.
"""

import hashlib
import json
import logging
import time
from typing import Awaitable, Callable, Iterable, Mapping

from ots_federation_daemon.proto import fig_pb2
from ots_federation_daemon.convert import (
    INCOMING_MAX_HOPS, MAX_HOPS, ConversionError, add_mission_dests, classify_kind, cot_millis, cot_to_event,
    event_to_cot, mission_dest_names, parse_event,
)
from ots_federation_daemon.filters import (
    MAX_REMOTE_USERS, REMOTE_TTL_S, MemberDirectory, RemoteDirectory, has_own_provenance,
    incoming_groups, foreign_destinations, incoming_membership_verdict, outgoing_verdict,
)
from ots_federation_daemon.diagnostics import drop_context, event_details, note, root_details
from ots_federation_daemon.links import LinkUnavailable, RolUnsupported
from ots_federation_daemon.metrics import UNKNOWN_GROUP, Metrics
from ots_federation_daemon.missions import MissionBridge
from ots_federation_daemon.federations import Scope
from ots_federation_daemon.names import TECH_PREFIX, tech_username

logger = logging.getLogger(__name__)

# klucz wiazania AMQP (routing key) ma najwyzej 255 bajtow; dluzszego nie wiazemy
MAX_DMS_KEY_BYTES = 255
# limit kluczy dms czekajacych na ponowne wiazanie w jednej grupie
MAX_PENDING_BIND = MAX_REMOTE_USERS
# uid obiektow lokalnych (znaczniki, rysunki) - ATAK wysyla je zwykle raz,
# wiec pamietamy je do ich stale, nie krocej niz REMOTE_TTL_S i nie dluzej niz 30 dni
MAX_LOCAL_OBJECTS = 20_000
MAX_OBJECT_TTL_S = 30 * 86_400.0

# deduplikacja wychodzaca: ta sama tresc z dwoch zakresow grup idzie do huba raz
DEDUP_WINDOW_S = 10.0
DEDUP_MAX_ENTRIES = 10_000

__all__ = ["UNKNOWN_GROUP", "LocalIdentities", "Router"]


class LocalIdentities:
    """Tozsamosc lokalna: urzadzenia (uid, callsign) oraz uid obiektow.

    Urzadzenia: TTL REMOTE_TTL_S i limit jak RemoteDirectory. Obiekty maja
    osobna tabele z wlasnym terminem i limitem, zeby zalew obiektow nie
    wypychal tozsamosci urzadzen.
    """

    def __init__(self, *, ttl: float = REMOTE_TTL_S, clock=time.monotonic,
                 max_entries: int = MAX_REMOTE_USERS,
                 max_objects: int = MAX_LOCAL_OBJECTS) -> None:
        self._ttl = ttl
        self._clock = clock
        self._max = max_entries
        self._max_objects = max_objects
        self._uids: dict[str, float] = {}
        self._callsigns: dict[str, float] = {}
        self._objects: dict[str, float] = {}

    @staticmethod
    def _put(table: dict[str, float], key: str, deadline: float, limit: int) -> int:
        table.pop(key, None)
        table[key] = deadline
        dropped = 0
        while len(table) > limit:
            del table[next(iter(table))]
            dropped += 1
        return dropped

    def remember(self, uid: str, callsign: str | None = None) -> None:
        deadline = self._clock() + self._ttl
        if uid:
            self._put(self._uids, uid, deadline, self._max)
        if callsign:
            self._put(self._callsigns, callsign, deadline, self._max)

    def remember_object(self, uid: str, ttl: float) -> None:
        if not uid:
            return
        ttl = min(max(ttl, self._ttl), MAX_OBJECT_TTL_S)
        dropped = self._put(self._objects, uid, self._clock() + ttl, self._max_objects)
        if dropped:
            logger.warning("Za duzo lokalnych obiektow - zapominam %d najstarszych", dropped)

    def has_uid(self, uid: str | None) -> bool:
        return bool(uid) and (uid in self._uids or uid in self._objects)

    def has_callsign(self, callsign: str | None) -> bool:
        return bool(callsign) and callsign in self._callsigns

    def expire(self) -> None:
        now = self._clock()
        for table in (self._uids, self._callsigns, self._objects):
            for key, deadline in list(table.items()):
                if deadline <= now:
                    del table[key]


class Router:
    def __init__(self, env: str, metrics: Metrics, *,
                 link_send: Callable[[str, fig_pb2.FederatedEvent], Awaitable[None]],
                 socket_submit: Callable[[str, bytes], None],
                 bind_dms: Callable[[str, list[str]], Awaitable[None]],
                 unbind_dms: Callable[[str, list[str]], Awaitable[None]],
                 clock=time.monotonic, wall_clock=time.time) -> None:
        self._env = env
        self._wall_clock = wall_clock
        self._metrics = metrics
        self._link_send = link_send
        self._socket_submit = socket_submit
        self._bind_dms = bind_dms
        self._unbind_dms = unbind_dms
        self._clock = clock
        self._directories: dict[str, RemoteDirectory] = {}
        self._members: dict[str, MemberDirectory] = {}
        self._local = LocalIdentities(clock=clock)
        # klucze dms, ktorych nie udalo sie zwiazac albo odwiazac; ponawiamy w expire()
        self._pending_bind: dict[str, list[str]] = {}
        self._pending_unbind: dict[str, set[str]] = {}
        self._bridge: MissionBridge | None = None
        self._aliases: dict[str, str] = {}
        self._drop_logged: dict[str, float] = {}
        self._scopes: dict[str, Scope] = {}
        self._dedup: dict[str, dict[bytes, float]] = {}
        # nadawcy widziani w grupach z zakresu federacji; tylko ich wiadomosci prywatne wychodza
        self._in_scope: dict[str, MemberDirectory] = {}
        # direct federation group -> partner group labels added to outgoing events
        self._direct_labels: dict[str, tuple[str, ...]] = {}

    def set_direct_labels(self, labels: Mapping[str, tuple[str, ...]]) -> None:
        """Every direct federation group (also with no labels) -> partner group labels."""
        self._direct_labels = {group: tuple(names) for group, names in labels.items()}

    async def _send(self, group: str, event: fig_pb2.FederatedEvent) -> None:
        labels = self._direct_labels.get(group)
        if labels is not None:
            event.ClearField("federateGroups")
            event.federateGroups.extend([group, *labels])
        await self._link_send(group, event)

    def set_scopes(self, scopes: Mapping[str, Scope]) -> None:
        """Zakres wysylki kazdej federacji (grupy FED-XXXX); decyduje o tranzycie miedzy federacjami."""
        new = dict(scopes)
        for group in list(self._in_scope):
            if new.get(group, Scope()) != self._scopes.get(group, Scope()):
                del self._in_scope[group]  # zmiana zakresu uniewaznia historie nadawcow
        self._scopes = new

    def _sender_in_scope(self, group: str, uid: str) -> bool:
        if self._scopes.get(group, Scope()).all:
            return True
        registry = self._in_scope.get(group)
        return registry is not None and registry.has_uid(uid)

    def _is_duplicate(self, group: str, body: bytes) -> bool:
        seen = self._dedup.setdefault(group, {})
        now = self._clock()
        for key, deadline in list(seen.items()):
            if deadline > now:
                break
            del seen[key]
        return hashlib.sha256(body).digest() in seen

    def _remember_sent(self, group: str, body: bytes) -> None:
        seen = self._dedup.setdefault(group, {})
        key = hashlib.sha256(body).digest()
        seen.pop(key, None)
        seen[key] = self._clock() + DEDUP_WINDOW_S
        while len(seen) > DEDUP_MAX_ENTRIES:
            del seen[next(iter(seen))]

    def _transit_verdict(self, group: str, sender: str, source_group: str | None, *,
                         from_dms: bool) -> str | None:
        """Zdarzenie wstrzyknieto kontem technicznym: wlasnym - petla; cudzym - tranzyt
        tylko z grupy jawnie wymienionej w zakresie tej federacji (nie przez "all")."""
        if sender == tech_username(group) or from_dms or source_group is None:
            return "loop"
        return None if source_group in self._scopes.get(group, Scope()).groups else "transit"

    def set_bridge(self, bridge: MissionBridge | None) -> None:
        self._bridge = bridge

    def set_groups(self, groups: Iterable[str], *,
                   configured: Iterable[str] | None = None,
                   aliases: Mapping[str, str] | None = None) -> None:
        """groups - grupy aktywne; configured - wszystkie z konfiguracji (etykiety metryk);
        aliases - nazwa grupy partnera -> grupa federacji."""
        wanted = set(groups)
        self._aliases = {name: group for name, group in (aliases or {}).items() if group in wanted}
        for group in list(self._directories):
            if group not in wanted:
                self._dedup.pop(group, None)
                self._in_scope.pop(group, None)
                del self._directories[group]
                self._members.pop(group, None)
                self._pending_bind.pop(group, None)
                self._pending_unbind.pop(group, None)
        for group in wanted:
            self._directories.setdefault(group, RemoteDirectory(clock=self._clock))
            self._members.setdefault(group, MemberDirectory(clock=self._clock))
        self._metrics.set_groups(wanted | set(configured or ()))

    @property
    def active_groups(self) -> set[str]:
        return set(self._directories)

    def directory(self, group: str) -> RemoteDirectory | None:
        return self._directories.get(group)

    def _drop(self, group: str, reason: str) -> str:
        self._metrics.drop(group, reason)
        return reason

    # --- ruch wychodzacy ---

    async def handle_outgoing(self, group: str, body: bytes, *, from_dms: bool,
                              source_group: str | None = None) -> str | None:
        """source_group - grupa z klucza <grupa>.OUT, z ktorego przyszla wiadomosc."""
        with drop_context("out"):
            return await self._handle_outgoing(group, body, from_dms=from_dms, source_group=source_group)

    async def _handle_outgoing(self, group: str, body: bytes, *, from_dms: bool,
                               source_group: str | None = None) -> str | None:
        directory = self._directories.get(group)
        if directory is None:
            return self._drop(UNKNOWN_GROUP, "group")
        try:
            return await self._outgoing(group, directory, body, from_dms=from_dms,
                                        source_group=source_group)
        except LinkUnavailable:
            raise
        except RolUnsupported:
            return self._drop(group, "rol_unsupported")
        except ConversionError as exc:
            logger.warning("Nie moge zamienic wiadomosci z kolejki grupy %s: %s", group, exc)
            return self._drop(group, "convert")
        except Exception:
            logger.exception("Nieoczekiwany blad przy wiadomosci wychodzacej grupy %s", group)
            return self._drop(group, "internal")

    async def _outgoing(self, group: str, directory: RemoteDirectory, body: bytes, *,
                        from_dms: bool, source_group: str | None = None) -> str | None:
        try:
            payload = json.loads(body)
        except (ValueError, TypeError) as exc:
            raise ConversionError(f"tresc nie jest JSON: {exc}") from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("cot"), str):
            raise ConversionError("tresc nie jest obiektem JSON z polem cot")
        sender = str(payload.get("uid") or "")
        root = parse_event(payload["cot"])
        note(**root_details(root))
        if root.get("type", "").startswith("t-x-m"):
            # OTS publikuje t-x-m-* tez na wymianie groups; do huba nie idzie nigdy
            bridge = self._bridge
            if bridge is None or group not in bridge.enabled_groups:
                return self._drop(group, "missions_off")
            return await bridge.handle_mission_event(group, sender, root)
        await self._remember_local(sender, root)
        members = self._members[group]
        if not from_dms and sender and not sender.startswith(TECH_PREFIX):
            members.remember(sender, self._device_callsign(sender, root))
        transit = sender.startswith(TECH_PREFIX)
        if transit:
            reason = self._transit_verdict(group, sender, source_group, from_dms=from_dms)
        else:
            reason = None
        if reason is None:
            # konto techniczne juz rozstrzygniete wyzej; reszta regul (zdalne uid, dms) bez zmian
            reason = outgoing_verdict("" if transit else sender, root, from_dms=from_dms, directory=directory,
                                      in_scope=lambda uid: self._sender_in_scope(group, uid))
        if reason is None and not from_dms:
            # wiazania w RabbitMQ i wiadomosci w kolejce moga byc starsze niz zakres
            scope = self._scopes.get(group, Scope())
            if not scope.all and (source_group is None or source_group not in scope.groups):
                reason = "scope"
            elif sender and not transit:
                self._in_scope.setdefault(group, MemberDirectory(clock=self._clock)).remember(sender)
        if reason is None and from_dms and not members.has_uid(sender):
            reason = "membership"
        if reason is not None:
            return self._drop(group, reason)
        if self._is_duplicate(group, body):
            return self._drop(group, "duplicate")
        event = cot_to_event(root, group=group, env=self._env)
        await self._send(group, event)
        self._remember_sent(group, body)
        if root.get("uid") != sender:
            await self._remember_local_object(root)
        self._metrics.message(group, "out", classify_kind(root))
        return None

    async def handle_mission_outgoing(self, group: str, body: bytes) -> str | None:
        """Wiadomosc z kolejki misji grupy (wymiana missions OTS)."""
        with drop_context("out"):
            return await self._handle_mission_outgoing(group, body)

    async def _handle_mission_outgoing(self, group: str, body: bytes) -> str | None:
        bridge = self._bridge
        directory = self._directories.get(group)
        if bridge is None or directory is None or group not in bridge.enabled_groups:
            return self._drop(group if directory is not None else UNKNOWN_GROUP, "missions_off")
        try:
            try:
                payload = json.loads(body)
                if not isinstance(payload, dict) or not isinstance(payload.get("cot"), str):
                    raise ConversionError("tresc nie jest obiektem JSON z polem cot")
                sender = str(payload.get("uid") or "")
                root = parse_event(payload["cot"])
                note(**root_details(root))
            except (ConversionError, ValueError, TypeError) as exc:
                logger.warning("Nie moge zamienic wiadomosci misji grupy %s: %s", group, exc)
                return self._drop(group, "convert")
            if root.get("type", "").startswith("t-x-m"):
                # most sam liczy swoje odrzucenia
                return await bridge.handle_mission_event(group, sender, root)
            return await self._outgoing_mission_object(group, directory, bridge, sender, root)
        except LinkUnavailable:
            raise
        except RolUnsupported:
            return self._drop(group, "rol_unsupported")
        except Exception:
            logger.exception("Nieoczekiwany blad przy wiadomosci misji grupy %s", group)
            return self._drop(group, "internal")

    async def _outgoing_mission_object(self, group: str, directory: RemoteDirectory,
                                       bridge: MissionBridge, sender: str, root) -> str | None:
        names = [name for name in mission_dest_names(root) if bridge.is_federated(group, name)]
        if not names:
            return self._drop(group, "mission_unknown")
        if sender.startswith(TECH_PREFIX) or directory.is_remote(root.get("uid", "")):
            return self._drop(group, "loop")
        await self._remember_local(sender, root)
        event = cot_to_event(root, group=group, env=self._env, mission_names=names)
        await self._send(group, event)
        if root.get("uid") != sender:
            await self._remember_local_object(root)
        self._metrics.message(group, "out", "mission")
        return None

    async def _remember_local_object(self, root) -> None:
        """Uid zdarzenia, ktore wyszlo z tego srodowiska, jest odtad lokalny (do jego stale)."""
        uid = root.get("uid", "")
        if not uid:
            return
        try:
            ttl = cot_millis(root.get("stale")) / 1000 - self._wall_clock()
        except ConversionError:
            ttl = 0.0
        self._local.remember_object(uid, ttl)
        for group, directory in list(self._directories.items()):
            keys = directory.forget(uid=uid)
            if keys:
                await self._unbind(group, keys)

    async def _remember_local(self, sender: str, root) -> None:
        """Nadawca z F2 to urzadzenie lokalne; jego wlasna pozycja daje tez callsign.

        Jesli partner podal sie wczesniej za ten uid albo callsign, pamiec
        zdalnych nadawcow zapomina je od razu, a klucze dms sa odwiazywane.
        """
        if not sender or sender.startswith(TECH_PREFIX):
            return
        callsign = self._device_callsign(sender, root)
        self._local.remember(sender, callsign)
        for group, directory in list(self._directories.items()):
            keys = directory.forget(uid=sender, callsign=callsign)
            if keys:
                logger.warning("Grupa %s: partner podawal sie za lokalny uid albo callsign", group)
                await self._unbind(group, keys)

    @staticmethod
    def _device_callsign(sender: str, root) -> str | None:
        """Callsign urzadzenia daje tylko jego wlasna pozycja."""
        if root.get("uid") == sender and classify_kind(root) == "position":
            contact = root.find("detail/contact")
            if contact is not None:
                return contact.get("callsign")
        return None

    # --- ruch przychodzacy ---

    def _log_incoming_drop(self, reason: str, event: fig_pb2.FederatedEvent) -> None:
        """Jeden wpis na minute dla powodu: bez tego odrzucenie widac tylko w liczniku."""
        now = self._clock()
        last = self._drop_logged.get(reason)
        if last is not None and now - last < 60:
            return
        self._drop_logged[reason] = now
        hops = (f"{event.federateHops.currentHops}/{event.federateHops.maxHops}"
                if event.HasField("federateHops") else "-")
        logger.info("Odrzucam zdarzenie z huba (%s): grupy %s, skoki %s, pochodzenie %s", reason,
                    list(event.federateGroups)[:5], hops,
                    [p.federationServerId for p in event.federateProvenance][:5])

    async def handle_incoming(self, event: fig_pb2.FederatedEvent, *, group: str | None = None) -> None:
        """group - the group of the direct link the event arrived on (None = hub)."""
        with drop_context("in", **event_details(event)):
            await self._handle_incoming(event, group)

    async def _handle_incoming(self, event: fig_pb2.FederatedEvent, bound: str | None = None) -> None:
        label = UNKNOWN_GROUP
        try:
            if bound is not None:
                # a direct link serves exactly one group; event labels do not choose it
                groups = [bound] if bound in self._directories else []
            else:
                hub_groups = self.active_groups - set(self._direct_labels)
                groups = incoming_groups(event, hub_groups, self._aliases)
            if not groups:
                self._log_incoming_drop("group", event)
                self._drop(UNKNOWN_GROUP, "group")
                return
            label = groups[0]
            if len(groups) > 1:
                logger.warning("Zdarzenie z huba dla kilku grup srodowiska - odrzucam")
                self._drop(label, "group")
                return
            await self._incoming(event, label)
        except ConversionError as exc:
            logger.warning("Nie moge zamienic zdarzenia z huba: %s", exc)
            self._drop(label, "convert")
        except Exception:
            logger.exception("Nieoczekiwany blad przy zdarzeniu z huba")
            self._drop(label, "internal")

    async def _incoming(self, event: fig_pb2.FederatedEvent, group: str) -> None:
        if has_own_provenance(event, self._env) or (
                event.HasField("federateHops") and event.federateHops.currentHops > INCOMING_MAX_HOPS):
            self._log_incoming_drop("loop", event)
            self._drop(group, "loop")
            return
        cot = event_to_cot(event)
        root = parse_event(cot)
        if root.get("type", "").startswith("t-x-m") or event.event.type.startswith("t-x-m"):
            # powiadomienia misji (t-x-m-*) nie przechodza federacja - jak w TAK Server;
            # misje partnera wchodza tylko przez ROL
            logger.info("Grupa %s: powiadomienie misji od partnera w strumieniu zdarzen - odrzucam", group)
            self._drop(group, "unsupported")
            return
        if self._collides(event, root, group):
            logger.warning("Zdarzenie z huba podaje sie za lokalny uid albo callsign"
                           " albo za nadawce innej federacji - odrzucam")
            self._drop(group, "collision")
            return
        if incoming_membership_verdict(root, self._members[group]) is not None:
            logger.info("Grupa %s: zdarzenie od partnera %s (%s) skierowane do osoby spoza federacji"
                        " %s - odrzucam", group, root.get("uid", ""), root.get("type", ""),
                        foreign_destinations(root, self._members[group])[:5])
            self._drop(group, "membership")
            return
        uid = root.get("uid", "")
        kind = classify_kind(root)
        contact = root.find("detail/contact")
        callsign = contact.get("callsign") if contact is not None else None
        directory = self._directories[group]
        directory.remember_event(uid)
        if kind == "position":
            keys = directory.remember_contact(uid, callsign)
            if keys:
                await self._bind(group, keys)
        if self._bridge is not None and event.event.missionNames:
            names = [name for name in event.event.missionNames if self._bridge.has_record(group, name)]
            cot = add_mission_dests(cot, names)
        self._socket_submit(group, cot)
        self._metrics.message(group, "in", kind)

    def _collides(self, event: fig_pb2.FederatedEvent, root, group: str) -> bool:
        """Uid albo callsign jest lokalny albo zajety przez partnera innej grupy.

        Pierwsza grupa, ktora podala uid albo callsign, zachowuje go do
        jego wygasniecia - partner z innej federacji nie przejmie kluczy dms.
        """
        uids = [root.get("uid", "")]
        callsigns = [contact.get("callsign") for contact in root.iterfind("detail/contact")]
        if event.HasField("contact"):
            uids.append(event.contact.uid)
            callsigns.append(event.contact.callsign)
        if root.get("type", "").startswith("t-x-d"):
            # usuniecie wskazuje obiekt przez <link uid>
            uids.extend(link.get("uid", "") for link in root.iterfind("detail/link"))
        if (any(self._local.has_uid(uid) for uid in uids)
                or any(self._local.has_callsign(callsign) for callsign in callsigns)):
            return True
        others = [d for name, d in self._directories.items() if name != group]
        return any(d.is_remote(uid) for d in others for uid in uids) or any(
            d.is_remote_callsign(callsign) for d in others for callsign in callsigns if callsign)

    # --- wiazania dms ---

    async def _bind(self, group: str, keys: list[str]) -> None:
        too_long = [key for key in keys if len(key.encode()) > MAX_DMS_KEY_BYTES]
        if too_long:
            logger.warning("Grupa %s: pomijam %d kluczy dms dluzszych niz %d bajtow"
                           " (limit klucza AMQP) - czat prywatny do nich nie przejdzie",
                           group, len(too_long), MAX_DMS_KEY_BYTES)
            keys = [key for key in keys if key not in too_long]
            if not keys:
                return
        pending_unbind = self._pending_unbind.get(group)
        if pending_unbind:
            pending_unbind.difference_update(keys)
        try:
            await self._bind_dms(group, keys)
        except Exception:
            logger.exception("Nie moge zwiazac kluczy dms grupy %s - ponowie", group)
            pending = self._pending_bind.setdefault(group, [])
            pending.extend(key for key in keys if key not in pending)
            if len(pending) > MAX_PENDING_BIND:
                dropped = len(pending) - MAX_PENDING_BIND
                logger.warning("Grupa %s: za duzo kluczy dms czeka na wiazanie - porzucam %d najstarszych",
                               group, dropped)
                del pending[:dropped]

    async def _unbind(self, group: str, keys: list[str]) -> None:
        pending_bind = self._pending_bind.get(group)
        if pending_bind:
            pending_bind[:] = [key for key in pending_bind if key not in keys]
        try:
            await self._unbind_dms(group, sorted(keys))
        except Exception:
            logger.exception("Nie moge odwiazac kluczy dms grupy %s - ponowie", group)
            self._pending_unbind.setdefault(group, set()).update(keys)

    async def expire(self) -> None:
        self._local.expire()
        for members in (*self._members.values(), *self._in_scope.values()):
            members.expire()
        for group, directory in list(self._directories.items()):
            expired = directory.expire()
            live = set(directory.dms_keys())
            pending_bind = [key for key in self._pending_bind.pop(group, [])
                            if key in live and key not in expired]
            if pending_bind:
                await self._bind(group, pending_bind)
            unbind = sorted(self._pending_unbind.pop(group, set()) | set(expired))
            if unbind:
                await self._unbind(group, unbind)
