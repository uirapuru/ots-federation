"""Filtry petli i grup oraz pamiec zdalnych nadawcow jednej grupy (spec, "Petle")."""

import time
from typing import Callable

from ots_federation_daemon.names import TECH_PREFIX, server_id

REMOTE_TTL_S = 600.0
MAX_REMOTE_USERS = 5000


class RemoteDirectory:
    """Pamiec jednej grupy: uid zdarzen z huba oraz zdalni uzytkownicy (uid, callsign).

    Uid i callsign zdalnego uzytkownika sa kluczami, ktorymi kolejka grupy
    wiaze sie z wymiana dms - bez tego OTS gubi czat prywatny do osoby po
    drugiej stronie. Kazda tabela ma limit MAX_REMOTE_USERS: po jego
    przekroczeniu wypada wpis widziany najdawniej, a jego klucz dms wraca
    z najblizszego expire() do odwiazania.
    """

    def __init__(self, *, ttl: float = REMOTE_TTL_S, clock=time.monotonic,
                 max_entries: int = MAX_REMOTE_USERS) -> None:
        self._ttl = ttl
        self._clock = clock
        self._max = max_entries
        # slowniki zachowuja kolejnosc wstawiania; odswiezenie wstawia wpis na koniec
        self._events: dict[str, float] = {}
        self._contacts: dict[str, float] = {}
        self._callsigns: dict[str, float] = {}
        self._links: dict[str, str] = {}  # uid -> callsign zdalnego uzytkownika
        self._evicted: set[str] = set()

    def _keys(self) -> set[str]:
        return set(self._contacts) | set(self._callsigns)

    def _touch(self, table: dict[str, float], key: str, deadline: float) -> None:
        table.pop(key, None)
        table[key] = deadline

    def _evict(self, table: dict[str, float]) -> None:
        while len(table) > self._max:
            key = next(iter(table))
            del table[key]
            if table is self._contacts:
                callsign = self._links.pop(key, None)
                self._evicted.add(key)
                if callsign and callsign not in self._links.values():
                    self._callsigns.pop(callsign, None)
                    self._evicted.add(callsign)
            elif table is self._callsigns:
                self._evicted.add(key)

    def remember_event(self, uid: str) -> None:
        if uid:
            self._touch(self._events, uid, self._clock() + self._ttl)
            self._evict(self._events)

    def remember_contact(self, uid: str, callsign: str | None) -> list[str]:
        before = self._keys()
        deadline = self._clock() + self._ttl
        new: list[str] = []
        if uid:
            self._touch(self._contacts, uid, deadline)
            if callsign:
                self._links[uid] = callsign
            if uid not in before:
                new.append(uid)
        if callsign:
            self._touch(self._callsigns, callsign, deadline)
            if callsign not in before and callsign not in new:
                new.append(callsign)
        self._evict(self._contacts)
        self._evict(self._callsigns)
        self.remember_event(uid)
        return [key for key in new if key in self._keys()]

    def forget(self, uid: str | None = None, callsign: str | None = None) -> list[str]:
        """Usuwa uid (z callsignem, ktory tylko on wskazywal) i callsign z pamieci.

        Zwraca klucze dms do natychmiastowego odwiazania. Sluzy tozsamosci
        lokalnej, ktora ma pierwszenstwo przed tym, co podal partner.
        """
        before = self._keys()
        if uid:
            self._events.pop(uid, None)
            self._contacts.pop(uid, None)
            linked = self._links.pop(uid, None)
            if linked and linked not in self._links.values():
                self._callsigns.pop(linked, None)
        if callsign:
            self._callsigns.pop(callsign, None)
            self._links = {u: c for u, c in self._links.items() if c != callsign}
        removed = before - self._keys()
        self._evicted.difference_update(removed)
        return sorted(removed)

    def expire(self) -> list[str]:
        now = self._clock()
        before = self._keys() | self._evicted
        for table in (self._events, self._contacts, self._callsigns):
            for key, deadline in list(table.items()):
                if deadline <= now:
                    del table[key]
        self._links = {u: c for u, c in self._links.items() if u in self._contacts}
        self._evicted.clear()
        return sorted(before - self._keys())

    def is_remote(self, uid: str) -> bool:
        return bool(uid) and (uid in self._events or uid in self._contacts)

    def is_remote_contact(self, uid: str) -> bool:
        return bool(uid) and uid in self._contacts

    def is_remote_callsign(self, callsign: str) -> bool:
        return bool(callsign) and callsign in self._callsigns

    def dms_keys(self) -> list[str]:
        return sorted(self._keys())


class MemberDirectory:
    """Lokalni czlonkowie jednej grupy federacji: uid i callsigny urzadzen (R9).

    OTS kieruje do kolejki fed.<grupa> kluczem <grupa>.OUT tylko ruch
    nadawcow z kierunkiem IN w tej grupie (F3), wiec nadawca takiej
    wiadomosci jest czlonkiem. Wiadomosc z wymiany dms nic o czlonkostwie
    nie mowi - stamtad nie uczymy sie. Callsign daje tylko wlasna pozycja
    urzadzenia. Wpis zyje REMOTE_TTL_S od ostatniej wiadomosci, kazda tabela
    ma limit MAX_REMOTE_USERS (wypada wpis widziany najdawniej).
    """

    def __init__(self, *, ttl: float = REMOTE_TTL_S, clock=time.monotonic,
                 max_entries: int = MAX_REMOTE_USERS) -> None:
        self._ttl = ttl
        self._clock = clock
        self._max = max_entries
        self._uids: dict[str, float] = {}
        self._callsigns: dict[str, float] = {}

    def _put(self, table: dict[str, float], key: str, deadline: float) -> None:
        table.pop(key, None)
        table[key] = deadline
        while len(table) > self._max:
            del table[next(iter(table))]

    def remember(self, uid: str, callsign: str | None = None) -> None:
        deadline = self._clock() + self._ttl
        if uid:
            self._put(self._uids, uid, deadline)
        if callsign:
            self._put(self._callsigns, callsign, deadline)

    def has_uid(self, uid: str | None) -> bool:
        return bool(uid) and uid in self._uids

    def has_callsign(self, callsign: str | None) -> bool:
        return bool(callsign) and callsign in self._callsigns

    def expire(self) -> None:
        now = self._clock()
        for table in (self._uids, self._callsigns):
            for key, deadline in list(table.items()):
                if deadline <= now:
                    del table[key]


def _local_name(tag) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def foreign_destinations(root, members: MemberDirectory) -> list[str]:
    """Adresaci <dest> spoza grupy (callsign albo uid), do dziennika odrzucen."""
    found = []
    for element in root.iter():
        if _local_name(element.tag) != "dest":
            continue
        callsign = element.get("callsign")
        if callsign:
            if not members.has_callsign(callsign):
                found.append(f"callsign={callsign}")
        elif "uid" in element.attrib and not members.has_uid(element.get("uid")):
            found.append(f"uid={element.get('uid')}")
    return found


def incoming_membership_verdict(root, members: MemberDirectory) -> str | None:
    """None - zdarzenie od partnera moze wejsc do OTS; "membership" - nie.

    OTS kieruje zdarzenie z <dest> wylacznie przez wymiane dms (F4) do
    kazdego wskazanego adresata, bez sprawdzania grup. Odwzorowujemy
    route_cot: <dest> szukamy w calym zdarzeniu (find_all, takze z
    przedrostkiem przestrzeni nazw), kluczem jest niepusty callsign,
    a gdy go brak - uid. Kazdy taki adresat musi byc znanym czlonkiem
    grupy; jeden obcy odrzuca cale zdarzenie. <dest> bez callsign i uid
    route_cot nigdzie nie kieruje, wiec go pomijamy. <dest mission> OTS
    kieruje do subskrybentow misji (generate_mission_change) - usuwa go
    wczesniej event_to_cot, wiec tu juz nie wystepuje.
    """
    for element in root.iter():
        if _local_name(element.tag) != "dest":
            continue
        callsign = element.get("callsign")
        if callsign:
            if not members.has_callsign(callsign):
                return "membership"
        elif "uid" in element.attrib:
            if not members.has_uid(element.get("uid")):
                return "membership"
    return None


def outgoing_verdict(sender_uid: str, root, *, from_dms: bool,
                     directory: RemoteDirectory,
                     in_scope: Callable[[str], bool]) -> str | None:
    """None - wiadomosc wychodzi do huba; inaczej powod odrzucenia.

    in_scope(uid) - czy nadawca jest w zakresie federacji (zasada "all" albo
    uid widziany w grupie z zakresu); wiadomosc prywatna wychodzi tylko od niego.
    """
    if sender_uid.startswith(TECH_PREFIX):
        return "loop"
    if directory.is_remote(root.get("uid", "")):
        return "loop"
    for link in root.iterfind("detail/link"):
        if directory.is_remote(link.get("uid", "")):
            return "loop"
    if from_dms:
        dests = root.findall("detail/marti/dest")
        if not any(directory.is_remote_contact(d.get("uid", ""))
                   or directory.is_remote_callsign(d.get("callsign", "")) for d in dests):
            return "group"
        if root.get("type", "").startswith("b-t-f"):
            chatgrp = root.find("detail/__chat/chatgrp")
            if chatgrp is None:
                chatgrp = root.find("detail/chatgrp")
            if chatgrp is None or not directory.is_remote_contact(chatgrp.get("uid1", "")):
                return "group"
        if not in_scope(sender_uid):
            return "scope"
    return None


def incoming_groups(event, active: set[str], aliases=None) -> list[str]:
    """Grupy srodowiska, do ktorych nalezy zdarzenie z huba.

    aliases: nazwa grupy partnera -> grupa federacji (TAK Server wysyla
    zdarzenia z nazwami wlasnych grup, nie z nasza FED-XXXX).
    """
    aliases = aliases or {}
    result: list[str] = []
    for name in event.federateGroups:
        group = aliases.get(name, name)
        if group in active and group not in result:
            result.append(group)
    return result


def has_own_provenance(event, env: str) -> bool:
    own = server_id(env)
    return any(p.federationServerId == own for p in event.federateProvenance)
