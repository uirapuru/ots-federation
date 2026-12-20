"""Most misji Data Sync: zdarzenia misji OTS -> ROL do huba i ROL z huba -> Marti OTS.

Spec podprojektu 6. Kierunek wychodzacy czyta t-x-m-n (nowa misja), t-x-m-c
(zmiana zawartosci) i t-x-m-d (usuniecie) z kolejki fed.<grupa>.missions; co
REFRESH_S porownuje tez liste misji administratora z pamiecia, bo t-x-m-n
idzie tylko do grup tworcy (R1). Kierunek przychodzacy wykonuje programy
create/update/delete mission przez Marti certyfikatem uzytkownika technicznego.

Petle: zdarzenie wpisane przez sidecar wraca z uid albo creatorUid fed_<grupa>
(D10) i jest odrzucane. ROL z wlasnym federationServerId tez.
"""

import asyncio
import logging
import time
import unicodedata
from dataclasses import dataclass, replace
from typing import Awaitable, Callable, Mapping

from ots_federation_daemon.proto import fig_pb2
from ots_federation_daemon.config import GroupIdentity
from ots_federation_daemon.federations import Scope
from ots_federation_daemon.filters import has_own_provenance, incoming_groups
from ots_federation_daemon.convert import INCOMING_MAX_HOPS, MAX_HOPS, ConversionError, cot_millis
from ots_federation_daemon.links import LinkUnavailable, RolUnsupported
from ots_federation_daemon.marti import MartiClient, MartiError, OtsAdminClient
from ots_federation_daemon.diagnostics import drop_context, event_details, root_details
from ots_federation_daemon.metrics import UNKNOWN_GROUP, Metrics
from ots_federation_daemon.names import TECH_PREFIX, server_id, sidecar_common_name, tech_username
from ots_federation_daemon.rol import RolProgram, build_rol, classify, mission_metadata, mission_update, parse_rol

logger = logging.getLogger(__name__)

REFRESH_S = 30.0
DUPLICATE_TTL_S = 60.0
MAX_DUPLICATES = 5000
MAX_MISSIONS = 2000
# po tylu sekundach od update mission sprawdzamy, czy CoT obiektu doszedl (F3)
VERIFY_DELAY_S = 5.0
ADD_CONTENT = "ADD_CONTENT"
REMOVE_CONTENT = "REMOVE_CONTENT"
MISSION_KIND = "mission"
MAX_UIDS_PER_ROL = 100
MAX_PENDING_VERIFICATIONS = 100
MAX_MISSION_NAME = 255


@dataclass(frozen=True)
class MissionRecord:
    name: str
    guid: str
    creator_uid: str
    tool: str
    description: str
    token: str | None
    owner: bool


# Slowo kluczowe pochodzenia misji od partnera: po zerwaniu federacji tylko ten sam partner
# moze ja odzyskac (D15).
ORIGIN_KEYWORD = "taklab-origin:"


def rol_envelope(program: str, group: str, env: str) -> fig_pb2.ROL:
    return fig_pb2.ROL(
        program=program, federateGroups=[group],
        federateHops=fig_pb2.FederateHops(maxHops=MAX_HOPS, currentHops=0),
        federateProvenance=[fig_pb2.FederateProvenance(
            federationServerId=server_id(env), federationServerName=sidecar_common_name(env))])


def valid_mission_name(name: str) -> bool:
    """Nazwa od partnera trafia do sciezki Marti: bez . i .., ukosnikow i znakow sterujacych (M1)."""
    if not name or len(name) > MAX_MISSION_NAME or name in (".", ".."):
        return False
    return not any(c in "/\\" or unicodedata.category(c) == "Cc" for c in name)


def _local(tag) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _child(element, name: str):
    for child in element.iter():
        if _local(child.tag) == name:
            return child
    return None


def _text(element, name: str) -> str:
    child = _child(element, name) if element is not None else None
    return (child.text or "").strip() if child is not None else ""


class _GroupState:
    def __init__(self, identity: GroupIdentity, marti: MartiClient) -> None:
        self.identity = identity
        self.marti = marti
        self.records: dict[str, MissionRecord] = {}
        self.recent: dict[tuple, float] = {}
        # zakres wychodzacy; domyslnie pusty = nic nie wychodzi
        self.scope: Scope = Scope()

    def allows(self, name: str) -> bool:
        """Czy misja moze wyjsc: scope.all albo nazwa na liscie wybranej przez administratora."""
        return self.scope.all or name in self.scope.missions

    def listed(self, name: str) -> bool:
        return name in self.scope.missions


class MissionBridge:
    def __init__(self, env: str, metrics: Metrics, *,
                 link_send_rol: Callable[[str, fig_pb2.ROL], Awaitable[None]],
                 marti_factory: Callable[[str, GroupIdentity], MartiClient],
                 admin: OtsAdminClient | None,
                 clock=time.monotonic, wall_clock=time.time,
                 verify_delay_s: float = VERIFY_DELAY_S) -> None:
        self._env = env
        self._metrics = metrics
        self._link_send_rol = link_send_rol
        self._marti_factory = marti_factory
        self._admin = admin
        self._clock = clock
        self._wall_clock = wall_clock
        self._verify_delay_s = verify_delay_s
        self._verify_tasks: dict[asyncio.Task, str] = {}
        self._groups: dict[str, _GroupState] = {}
        self._configured: set[str] | None = None
        # nazwa grupy partnera -> grupa federacji (ustawia Sidecar.apply)
        self.aliases: dict[str, str] = {}
        # direct federation group -> partner group labels (set by Sidecar.apply)
        self.direct_labels: dict[str, tuple[str, ...]] = {}
        # active hub federations, the only groups a ROL from the hub may reach (set by Sidecar.apply)
        self.hub_groups: set[str] = set()

    async def _send(self, group: str, program: fig_pb2.ROL) -> None:
        labels = self.direct_labels.get(group)
        if labels is not None:
            program.ClearField("federateGroups")
            program.federateGroups.extend([group, *labels])
        await self._link_send_rol(group, program)

    # --- konfiguracja ---

    def set_groups(self, enabled: Mapping[str, GroupIdentity],
                   allow: Mapping[str, Scope],
                   configured: list[str] | None = None) -> None:
        """configured: wszystkie grupy z federations.json (takze z wylaczonymi misjami); misja z tworca
        fed_ grupy spoza tej listy zostala po zerwanej federacji i moze wrocic do nowej (D15).
        Bez tej listy zadna misja nie jest uznawana za osierocona.
        allow: zakres kazdej grupy; grupa bez wpisu nie wysyla zadnych misji. Wywolanie jest tanie
        i wolno je powtarzac co tyk: zmienia tylko zakres, stan grupy zostaje."""
        self._configured = set(configured) if configured is not None else None
        for group in list(self._groups):
            if group not in enabled:
                del self._groups[group]
                self._cancel_verifications(group)
        for group, identity in enabled.items():
            state = self._groups.get(group)
            if state is None or state.identity != identity:
                self._groups[group] = _GroupState(identity, self._marti_factory(group, identity))
            self._groups[group].scope = allow.get(group, Scope())

    def _cancel_verifications(self, group: str | None = None) -> list[asyncio.Task]:
        tasks = [t for t, g in self._verify_tasks.items() if group is None or g == group]
        for task in tasks:
            self._verify_tasks.pop(task, None)
            task.cancel()
        return tasks

    async def close(self) -> None:
        """Konczy zadania kontrolne (wywolywane przy zamykaniu sidecara)."""
        tasks = self._cancel_verifications()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    @property
    def enabled_groups(self) -> set[str]:
        return set(self._groups)

    def has_record(self, group: str, name: str) -> bool:
        """Misja znana federacji (takze od partnera), bez wzgledu na zakres: dla ruchu przychodzacego."""
        state = self._groups.get(group)
        return state is not None and name in state.records

    def is_federated(self, group: str, name: str) -> bool:
        """Czy obiekty tej misji moga wyjsc: rekord istnieje i nazwa jest w zakresie."""
        state = self._groups.get(group)
        return state is not None and name in state.records and state.allows(name)

    def known(self, group: str) -> set[str]:
        state = self._groups.get(group)
        return set(state.records) if state is not None else set()

    def _drop(self, group: str, reason: str) -> str:
        self._metrics.drop(group, reason)
        return reason

    def _remember(self, state: _GroupState, record: MissionRecord) -> None:
        state.records.pop(record.name, None)
        state.records[record.name] = record
        while len(state.records) > MAX_MISSIONS:
            dropped = next(iter(state.records))
            del state.records[dropped]
            logger.warning("Za duzo misji w pamieci - zapominam %s", dropped)

    def _record_from_ots(self, group: str, mission: dict, token: str | None) -> MissionRecord:
        """owner = misje zalozyl sidecar tej grupy (przyszla od partnera) albo wrocila do niej po
        zerwanej federacji, wiec partner moze ja usunac (D11, D15)."""
        creator = str(mission.get("creatorUid") or "")
        return MissionRecord(str(mission.get("name") or ""), str(mission.get("guid") or ""),
                             creator, str(mission.get("tool") or "public"),
                             str(mission.get("description") or ""), token,
                             creator == tech_username(group) or self._was_adopted(group, mission))

    @staticmethod
    def _groups_of(mission: dict) -> set[str]:
        return {str(g.get("name")) for g in mission.get("groups") or [] if isinstance(g, dict)}

    def _is_orphan(self, mission: dict) -> bool:
        """Misja od partnera z federacji juz zerwanej: tworca fed_ grupy, ktorej nie ma w federations.json."""
        if self._configured is None:
            return False
        creator = str(mission.get("creatorUid") or "")
        return creator.startswith(TECH_PREFIX) and creator not in {tech_username(g) for g in self._configured}

    def _was_adopted(self, group: str, mission: dict) -> bool:
        """Misja osierocona, ktora juz wrocila do tej grupy (ma ja w grupach, np. przed restartem sidecara)."""
        return self._is_orphan(mission) and group in self._groups_of(mission)

    def _sender_origin(self, program) -> str:
        """Identyfikator srodowiska nadawcy. Hub dopisuje wlasne pochodzenie przed nadawca, wiec
        pierwszy wpis to hub, nie partner; bierzemy pierwszy wpis taklab-* inny niz nasz."""
        prefix, own = server_id(""), server_id(self._env)
        for provenance in program.federateProvenance:
            sid = str(provenance.federationServerId)
            if sid.startswith(prefix) and sid != own:
                return sid
        return ""

    def _adoptable(self, group: str, mission: dict, origin: str) -> bool:
        """Misje osierocona odzyskuje tylko partner, od ktorego przyszla (slowo kluczowe pochodzenia),
        i tylko gdy nie wrocila juz do innej federacji tego srodowiska (maxHops=1)."""
        if not origin or not self._is_orphan(mission):
            return False
        if ORIGIN_KEYWORD + origin not in [str(k) for k in mission.get("keywords") or []]:
            return False
        return not ((self._groups_of(mission) & (self._configured or set())) - {group})

    def _is_foreign(self, group: str, mission: dict) -> bool:
        """Misje zalozyl sidecar innej federacji (fed_<inna grupa>): maxHops=1, nie przenosimy jej."""
        creator = str(mission.get("creatorUid") or "")
        return creator.startswith(TECH_PREFIX) and creator != tech_username(group) \
            and not self._was_adopted(group, mission)

    async def _adopt(self, group: str, state: _GroupState, mission: dict) -> MissionRecord:
        """Misja po zerwanej federacji wraca do tej grupy (decyzja usera 12 X, D15). PUT na istniejacej
        misji dopisuje grupe (widza ja czlonkowie federacji) i oddaje token na pierwotnego tworce,
        ktory ma role OWNER. Gdy grupa juz jest, ponowny PUT oddalby odpowiedz bez tokenu - wtedy
        rekord bez tokenu, a token da subskrypcja (_ensure_token). Nie zapamietuje."""
        name = str(mission.get("name") or "")
        creator = str(mission.get("creatorUid") or "")
        tool = str(mission.get("tool") or "public")
        description = str(mission.get("description") or "")
        guid, token = str(mission.get("guid") or ""), None
        if group not in self._groups_of(mission):
            try:
                ticket = await state.marti.create_mission(
                    name, creator_uid=tech_username(group), group=group, description=description, tool=tool)
                guid, token = ticket.guid or guid, ticket.token
            except MartiError:
                # rownolegla adopcja zdazyla dopisac grupe: OTS oddal odpowiedz bez tokenu
                current = await state.marti.get_mission(name)
                if current is None or group not in self._groups_of(current):
                    raise
        logger.info("Grupa %s: misja %s po zerwanej federacji (tworca %s) wraca do federacji", group, name, creator)
        return MissionRecord(name, guid, creator, tool, description, token, True)

    # --- kierunek wychodzacy ---

    async def handle_mission_event(self, group: str, sender: str, root) -> str | None:
        with drop_context("out", **root_details(root)):
            return await self._handle_mission_event(group, sender, root)

    async def _handle_mission_event(self, group: str, sender: str, root) -> str | None:
        state = self._groups.get(group)
        if state is None:
            return self._drop(group, "missions_off")
        try:
            return await self._outgoing(group, state, sender, root)
        except LinkUnavailable:
            raise
        except RolUnsupported as exc:
            # the partner cannot take ROL at all: count it and ack, never hold the group
            logger.info("Group %s: link carries no ROL, mission change dropped: %s", group, exc)
            return self._drop(group, "rol_unsupported")
        except MartiError as exc:
            logger.warning("Grupa %s: OTS odmowil przy zdarzeniu misji: %s", group, exc)
            return self._drop(group, "marti")
        except ConversionError as exc:
            logger.warning("Grupa %s: nie moge odczytac zdarzenia misji: %s", group, exc)
            return self._drop(group, "convert")
        except Exception:
            logger.exception("Grupa %s: nieoczekiwany blad przy zdarzeniu misji", group)
            return self._drop(group, "internal")

    async def _outgoing(self, group: str, state: _GroupState, sender: str, root) -> str | None:
        mission = root.find("detail/mission")
        if mission is None:
            raise ConversionError("zdarzenie misji bez <mission>")
        name = mission.get("name") or ""
        if not name:
            raise ConversionError("<mission> bez nazwy")
        if sender.startswith(TECH_PREFIX) or (mission.get("authorUid") or "").startswith(TECH_PREFIX):
            return self._drop(group, "loop")
        kind = root.get("type", "")
        if not state.allows(name):
            if kind == "t-x-m-d":
                state.records.pop(name, None)  # misja wypadla z zakresu: usuniecie nie wychodzi
            return self._drop(group, "mission_not_in_scope")
        if kind == "t-x-m-n":
            return await self._outgoing_create(group, state, name)
        if kind == "t-x-m-d":
            # t-x-m-d idzie do wszystkich: nazwy niefederowanej misji nie wolno wyslac
            record = state.records.get(name)
            if record is None:
                return self._drop(group, "mission_unknown")
            await self._send(group, rol_envelope(build_rol("delete", "mission", mission_metadata(
                name=name, creator_uid=record.creator_uid)), group, self._env))
            state.records.pop(name, None)
            self._metrics.message(group, "out", MISSION_KIND)
            return None
        if kind == "t-x-m-c":
            return await self._outgoing_change(group, state, name, mission, root)
        return self._drop(group, "unsupported")

    async def _lookup_local_record(self, group: str, state: _GroupState, name: str) -> MissionRecord | str:
        """Czyta misje z OTS, ale jej nie zapamietuje: to dopiero po udanej wysylce (redelivery)."""
        mission = await state.marti.get_mission(name)
        if mission is None:
            return self._drop(group, "mission_unknown")
        # haslo blokuje tylko misje wziete przez scope.all; z listy wychodzi, bo czytamy sama metadane
        if mission.get("passwordProtected") and not state.listed(name):
            return self._drop(group, "mission_password")
        if self._is_foreign(group, mission):
            logger.info("Grupa %s: misja %s przyszla z innej federacji - nie przenosze jej dalej", group, name)
            return self._drop(group, "mission_foreign_federation")
        return self._record_from_ots(group, mission, None)

    async def _outgoing_create(self, group: str, state: _GroupState, name: str) -> str | None:
        if name in state.records:
            return None
        record = await self._lookup_local_record(group, state, name)
        if isinstance(record, str):
            return record
        if not record.owner:
            # misji od partnera nie odsylamy (po restarcie tylko ja rejestrujemy)
            await self._send_create(group, record)
        self._remember(state, record)
        return None

    async def _send_create(self, group: str, record: MissionRecord) -> None:
        await self._send(group, rol_envelope(build_rol("create", "mission", mission_metadata(
            name=record.name, creator_uid=record.creator_uid, description=record.description,
            tool=record.tool, guid=record.guid)), group, self._env))
        self._metrics.message(group, "out", MISSION_KIND)

    async def _outgoing_change(self, group: str, state: _GroupState, name: str, mission, root) -> str | None:
        change = _child(mission, "MissionChange")
        if change is None:
            raise ConversionError("t-x-m-c bez <MissionChange>")
        creator = _text(change, "creatorUid")
        if creator.startswith(TECH_PREFIX):
            return self._drop(group, "loop")
        change_type = _text(change, "type") or mission.get("type") or ""
        if change_type not in (ADD_CONTENT, REMOVE_CONTENT):
            return self._drop(group, "unsupported")
        if _child(change, "contentResource") is not None:
            logger.info("Grupa %s: plik w misji %s - pliki wchodza w etapie 2", group, name)
            return self._drop(group, "unsupported")
        uid = _text(change, "contentUid")
        if not uid:
            raise ConversionError("MissionChange bez contentUid")
        timestamp = _text(change, "timestamp") or root.get("time") or ""
        key = (name, uid, change_type, timestamp)
        if self._is_seen(state, key):
            return self._drop(group, "duplicate")
        record = state.records.get(name)
        is_new = record is None
        if record is None:
            record = await self._lookup_local_record(group, state, name)
            if isinstance(record, str):
                return record
        date_ms = cot_millis(timestamp)
        if is_new and not record.owner:
            await self._send_create(group, record)
        await self._send(group, rol_envelope(build_rol("update", "mission", mission_update(
            mission_name=name, change_type=change_type, creator_uid=creator or record.creator_uid,
            uids=[uid], hashes=[], mission_creator_uid=record.creator_uid, mission_tool=record.tool,
            mission_description=record.description, date_ms=date_ms)), group, self._env))
        self._metrics.message(group, "out", MISSION_KIND)
        if is_new:
            self._remember(state, record)
        self._mark_seen(state, key)
        return None

    def _is_seen(self, state: _GroupState, key: tuple) -> bool:
        now = self._clock()
        for old_key, deadline in list(state.recent.items()):
            if deadline <= now:
                del state.recent[old_key]
        return key in state.recent

    def _mark_seen(self, state: _GroupState, key: tuple) -> None:
        state.recent[key] = self._clock() + DUPLICATE_TTL_S
        while len(state.recent) > MAX_DUPLICATES:
            del state.recent[next(iter(state.recent))]

    async def refresh(self) -> None:
        """Siatka na t-x-m-n, ktore nie trafilo do kolejki grupy (R1)."""
        if self._admin is None or not self._groups:
            return
        try:
            missions = await self._admin.list_missions()
        except MartiError as exc:
            logger.warning("Lista misji administratora: %s", exc)
            return
        except Exception:
            logger.exception("Lista misji administratora: nieoczekiwany blad")
            return
        protected = {str(m.get("name") or "") for m in missions if m.get("passwordProtected")}
        for group, state in list(self._groups.items()):
            for name in [n for n in state.records if n in protected and not state.listed(n)]:
                logger.warning("Grupa %s: misja %s dostala haslo - przestaje byc federowana", group, name)
                del state.records[name]
            for mission in missions:
                if self._groups.get(group) is not state:
                    break  # grupe wylaczono (albo zmieniono) w trakcie przebiegu - nic wiecej nie wysylamy
                name = str(mission.get("name") or "")
                if not name or name in state.records:
                    continue
                if mission.get("passwordProtected") and not state.listed(name):
                    continue
                creator = str(mission.get("creatorUid") or "")
                if creator == tech_username(group) or self._was_adopted(group, mission):
                    # misja od partnera tej federacji (np. po restarcie) - tylko rejestrujemy, nie odsylamy;
                    # rekord sluzy ruchowi przychodzacemu, wychodzacy i tak sprawdza zakres
                    self._remember(state, self._record_from_ots(group, mission, None))
                    continue
                if creator.startswith(TECH_PREFIX):
                    continue  # misja z innej federacji - nie przenosimy jej dalej
                if not state.allows(name):
                    continue
                record = self._record_from_ots(group, mission, None)
                self._remember(state, record)
                try:
                    await self._send_create(group, record)
                except LinkUnavailable:
                    # bez huba lista wroci przy nastepnym odswiezeniu
                    state.records.pop(name, None)
                    return
                except RolUnsupported as exc:
                    # The record stays: the partner cannot take ROL, so the next refresh
                    # does not retry (and count) the same mission again.
                    logger.info("Group %s: link carries no ROL, mission %s not sent: %s", group, name, exc)
                    self._metrics.drop(group, "rol_unsupported", direction="out")
                except Exception:
                    logger.exception("Grupa %s: nie moge wyslac misji %s z listy", group, name)
                    state.records.pop(name, None)

    # --- kierunek przychodzacy ---

    @property
    def pending_verifications(self) -> int:
        return len(self._verify_tasks)

    async def handle_rol(self, program: fig_pb2.ROL, *, group: str | None = None) -> str | None:
        """Nigdy nie zglasza wyjatku (R7): kazdy ROL, ktorego nie da sie obsluzyc, idzie do dziennika i metryki.

        group - the group of the direct link the ROL arrived on (None = hub); its labels are then ignored.
        """
        with drop_context("in", **event_details(program)):
            return await self._handle_rol(program, group)

    async def _handle_rol(self, program: fig_pb2.ROL, bound: str | None = None) -> str | None:
        group = UNKNOWN_GROUP
        try:
            known = set(self._metrics.known_groups)
            if bound is not None:
                groups = [bound] if bound in known else []
            else:
                # the hub never reaches a direct federation's group (same set as the router)
                hub_groups = (known & self.hub_groups) - set(self.direct_labels)
                groups = incoming_groups(program, hub_groups, self.aliases)
            if not groups:
                return self._drop(UNKNOWN_GROUP, "group")
            group = groups[0]
            if len(groups) > 1:
                logger.warning("ROL z huba dla kilku grup srodowiska - odrzucam")
                return self._drop(group, "group")
            state = self._groups.get(group)
            if state is None:
                return self._drop(group, "missions_off")
            if has_own_provenance(program, self._env) or (
                    program.HasField("federateHops") and program.federateHops.currentHops > INCOMING_MAX_HOPS):
                return self._drop(group, "loop")
            try:
                parsed = parse_rol(program.program)
            except Exception as exc:  # takze RecursionError przy glebokim JSON-ie
                logger.warning("Grupa %s: nie moge odczytac ROL: %s", group, exc)
                return self._drop(group, "rol_parse")
            origin = self._sender_origin(program)
            try:
                return await self._incoming(group, state, parsed, origin)
            except MartiError as exc:
                logger.warning("Grupa %s: OTS odmowil przy ROL %s %s: %s", group, parsed.operation,
                               parsed.resource, exc)
                return self._drop(group, "marti")
        except Exception:
            logger.exception("Grupa %s: nieoczekiwany blad przy ROL", group)
            return self._drop(group, "internal")

    async def _incoming(self, group: str, state: _GroupState, parsed: RolProgram, origin: str = "") -> str | None:
        shape = classify(parsed.parameters)
        if parsed.resource == "resource" or shape == "Resource":
            logger.info("Grupa %s: ROL %s resource - pliki wchodza w etapie 2", group, parsed.operation)
            return self._drop(group, "unsupported")
        if parsed.resource != "mission":
            return self._drop(group, "rol_unsupported")
        name = parsed.parameters.get("missionName" if parsed.operation == "update" else "name")
        if name and not valid_mission_name(str(name)):
            logger.warning("Grupa %s: ROL %s mission z niedozwolona nazwa misji - odrzucam", group, parsed.operation)
            return self._drop(group, "mission_bad_name")
        if parsed.operation == "create" and shape == "MissionMetadata":
            return await self._incoming_create(group, state, parsed.parameters, origin)
        if parsed.operation == "delete":
            return await self._incoming_delete(group, state, str(parsed.parameters.get("name") or ""), origin)
        if parsed.operation == "update" and shape == "MissionUpdateDetails":
            return await self._incoming_update(group, state, parsed.parameters, origin)
        return self._drop(group, "rol_unsupported")

    async def _incoming_create(self, group: str, state: _GroupState, parameters: dict,
                               origin: str = "") -> str | None:
        name = str(parameters.get("name") or "")
        if not name:
            return self._drop(group, "rol_parse")
        if parameters.get("passwordHash"):
            return self._drop(group, "mission_password")
        tech = tech_username(group)
        existing = await state.marti.get_mission(name)
        if existing is not None:
            record = state.records.get(name)
            if (record is not None and record.owner) or (
                    record is None and (existing.get("creatorUid") == tech or self._was_adopted(group, existing))):
                if record is None:
                    await self._ensure_token(group, state, name)
                return None
            if record is None and self._adoptable(group, existing, origin):
                if existing.get("passwordProtected"):
                    return self._drop(group, "mission_password")
                self._remember(state, await self._adopt(group, state, existing))
                self._metrics.message(group, "in", MISSION_KIND)
                return None
            logger.warning("Grupa %s: partner zaklada misje %s, ktora juz istnieje lokalnie - pomijam",
                           group, name)
            return self._drop(group, "mission_name_conflict")
        description = str(parameters.get("description") or "")
        tool = str(parameters.get("tool") or "public")
        ticket = await state.marti.create_mission(
            name, creator_uid=tech, group=group, description=description, tool=tool)
        # rejestrujemy od razu: refresh i t-x-m-n nie odesla jej do huba (rozstrzygniecie z przegladu zadania 6)
        self._remember(state, MissionRecord(name, ticket.guid, tech, tool, description,
                                            ticket.token, ticket.owner))
        if origin:
            try:
                await state.marti.set_keywords(name, ticket.token, [ORIGIN_KEYWORD + origin])
            except MartiError as exc:
                # misja dziala; po zerwaniu federacji nie wroci sama do nowej (D15)
                logger.warning("Grupa %s: nie zapisalem pochodzenia misji %s: %s", group, name, exc)
        self._metrics.message(group, "in", MISSION_KIND)
        return None

    async def _ensure_token(self, group: str, state: _GroupState, name: str,
                            origin: str = "") -> MissionRecord | str | None:
        """Rekord z tokenem: subskrypcja uzytkownika technicznego daje token takze dla
        misji zalozonej przez sidecar przed restartem (rola OWNER zostala w OTS).
        None = misji nie ma w OTS; tekst = powod odrzucenia (misja z haslem)."""
        record = state.records.get(name)
        if record is None:
            mission = await state.marti.get_mission(name)
            if mission is None:
                return None
            if mission.get("passwordProtected"):
                return self._drop(group, "mission_password")
            if self._adoptable(group, mission, origin):
                record = await self._adopt(group, state, mission)
                self._remember(state, record)
            else:
                record = self._record_from_ots(group, mission, None)
        if record.token is None:
            ticket = await self._subscribe(group, state, record)
            record = replace(record, token=ticket.token, guid=record.guid or ticket.guid)
        if state.records.get(name) != record:
            self._remember(state, record)
        return record

    async def _subscribe(self, group: str, state: _GroupState, record: MissionRecord):
        """Misja po zerwanej federacji: token na pierwotnego tworce ma role OWNER (usuniecie
        przez partnera dziala). Gdy jego EUD juz nie ma, zostaje subskrypcja uzytkownika technicznego."""
        tech = tech_username(group)
        if record.owner and record.creator_uid.startswith(TECH_PREFIX) and record.creator_uid != tech:
            try:
                return await state.marti.subscribe(record.name, record.creator_uid)
            except MartiError as exc:
                logger.info("Grupa %s: subskrypcja misji %s jako %s: %s - subskrybuje jako %s",
                            group, record.name, record.creator_uid, exc, tech)
        return await state.marti.subscribe(record.name, tech)

    async def _token_call(self, group: str, state: _GroupState, name: str, action,
                          *, need_owner: bool = False, origin: str = "") -> str | None:
        """Wywoluje akcje z tokenem; po 401/403 kasuje token i ponawia raz, po 404 zapomina misje.
        Zwraca None (zrobione), "missing" (brak misji), "gone" (zniknela w trakcie) albo powod odrzucenia."""
        for attempt in (0, 1):
            if need_owner:
                record = state.records.get(name)
                if record is not None and not record.owner:
                    logger.info("Grupa %s: partner chce usunac misje %s zalozona lokalnie - odmawiam", group, name)
                    return self._drop(group, "mission_not_owner")
                if record is None:
                    mission = await state.marti.get_mission(name)
                    if mission is None:
                        return "missing"
                    if mission.get("passwordProtected"):
                        return self._drop(group, "mission_password")
                    if mission.get("creatorUid") != tech_username(group) and not self._was_adopted(group, mission) \
                            and not self._adoptable(group, mission, origin):
                        logger.info("Grupa %s: partner chce usunac misje %s zalozona lokalnie - odmawiam",
                                    group, name)
                        return self._drop(group, "mission_not_owner")
            record = await self._ensure_token(group, state, name, origin)
            if record is None:
                return "missing"
            if isinstance(record, str):
                return record
            try:
                await action(record)
                return None
            except MartiError as exc:
                if exc.status == 404:
                    logger.info("Grupa %s: misja %s zniknela z OTS - zapominam ja", group, name)
                    state.records.pop(name, None)
                    return "gone"
                if exc.status in (401, 403) and attempt == 0:
                    logger.info("Grupa %s: token misji %s odrzucony - ponawiam z nowym", group, name)
                    self._remember(state, replace(record, token=None))
                    continue
                raise

    async def _incoming_delete(self, group: str, state: _GroupState, name: str, origin: str = "") -> str | None:
        if not name:
            return self._drop(group, "rol_parse")

        async def action(record: MissionRecord) -> None:
            await state.marti.delete_mission(name, record.token, tech_username(group))

        result = await self._token_call(group, state, name, action, need_owner=True, origin=origin)
        if result in ("missing", "gone"):
            state.records.pop(name, None)
            return None
        if result is not None:
            return result
        state.records.pop(name, None)
        self._metrics.message(group, "in", MISSION_KIND)
        return None

    async def _incoming_update(self, group: str, state: _GroupState, parameters: dict,
                               origin: str = "") -> str | None:
        name = str(parameters.get("missionName") or "")
        content = parameters.get("content") if isinstance(parameters.get("content"), dict) else {}
        uids = [str(u) for u in (content.get("uids") or []) if u]
        hashes = [str(h) for h in (content.get("hashes") or []) if h]
        change_type = str(parameters.get("changeType") or "")
        if not name or change_type not in (ADD_CONTENT, REMOVE_CONTENT):
            return self._drop(group, "rol_unsupported")
        if hashes:
            logger.info("Grupa %s: pliki w misji %s - pliki wchodza w etapie 2", group, name)
            return self._drop(group, "unsupported")
        if not uids:
            return self._drop(group, "rol_unsupported")
        if len(uids) > MAX_UIDS_PER_ROL:
            logger.warning("Grupa %s: ROL dla misji %s ma %d obiektow, limit to %d - odrzucam",
                           group, name, len(uids), MAX_UIDS_PER_ROL)
            return self._drop(group, "unsupported")
        # CoT z dest mission doszedl przed ROL, gdy misji nie bylo albo nie miala grupy:
        # OTS go nie dopisal, wiec obiekty dopisuje sidecar
        write_uids = False
        if name not in state.records:
            mission = await state.marti.get_mission(name)
            if mission is None:
                reason = await self._incoming_create(group, state, {
                    "name": name, "description": parameters.get("missionDescription") or "",
                    "tool": parameters.get("missionTool") or "public"}, origin)
                if reason is not None:
                    return reason
                write_uids = True
            elif mission.get("passwordProtected"):
                return self._drop(group, "mission_password")
            elif mission.get("creatorUid") == tech_username(group) or self._was_adopted(group, mission):
                # misja od partnera zalozona (albo odzyskana) przed restartem sidecara
                self._remember(state, self._record_from_ots(group, mission, None))
            elif self._adoptable(group, mission, origin):
                self._remember(state, await self._adopt(group, state, mission))
                write_uids = True
            elif self._is_foreign(group, mission):
                logger.info("Grupa %s: partner zmienia misje %s innej federacji - odrzucam", group, name)
                return self._drop(group, "mission_foreign_federation")
        if name not in state.records:
            # partner zmienia tylko misje federowane z ta grupa
            logger.info("Grupa %s: partner zmienia misje %s, ktora nie jest federowana - odrzucam", group, name)
            return self._drop(group, "mission_unknown")
        if change_type == ADD_CONTENT and write_uids:
            async def add(record: MissionRecord) -> None:
                await state.marti.add_uids(name, record.token, uids, tech_username(group))

            try:
                result = await self._token_call(group, state, name, add, origin=origin)
            except MartiError:
                # kolejny ROL pojdzie juz sciezka strumienia zdarzen, wiec te obiekty przepadaja
                logger.warning("Grupa %s: nie dopisalem obiektow %s do misji %s", group, ", ".join(uids), name)
                raise
            if result == "missing":
                return self._drop(group, "mission_unknown")
            if result == "gone":
                logger.warning("Grupa %s: misja %s zniknela przed dopisaniem obiektow %s",
                               group, name, ", ".join(uids))
                return None
            if result is not None:
                return result
            self._metrics.message(group, "in", MISSION_KIND)
            return None
        if change_type == ADD_CONTENT:
            # Obiekt dopisze OTS, gdy CoT dojdzie strumieniem zdarzen z missionNames; tu tylko kontrola (F3).
            if len(self._verify_tasks) >= MAX_PENDING_VERIFICATIONS:
                logger.info("Grupa %s: za duzo kontroli w toku - pomijam kontrole misji %s", group, name)
            else:
                task = asyncio.create_task(self._verify_uids(group, state, name, uids))
                self._verify_tasks[task] = group
                task.add_done_callback(lambda t: self._verify_tasks.pop(t, None))
            self._metrics.message(group, "in", MISSION_KIND)
            return None

        async def action(record: MissionRecord) -> None:
            for uid in uids:
                try:
                    await state.marti.remove_uid(name, record.token, uid, tech_username(group))
                except MartiError as exc:
                    if exc.status != 404:
                        raise
                    # 404 przy usuwaniu uid to "tego obiektu juz nie ma", a nie "misji nie ma"
                    logger.info("Grupa %s: obiektu %s nie ma w misji %s", group, uid, name)

        result = await self._token_call(group, state, name, action, origin=origin)
        if result == "missing":
            return self._drop(group, "mission_unknown")
        if result == "gone":
            return None
        if result is not None:
            return result
        self._metrics.message(group, "in", MISSION_KIND)
        return None

    async def _verify_uids(self, group: str, state: _GroupState, name: str, uids: list[str]) -> None:
        try:
            await asyncio.sleep(self._verify_delay_s)
            mission = await state.marti.get_mission(name)
            present = {str(u.get("data")) for u in (mission or {}).get("uids") or [] if isinstance(u, dict)}
            for uid in uids:
                if uid not in present:
                    logger.warning("Grupa %s: obiekt %s nie doszedl do misji %s strumieniem zdarzen "
                                   "(hub nie przechowuje zdarzen)", group, uid, name)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Grupa %s: kontrola obiektow w misji %s: %s", group, name, exc)
