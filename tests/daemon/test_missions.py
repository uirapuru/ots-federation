import asyncio
from types import SimpleNamespace

import pytest

from ots_federation_daemon.proto import fig_pb2
from ots_federation_daemon.convert import parse_event
from ots_federation_daemon.hub_link import HubUnavailable
from ots_federation_daemon.marti import MartiError, MissionTicket
from ots_federation_daemon.federations import Scope
from ots_federation_daemon.metrics import Metrics
from ots_federation_daemon.missions import MissionBridge, rol_envelope
from ots_federation_daemon.rol import parse_rol

GROUP = "FED-AAAA"
TECH = "fed_FED_AAAA"
NOW = "2026-10-10T10:00:00.000Z"
LATER = "2026-10-10T10:02:00.000Z"


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class FakeMartiClient:
    """Atrapa MartiClient z pamiecia misji OTS po jednej stronie."""

    def __init__(self):
        self.missions: dict[str, dict] = {}
        self.calls: list[tuple] = []
        self.creator_uids: list[str] = []
        self.error: MartiError | None = None
        self.scripted: dict[str, list[int]] = {}  # metoda -> statusy kolejnych bledow

    def _maybe_fail(self):
        if self.error is not None:
            raise self.error

    def _scripted(self, method):
        if self.scripted.get(method):
            raise MartiError("skrypt", self.scripted[method].pop(0))

    async def get_mission(self, name):
        self.calls.append(("get", name))
        self._maybe_fail()
        return self.missions.get(name)

    async def create_mission(self, name, *, creator_uid, group, description, tool):
        self.calls.append(("create", name, creator_uid, group, description, tool))
        self._maybe_fail()
        existing = self.missions.get(name)
        if existing is not None:
            # OTS na istniejacej misji: dopisuje grupe, tworca zostaje, token na tworce, kod 200;
            # grupa juz dopisana -> IntegrityError i odpowiedz bez tokenu (MartiClient zglasza blad)
            if {"name": group} in existing.setdefault("groups", []):
                raise MartiError(f"zalozenie misji {name}: odpowiedz bez tokenu", 200)
            existing["groups"].append({"name": group})
            return MissionTicket(name, existing["guid"], f"owner-{name}", owner=False)
        self.missions[name] = {"name": name, "guid": f"guid-{name}", "creatorUid": creator_uid,
                               "description": description, "tool": tool, "passwordProtected": False, "uids": [],
                               "groups": [{"name": group}]}
        return MissionTicket(name, f"guid-{name}", f"owner-{name}", owner=True)

    async def subscribe(self, name, uid):
        self.calls.append(("subscribe", name, uid))
        self._scripted("subscribe")
        self._maybe_fail()
        return MissionTicket(name, self.missions[name]["guid"], f"sub-{name}-{uid}" if uid != TECH else f"sub-{name}",
                             owner=False)

    async def set_keywords(self, name, token, keywords):
        self.calls.append(("keywords", name, token, list(keywords)))
        self._maybe_fail()
        self.missions[name]["keywords"] = list(keywords)

    async def add_uids(self, name, token, uids, creator_uid):
        assert creator_uid.startswith("fed_")
        self.calls.append(("add_uids", name, token, list(uids)))
        self._scripted("add_uids")
        self._maybe_fail()

    async def remove_uid(self, name, token, uid, creator_uid):
        self.calls.append(("remove_uid", name, token, uid))
        self.creator_uids.append(creator_uid)
        self._scripted("remove_uid")
        self._maybe_fail()
        self.missions[name]["uids"] = [u for u in self.missions[name]["uids"] if u["data"] != uid]

    async def delete_mission(self, name, token, creator_uid):
        self.calls.append(("delete", name, token))
        self.creator_uids.append(creator_uid)
        self._scripted("delete")
        self._maybe_fail()
        self.missions.pop(name, None)


class FakeAdmin:
    def __init__(self, marti):
        self.marti = marti
        self.error = None

    async def list_missions(self):
        if self.error is not None:
            raise self.error
        return list(self.marti.missions.values())


OTHER = "FED-BBBB"  # inna, aktywna federacja tego srodowiska (w federations.json, misje wylaczone)
OLD_TECH = "fed_FED_STAR"  # uzytkownik techniczny federacji juz zerwanej


class Harness:
    def __init__(self, *, admin=True, configured=(GROUP, OTHER)):
        self.metrics = Metrics()
        self.clock = Clock()
        self.sent: list[fig_pb2.ROL] = []
        self.hub_error = None
        self.marti = FakeMartiClient()
        self.admin = FakeAdmin(self.marti) if admin else None
        self.sent_groups: list[str] = []
        self.bridge = MissionBridge("alfa", self.metrics, link_send_rol=self._send,
                                    marti_factory=lambda group, identity: self.marti,
                                    admin=self.admin, clock=self.clock, verify_delay_s=0.0,
                                    wall_clock=lambda: 1_791_626_400.0 + self.clock.now)
        self.metrics.set_groups([GROUP])
        self.bridge.hub_groups = {GROUP}
        self.bridge.set_groups({GROUP: SimpleNamespace(cert="c", key="k", ca="ca")}, {GROUP: Scope(all=True)}, configured=configured)

    async def _send(self, group, program):
        if self.hub_error is not None:
            raise self.hub_error
        self.sent.append(program)
        self.sent_groups.append(group)

    def event(self, group, sender, xml):
        return asyncio.run(self.bridge.handle_mission_event(group, sender, parse_event(xml)))

    def programs(self):
        return [parse_rol(r.program) for r in self.sent]

    def value(self, name, **labels):
        return self.metrics.registry.get_sample_value(name, labels)


def mission_event(kind, name, author="ANDROID-1", change=None, uid="evt-1"):
    change_xml = ""
    if change is not None:
        change_xml = f"<MissionChanges><MissionChange>{change}</MissionChange></MissionChanges>"
    return (f'<event version="2.0" uid="{uid}" type="{kind}" how="h-g-i-g-o" time="{NOW}" start="{NOW}" '
            f'stale="{LATER}"><point lat="0" lon="0" hae="0" ce="9999999" le="9999999"/><detail>'
            f'<mission type="CREATE" tool="public" name="{name}" guid="guid-{name}" authorUid="{author}">'
            f'{change_xml}</mission></detail></event>')


def add_content(name, uid, creator="ANDROID-1"):
    return mission_event("t-x-m-c", name, change=(
        f'<details type="a-h-G" callsign="CEL"><location lon="17.0" lat="51.1"/></details>'
        f'<contentUid>{uid}</contentUid><missionGuid>guid-{name}</missionGuid>'
        f'<creatorUid>{creator}</creatorUid><isFederatedChange>false</isFederatedChange>'
        f'<missionName>{name}</missionName><timestamp>{NOW}</timestamp><type>ADD_CONTENT</type>'))


def remove_content(name, uid):
    return mission_event("t-x-m-c", name, change=(
        f'<contentUid>{uid}</contentUid><missionGuid>guid-{name}</missionGuid><creatorUid>ANDROID-1</creatorUid>'
        f'<isFederatedChange>false</isFederatedChange><missionName>{name}</missionName>'
        f'<timestamp>{NOW}</timestamp><type>REMOVE_CONTENT</type>'))


def file_content(name):
    return mission_event("t-x-m-c", name, change=(
        '<contentResource><hash>abc</hash><name>zdjecie.jpg</name><size>10</size></contentResource>'
        f'<contentUid>f-1</contentUid><creatorUid>ANDROID-1</creatorUid><missionName>{name}</missionName>'
        f'<timestamp>{NOW}</timestamp><type>ADD_CONTENT</type>'))


def test_new_local_mission_becomes_create_mission_rol():
    h = Harness()
    h.marti.missions["op-1"] = {"name": "op-1", "guid": "guid-op-1", "creatorUid": "ANDROID-1",
                                "description": "opis", "tool": "public", "passwordProtected": False}
    assert h.event(GROUP, "OTS-NODE", mission_event("t-x-m-n", "op-1")) is None
    program = h.programs()[0]
    assert (program.operation, program.resource) == ("create", "mission")
    assert program.parameters["type"] == "MissionMetadata"
    assert program.parameters["name"] == "op-1" and program.parameters["creatorUid"] == "ANDROID-1"
    assert program.parameters["description"] == "opis" and program.parameters["guid"] == "guid-op-1"
    envelope = h.sent[0]
    assert list(envelope.federateGroups) == [GROUP]
    assert envelope.federateHops.maxHops == 1 and envelope.federateProvenance[0].federationServerId == "taklab-alfa"
    assert h.bridge.is_federated(GROUP, "op-1")
    assert h.value("fed_sidecar_messages_total", group=GROUP, direction="out", kind="mission") == 1


def test_password_protected_mission_is_not_federated():
    h = Harness()
    h.marti.missions["tajna"] = {"name": "tajna", "guid": "g", "creatorUid": "ANDROID-1", "passwordProtected": True}
    assert h.event(GROUP, "OTS-NODE", mission_event("t-x-m-n", "tajna")) == "mission_password"
    assert h.sent == [] and not h.bridge.is_federated(GROUP, "tajna")


def test_mission_missing_in_ots_is_dropped():
    h = Harness()
    assert h.event(GROUP, "OTS-NODE", mission_event("t-x-m-n", "znikla")) == "mission_unknown"


def test_add_content_uid_becomes_update_mission_rol():
    h = Harness()
    h.marti.missions["op-1"] = {"name": "op-1", "guid": "guid-op-1", "creatorUid": "ANDROID-1",
                                "description": "", "tool": "public", "passwordProtected": False}
    assert h.event(GROUP, "OTS-NODE", add_content("op-1", "marker-1")) is None
    program = h.programs()[-1]
    assert (program.operation, program.resource) == ("update", "mission")
    assert program.parameters["changeType"] == "ADD_CONTENT"
    assert program.parameters["content"]["uids"] == ["marker-1"] and program.parameters["content"]["hashes"] == []
    assert program.parameters["missionName"] == "op-1" and program.parameters["creatorUid"] == "ANDROID-1"
    assert program.parameters["missionCreatorUid"] == "ANDROID-1"
    assert program.parameters["date"] == 1_791_626_400_000  # NOW w ms od 1970


def test_same_change_published_twice_is_sent_once():
    h = Harness()
    h.marti.missions["op-1"] = {"name": "op-1", "guid": "g", "creatorUid": "A", "passwordProtected": False}
    assert h.event(GROUP, "OTS-NODE", add_content("op-1", "marker-1")) is None
    assert h.event(GROUP, "OTS-NODE", add_content("op-1", "marker-1")) == "duplicate"
    assert len(h.sent) == 2  # create + jeden update
    h.clock.now += 120
    assert h.event(GROUP, "OTS-NODE", add_content("op-1", "marker-1")) is None


def test_mission_change_made_by_sidecar_is_a_loop():
    h = Harness()
    h.marti.missions["op-1"] = {"name": "op-1", "guid": "g", "creatorUid": "A", "passwordProtected": False}
    assert h.event(GROUP, TECH, add_content("op-1", "marker-1")) == "loop"
    assert h.event(GROUP, "OTS-NODE", add_content("op-1", "marker-2", creator=TECH)) == "loop"
    assert h.event(GROUP, "OTS-NODE", mission_event("t-x-m-n", "op-1", author=TECH)) == "loop"
    assert h.sent == []


def test_remove_content_and_delete_mission_rols():
    h = Harness()
    h.marti.missions["op-1"] = {"name": "op-1", "guid": "g", "creatorUid": "A", "passwordProtected": False}
    assert h.event(GROUP, "OTS-NODE", mission_event("t-x-m-n", "op-1")) is None
    assert h.event(GROUP, "OTS-NODE", remove_content("op-1", "marker-1")) is None
    assert h.programs()[-1].parameters["changeType"] == "REMOVE_CONTENT"
    assert h.event(GROUP, "OTS-NODE", mission_event("t-x-m-d", "op-1")) is None
    program = h.programs()[-1]
    assert (program.operation, program.resource) == ("delete", "mission")
    assert program.parameters["name"] == "op-1"
    assert not h.bridge.is_federated(GROUP, "op-1")


def test_file_change_is_unsupported_in_this_stage():
    h = Harness()
    h.marti.missions["op-1"] = {"name": "op-1", "guid": "g", "creatorUid": "A", "passwordProtected": False}
    assert h.event(GROUP, "OTS-NODE", file_content("op-1")) == "unsupported"
    assert h.sent == []


def test_group_without_missions_flag_is_ignored():
    h = Harness()
    h.bridge.set_groups({}, {})
    assert h.event(GROUP, "OTS-NODE", mission_event("t-x-m-n", "op-1")) == "missions_off"


def test_hub_unavailable_propagates_from_bridge():
    h = Harness()
    h.marti.missions["op-1"] = {"name": "op-1", "guid": "g", "creatorUid": "A", "passwordProtected": False}
    h.hub_error = HubUnavailable("brak")
    with pytest.raises(HubUnavailable):
        h.event(GROUP, "OTS-NODE", mission_event("t-x-m-n", "op-1"))


def test_marti_error_is_dropped_as_marti():
    h = Harness()
    h.marti.error = MartiError("awaria", 500)
    assert h.event(GROUP, "OTS-NODE", mission_event("t-x-m-n", "op-1")) == "marti"
    assert h.value("fed_sidecar_dropped_total", group=GROUP, reason="marti") == 1


def test_refresh_sends_create_for_missions_unknown_to_bridge():
    h = Harness()
    h.marti.missions["op-1"] = {"name": "op-1", "guid": "g1", "creatorUid": "A", "passwordProtected": False,
                                "description": "", "tool": "public"}
    h.marti.missions["tajna"] = {"name": "tajna", "guid": "g2", "creatorUid": "A", "passwordProtected": True}
    asyncio.run(h.bridge.refresh())
    assert [p.parameters["name"] for p in h.programs()] == ["op-1"]
    asyncio.run(h.bridge.refresh())
    assert len(h.sent) == 1


def test_refresh_without_admin_or_with_error_does_nothing():
    h = Harness(admin=False)
    asyncio.run(h.bridge.refresh())
    h = Harness()
    h.admin.error = MartiError("brak", 503)
    asyncio.run(h.bridge.refresh())
    assert h.sent == []


def test_rol_envelope_shape():
    program = rol_envelope("delete mission\n{};", GROUP, "alfa")
    assert program.program.startswith("delete mission") and list(program.federateGroups) == [GROUP]
    assert program.federateHops.currentHops == 0 and program.federateProvenance[0].federationServerName == "fed-alfa"


def test_delete_of_unfederated_or_password_mission_sends_nothing():
    h = Harness()
    h.marti.missions["tajna"] = {"name": "tajna", "guid": "g", "creatorUid": "A", "passwordProtected": True}
    assert h.event(GROUP, "OTS-NODE", mission_event("t-x-m-d", "tajna")) == "mission_unknown"
    assert h.event(GROUP, "OTS-NODE", mission_event("t-x-m-d", "obca")) == "mission_unknown"
    assert h.sent == []
    assert h.value("fed_sidecar_dropped_total", group=GROUP, reason="mission_unknown") == 2


def test_create_is_resent_after_hub_unavailable():
    h = Harness()
    h.marti.missions["op-1"] = {"name": "op-1", "guid": "g", "creatorUid": "A", "passwordProtected": False}
    h.hub_error = HubUnavailable("brak")
    with pytest.raises(HubUnavailable):
        h.event(GROUP, "OTS-NODE", mission_event("t-x-m-n", "op-1"))
    assert not h.bridge.is_federated(GROUP, "op-1")
    h.hub_error = None
    assert h.event(GROUP, "OTS-NODE", mission_event("t-x-m-n", "op-1")) is None
    assert [p.operation for p in h.programs()] == ["create"]


def test_update_is_resent_after_hub_unavailable():
    h = Harness()
    h.marti.missions["op-1"] = {"name": "op-1", "guid": "g", "creatorUid": "A", "passwordProtected": False}
    h.hub_error = HubUnavailable("brak")
    with pytest.raises(HubUnavailable):
        h.event(GROUP, "OTS-NODE", add_content("op-1", "marker-1"))
    h.hub_error = None
    assert h.event(GROUP, "OTS-NODE", add_content("op-1", "marker-1")) is None
    assert [p.operation for p in h.programs()] == ["create", "update"]


def test_refresh_skips_missions_created_by_technical_user():
    h = Harness()
    h.marti.missions["z-huba"] = {"name": "z-huba", "guid": "g", "creatorUid": "fed_FED_BBBB",
                                  "passwordProtected": False}
    asyncio.run(h.bridge.refresh())
    assert h.sent == []


def test_change_of_unknown_mission_sends_create_before_update():
    h = Harness()
    h.marti.missions["op-1"] = {"name": "op-1", "guid": "g", "creatorUid": "A", "description": "",
                                "tool": "public", "passwordProtected": False}
    assert h.event(GROUP, "OTS-NODE", add_content("op-1", "marker-1")) is None
    assert [(p.operation, p.resource) for p in h.programs()] == [("create", "mission"), ("update", "mission")]
    assert h.bridge.is_federated(GROUP, "op-1")


# --- kierunek przychodzacy (zadanie 7) ---

def incoming(operation, resource, parameters, *, groups=(GROUP,), provenance="taklab-bravo"):
    from ots_federation_daemon.rol import build_rol
    ids = [provenance] if isinstance(provenance, str) else list(provenance)
    return fig_pb2.ROL(program=build_rol(operation, resource, parameters), federateGroups=list(groups),
                       federateHops=fig_pb2.FederateHops(maxHops=1, currentHops=1),
                       federateProvenance=[fig_pb2.FederateProvenance(federationServerId=i) for i in ids])


def metadata(name, **extra):
    from ots_federation_daemon.rol import mission_metadata
    return mission_metadata(name=name, creator_uid="ANDROID-9", description="od partnera", tool="public",
                            guid=f"remote-{name}", **extra)


def update(name, change_type, uids=(), hashes=()):
    from ots_federation_daemon.rol import mission_update
    return mission_update(mission_name=name, change_type=change_type, creator_uid="ANDROID-9", uids=list(uids),
                          hashes=list(hashes), mission_creator_uid="ANDROID-9", mission_tool="public",
                          mission_description="od partnera", date_ms=1_760_090_400_000)


def run_rol(h, program, *, group=None):
    async def scenario():
        reason = await h.bridge.handle_rol(program, group=group)
        while h.bridge.pending_verifications:
            await asyncio.sleep(0.01)
        return reason
    return asyncio.run(scenario())


def test_create_mission_from_partner_creates_it_in_ots_with_tech_owner():
    h = Harness()
    assert run_rol(h, incoming("create", "mission", metadata("op-2"))) is None
    assert ("create", "op-2", TECH, GROUP, "od partnera", "public") in h.marti.calls
    assert h.bridge.is_federated(GROUP, "op-2")
    assert h.value("fed_sidecar_messages_total", group=GROUP, direction="in", kind="mission") == 1
    assert run_rol(h, incoming("create", "mission", metadata("op-2"))) is None
    assert [c for c in h.marti.calls if c[0] == "create"] == [("create", "op-2", TECH, GROUP, "od partnera", "public")]


def test_partner_mission_is_never_sent_back_out():
    h = Harness()
    run_rol(h, incoming("create", "mission", metadata("op-2")))
    asyncio.run(h.bridge.refresh())
    assert h.sent == []
    assert h.event(GROUP, TECH, mission_event("t-x-m-n", "op-2", author=TECH)) == "loop"
    assert h.sent == []


def test_create_for_existing_local_mission_is_a_conflict():
    h = Harness()
    h.marti.missions["op-1"] = {"name": "op-1", "guid": "g", "creatorUid": "ANDROID-1", "passwordProtected": False}
    assert run_rol(h, incoming("create", "mission", metadata("op-1"))) == "mission_name_conflict"
    assert not any(c[0] == "create" for c in h.marti.calls)


def test_create_with_password_hash_is_refused():
    h = Harness()
    assert run_rol(h, incoming("create", "mission", metadata("op-3") | {"passwordHash": "$2b$x"})) == "mission_password"


def test_update_for_unknown_mission_creates_it_then_writes_uids():
    """CoT z dest mission doszedl, zanim misja powstala, wiec OTS go do niej nie dopisal."""
    h = Harness()
    assert run_rol(h, incoming("update", "mission", update("op-4", "ADD_CONTENT", uids=["m-1"]))) is None
    assert any(c[0] == "create" and c[1] == "op-4" for c in h.marti.calls)
    assert h.marti.calls[-1] == ("add_uids", "op-4", "owner-op-4", ["m-1"])


def test_update_before_cot_logs_missing_uid_without_error(caplog):
    h = Harness()
    h.marti.missions["op-5"] = {"name": "op-5", "guid": "g", "creatorUid": TECH, "passwordProtected": False, "uids": []}
    assert run_rol(h, incoming("update", "mission", update("op-5", "ADD_CONTENT", uids=["m-9"]))) is None
    assert h.value("fed_sidecar_dropped_total", group=GROUP, reason="internal") is None
    assert "m-9" in caplog.text
    assert [c for c in h.marti.calls if c[0] == "get"] == [("get", "op-5"), ("get", "op-5")]  # bez ponowien


def test_remove_content_uses_subscription_token_for_local_mission():
    h = Harness()
    h.marti.missions["op-6"] = {"name": "op-6", "guid": "g", "creatorUid": "ANDROID-1", "passwordProtected": False,
                                "uids": [{"data": "m-1"}]}
    asyncio.run(h.bridge.refresh())  # misja lokalna federowana z ta grupa
    assert run_rol(h, incoming("update", "mission", update("op-6", "REMOVE_CONTENT", uids=["m-1"]))) is None
    assert ("subscribe", "op-6", TECH) in h.marti.calls
    assert ("remove_uid", "op-6", "sub-op-6", "m-1") in h.marti.calls
    assert h.marti.creator_uids == [TECH]
    assert h.marti.missions["op-6"]["uids"] == []


def test_delete_only_missions_created_by_sidecar():
    h = Harness()
    run_rol(h, incoming("create", "mission", metadata("op-7")))
    assert run_rol(h, incoming("delete", "mission", {"type": "MissionMetadata", "name": "op-7", "creatorUid": "ANDROID-9"})) is None
    assert "op-7" not in h.marti.missions
    h.marti.missions["op-8"] = {"name": "op-8", "guid": "g", "creatorUid": "ANDROID-1", "passwordProtected": False}
    run_rol(h, incoming("update", "mission", update("op-8", "ADD_CONTENT", uids=["x"])))
    assert run_rol(h, incoming("delete", "mission", {"type": "MissionMetadata", "name": "op-8", "creatorUid": "ANDROID-9"})) == "mission_not_owner"
    assert "op-8" in h.marti.missions


def test_delete_after_restart_relies_on_creator_uid():
    h = Harness()
    h.marti.missions["op-9"] = {"name": "op-9", "guid": "g", "creatorUid": TECH, "passwordProtected": False}
    assert run_rol(h, incoming("delete", "mission", {"type": "MissionMetadata", "name": "op-9", "creatorUid": "ANDROID-9"})) is None
    assert ("subscribe", "op-9", TECH) in h.marti.calls and "op-9" not in h.marti.missions


@pytest.mark.parametrize("program, reason", [
    (incoming("create", "mission", metadata("x"), groups=("FED-ZZZZ",)), "group"),
    (incoming("create", "mission", metadata("x"), groups=(GROUP, "FED-BBBB")), "group"),
    (incoming("create", "mission", metadata("x"), provenance="taklab-alfa"), "loop"),
    (fig_pb2.ROL(program="create mission\nnie json;", federateGroups=[GROUP]), "rol_parse"),
    (fig_pb2.ROL(program="create mission\n" + "[" * 100000 + ";", federateGroups=[GROUP]), "rol_parse"),
    (incoming("assign", "mission", {"missionName": "x", "parentMissionName": "y"}), "rol_unsupported"),
    (incoming("create", "resource", {"hash": "abc", "name": "f.jpg"}), "unsupported"),
    (incoming("update", "mission", update("x", "ADD_CONTENT", hashes=["abc"])), "unsupported"),
])
def test_incoming_rol_rejections(program, reason):
    h = Harness()
    h.metrics.set_groups([GROUP, "FED-BBBB"])
    h.bridge.hub_groups = {GROUP, "FED-BBBB"}
    assert run_rol(h, program) == reason
    assert h.marti.calls == []


def test_rol_for_group_without_missions_flag_is_dropped():
    h = Harness()
    h.bridge.set_groups({}, {})
    assert run_rol(h, incoming("create", "mission", metadata("x"))) == "missions_off"


def test_marti_failure_on_incoming_is_dropped_as_marti():
    h = Harness()
    h.marti.error = MartiError("awaria", 500)
    assert run_rol(h, incoming("create", "mission", metadata("x"))) == "marti"


def test_partner_cannot_adopt_password_protected_local_mission():
    h = Harness()
    h.marti.missions["tajna"] = {"name": "tajna", "guid": "g", "creatorUid": "ANDROID-1",
                                 "passwordProtected": True, "uids": [{"data": "m-1"}]}
    assert run_rol(h, incoming("update", "mission", update("tajna", "REMOVE_CONTENT", uids=["m-1"]))) == "mission_password"
    assert run_rol(h, incoming("delete", "mission", {"type": "MissionMetadata", "name": "tajna",
                                                     "creatorUid": "ANDROID-9"})) == "mission_password"
    assert not [c for c in h.marti.calls if c[0] in ("subscribe", "remove_uid", "delete")]
    assert not h.bridge.is_federated(GROUP, "tajna")
    change = ('<contentUid>m-1</contentUid><type>ADD_CONTENT</type><creatorUid>ANDROID-1</creatorUid>'
              f'<timestamp>{NOW}</timestamp>')
    assert h.event(GROUP, "ANDROID-1", mission_event("t-x-m-c", "tajna", change=change)) == "mission_password"
    assert h.event(GROUP, "ANDROID-1", mission_event("t-x-m-d", "tajna")) == "mission_unknown"
    assert h.sent == []


def test_delete_of_local_mission_refused_before_subscribing():
    h = Harness()
    h.marti.missions["lok"] = {"name": "lok", "guid": "g", "creatorUid": "ANDROID-1", "passwordProtected": False}
    assert run_rol(h, incoming("delete", "mission", {"type": "MissionMetadata", "name": "lok",
                                                     "creatorUid": "ANDROID-9"})) == "mission_not_owner"
    assert not any(c[0] == "subscribe" for c in h.marti.calls)


def test_rol_with_too_many_uids_is_dropped_without_calls(caplog):
    h = Harness()
    uids = [f"m-{i}" for i in range(101)]
    assert run_rol(h, incoming("update", "mission", update("op-x", "ADD_CONTENT", uids=uids))) == "unsupported"
    assert h.marti.calls == []
    assert "limit" in caplog.text


def test_one_verification_task_and_one_get_per_rol():
    h = Harness()
    h.marti.missions["op-v"] = {"name": "op-v", "guid": "g", "creatorUid": TECH, "passwordProtected": False, "uids": []}

    async def scenario():
        await h.bridge.handle_rol(incoming("update", "mission", update("op-v", "ADD_CONTENT", uids=["a", "b", "c"])))
        seen = h.bridge.pending_verifications
        while h.bridge.pending_verifications:
            await asyncio.sleep(0.01)
        return seen
    assert asyncio.run(scenario()) == 1
    assert [c for c in h.marti.calls if c[0] == "get"] == [("get", "op-v"), ("get", "op-v")]


def test_stale_token_is_refreshed_once():
    h = Harness()
    run_rol(h, incoming("create", "mission", metadata("op-t")))
    h.marti.scripted["delete"] = [403]
    assert run_rol(h, incoming("delete", "mission", {"type": "MissionMetadata", "name": "op-t",
                                                     "creatorUid": "ANDROID-9"})) is None
    assert [c[0] for c in h.marti.calls if c[0] in ("subscribe", "delete")] == ["delete", "subscribe", "delete"]
    assert "op-t" not in h.marti.missions


def test_repeated_403_is_dropped_as_marti():
    h = Harness()
    run_rol(h, incoming("create", "mission", metadata("op-t")))
    h.marti.scripted["delete"] = [403, 403]
    assert run_rol(h, incoming("delete", "mission", {"type": "MissionMetadata", "name": "op-t",
                                                     "creatorUid": "ANDROID-9"})) == "marti"


def test_404_on_delete_forgets_the_mission():
    h = Harness()
    run_rol(h, incoming("create", "mission", metadata("op-g")))
    h.marti.scripted["delete"] = [404]
    assert run_rol(h, incoming("delete", "mission", {"type": "MissionMetadata", "name": "op-g",
                                                     "creatorUid": "ANDROID-9"})) is None
    assert not h.bridge.is_federated(GROUP, "op-g")


def test_disabling_group_cancels_its_verifications():
    h = Harness()
    h.marti.missions["op-c"] = {"name": "op-c", "guid": "g", "creatorUid": TECH, "passwordProtected": False, "uids": []}
    h.bridge._verify_delay_s = 3600.0

    async def scenario():
        await h.bridge.handle_rol(incoming("update", "mission", update("op-c", "ADD_CONTENT", uids=["a"])))
        assert h.bridge.pending_verifications == 1
        h.bridge.set_groups({}, {})
        await asyncio.sleep(0.01)
        return h.bridge.pending_verifications
    assert asyncio.run(scenario()) == 0
    assert [c for c in h.marti.calls if c[0] == "get"] == [("get", "op-c")]


def test_close_cancels_pending_verifications():
    h = Harness()
    h.marti.missions["op-c"] = {"name": "op-c", "guid": "g", "creatorUid": TECH, "passwordProtected": False, "uids": []}
    h.bridge._verify_delay_s = 3600.0

    async def scenario():
        await h.bridge.handle_rol(incoming("update", "mission", update("op-c", "ADD_CONTENT", uids=["a"])))
        await h.bridge.close()
        return h.bridge.pending_verifications
    assert asyncio.run(scenario()) == 0


def test_404_on_remove_uid_keeps_the_mission_and_continues():
    h = Harness()
    run_rol(h, incoming("create", "mission", metadata("op-r")))
    h.marti.missions["op-r"]["uids"] = [{"data": "b"}]
    h.marti.scripted["remove_uid"] = [404]
    assert run_rol(h, incoming("update", "mission", update("op-r", "REMOVE_CONTENT", uids=["a", "b"]))) is None
    assert h.bridge.is_federated(GROUP, "op-r")
    assert [c[3] for c in h.marti.calls if c[0] == "remove_uid"] == ["a", "b"]
    assert h.marti.missions["op-r"]["uids"] == []


def test_refresh_forgets_mission_that_got_a_password():
    h = Harness()
    h.marti.missions["op-p"] = {"name": "op-p", "guid": "g", "creatorUid": "ANDROID-1", "passwordProtected": False}
    asyncio.run(h.bridge.refresh())
    assert h.bridge.is_federated(GROUP, "op-p")
    h.sent.clear()
    h.marti.missions["op-p"]["passwordProtected"] = True
    asyncio.run(h.bridge.refresh())
    assert not h.bridge.is_federated(GROUP, "op-p")
    assert h.sent == []
    change = ('<contentUid>m-1</contentUid><type>ADD_CONTENT</type><creatorUid>ANDROID-1</creatorUid>'
              f'<timestamp>{NOW}</timestamp>')
    assert h.event(GROUP, "ANDROID-1", mission_event("t-x-m-c", "op-p", change=change)) == "mission_password"
    assert h.sent == []


# --- po restarcie sidecara (przeglad koncowy I1) ---

def partner_mission(name, creator=TECH):
    return {"name": name, "guid": f"g-{name}", "creatorUid": creator, "description": "od partnera",
            "tool": "public", "passwordProtected": False, "uids": []}


def delete_rol(name):
    return incoming("delete", "mission", {"type": "MissionMetadata", "name": name, "creatorUid": "ANDROID-9"})


def test_refresh_after_restart_registers_partner_mission_without_sending():
    h = Harness()
    h.marti.missions["z-partnera"] = partner_mission("z-partnera")
    asyncio.run(h.bridge.refresh())
    assert h.sent == []
    assert h.bridge.is_federated(GROUP, "z-partnera")
    asyncio.run(h.bridge.refresh())
    assert h.sent == []
    assert run_rol(h, delete_rol("z-partnera")) is None
    assert "z-partnera" not in h.marti.missions


def test_add_content_after_restart_registers_partner_mission_without_create():
    h = Harness()
    h.marti.missions["z-partnera"] = partner_mission("z-partnera")
    assert run_rol(h, incoming("update", "mission", update("z-partnera", "ADD_CONTENT", uids=["m-1"]))) is None
    assert h.bridge.is_federated(GROUP, "z-partnera")
    assert not any(c[0] == "create" for c in h.marti.calls)
    assert h.sent == []
    assert run_rol(h, delete_rol("z-partnera")) is None
    assert "z-partnera" not in h.marti.missions


def test_local_change_to_partner_mission_after_restart_sends_update_only():
    h = Harness()
    h.marti.missions["z-partnera"] = partner_mission("z-partnera")
    assert h.event(GROUP, "OTS-NODE", add_content("z-partnera", "marker-1")) is None
    assert [(p.operation, p.resource) for p in h.programs()] == [("update", "mission")]
    assert h.programs()[0].parameters["missionCreatorUid"] == TECH
    assert h.bridge.is_federated(GROUP, "z-partnera")
    assert h.value("fed_sidecar_dropped_total", group=GROUP, reason="mission_name_conflict") is None
    assert run_rol(h, delete_rol("z-partnera")) is None
    assert "z-partnera" not in h.marti.missions


def test_new_mission_event_for_partner_mission_after_restart_sends_nothing():
    h = Harness()
    h.marti.missions["z-partnera"] = partner_mission("z-partnera")
    assert h.event(GROUP, "OTS-NODE", mission_event("t-x-m-n", "z-partnera")) is None
    assert h.sent == [] and h.bridge.is_federated(GROUP, "z-partnera")


# --- misje innej federacji (przeglad koncowy I2) ---

def test_local_change_to_mission_of_another_federation_is_not_sent():
    h = Harness()
    h.marti.missions["z-innej"] = partner_mission("z-innej", creator="fed_FED_BBBB")
    assert h.event(GROUP, "OTS-NODE", add_content("z-innej", "marker-1")) == "mission_foreign_federation"
    assert h.event(GROUP, "OTS-NODE", mission_event("t-x-m-n", "z-innej")) == "mission_foreign_federation"
    assert h.sent == [] and not h.bridge.is_federated(GROUP, "z-innej")
    assert h.value("fed_sidecar_dropped_total", group=GROUP, reason="mission_foreign_federation") == 2


def test_partner_cannot_remove_content_from_mission_of_another_federation():
    h = Harness()
    h.marti.missions["z-innej"] = partner_mission("z-innej", creator="fed_FED_BBBB")
    h.marti.missions["z-innej"]["uids"] = [{"data": "m-1"}]
    for change_type in ("REMOVE_CONTENT", "ADD_CONTENT"):
        assert run_rol(h, incoming("update", "mission", update("z-innej", change_type, uids=["m-1"]))) \
            == "mission_foreign_federation"
    assert not [c for c in h.marti.calls if c[0] in ("subscribe", "remove_uid", "create")]
    assert h.marti.missions["z-innej"]["uids"] == [{"data": "m-1"}]
    assert not h.bridge.is_federated(GROUP, "z-innej")


def test_partner_cannot_remove_content_from_unfederated_local_mission():
    h = Harness()
    h.marti.missions["lok"] = {"name": "lok", "guid": "g", "creatorUid": "ANDROID-1", "passwordProtected": False,
                               "uids": [{"data": "m-1"}]}
    assert run_rol(h, incoming("update", "mission", update("lok", "REMOVE_CONTENT", uids=["m-1"]))) == "mission_unknown"
    assert not [c for c in h.marti.calls if c[0] in ("subscribe", "remove_uid")]
    assert h.marti.missions["lok"]["uids"] == [{"data": "m-1"}]


def test_refresh_stops_sending_when_group_is_disabled_mid_pass():
    # I3: wylaczenie misji w trakcie przebiegu konczy wysylanie
    h = Harness()
    for name in ("op-a", "op-b", "op-c"):
        h.marti.missions[name] = {"name": name, "guid": name, "creatorUid": "ANDROID-1", "passwordProtected": False}

    async def send_then_disable(group, program):
        h.sent.append(program)
        h.bridge.set_groups({}, {})

    h.bridge._link_send_rol = send_then_disable
    asyncio.run(h.bridge.refresh())
    assert len(h.sent) == 1


# --- nazwa misji od partnera (przeglad koncowy M1) ---

BAD_NAMES = [".", "..", "a/subscription", "a\\b", "a\nb", "a\x00b", "a\x7fb", "x" * 256]


@pytest.mark.parametrize("name", BAD_NAMES)
def test_bad_mission_name_from_partner_is_dropped_without_marti_calls(name):
    h = Harness()
    programs = [incoming("create", "mission", metadata(name)),
                incoming("update", "mission", update(name, "ADD_CONTENT", uids=["m-1"])),
                incoming("update", "mission", update(name, "REMOVE_CONTENT", uids=["m-1"])),
                incoming("delete", "mission", {"type": "MissionMetadata", "name": name, "creatorUid": "ANDROID-9"})]
    for program in programs:
        assert run_rol(h, program) == "mission_bad_name"
    assert h.marti.calls == []
    assert h.value("fed_sidecar_dropped_total", group=GROUP, reason="mission_bad_name") == len(programs)


def test_longest_allowed_mission_name_is_accepted():
    h = Harness()
    assert run_rol(h, incoming("create", "mission", metadata("x" * 255))) is None


# --- misje po zerwanej federacji wracaja po ponownym link (decyzja usera 12 X, D15) ---

PARTNER = "taklab-bravo"  # nadawca w incoming() domyslnie


def orphan_mission(name, groups=(), origin=PARTNER):
    """Misja od partnera z federacji juz zerwanej: tworca fed_ grupy, ktorej nie ma w federations.json."""
    return partner_mission(name, creator=OLD_TECH) | {
        "groups": [{"name": g} for g in groups], "keywords": [f"taklab-origin:{origin}"] if origin else []}


def test_mission_created_for_partner_records_its_origin():
    h = Harness()
    run_rol(h, incoming("create", "mission", metadata("op-2")))
    assert ("keywords", "op-2", "owner-op-2", ["taklab-origin:taklab-bravo"]) in h.marti.calls


def test_keyword_failure_does_not_fail_mission_creation(caplog):
    h = Harness()

    async def failing(name, token, keywords):
        raise MartiError("awaria", 500)
    h.marti.set_keywords = failing
    assert run_rol(h, incoming("create", "mission", metadata("op-2"))) is None
    assert h.bridge.is_federated(GROUP, "op-2")
    assert "pochodzenia" in caplog.text


def test_partner_create_adopts_orphan_mission_into_new_group():
    h = Harness()
    h.marti.missions["stara"] = orphan_mission("stara")
    assert run_rol(h, incoming("create", "mission", metadata("stara"))) is None
    assert [c for c in h.marti.calls if c[0] == "create"] == [("create", "stara", TECH, GROUP, "od partnera", "public")]
    assert h.marti.missions["stara"]["groups"] == [{"name": GROUP}]
    assert h.marti.missions["stara"]["creatorUid"] == OLD_TECH
    assert h.bridge.is_federated(GROUP, "stara")
    assert h.value("fed_sidecar_dropped_total", group=GROUP, reason="mission_name_conflict") is None
    assert h.value("fed_sidecar_messages_total", group=GROUP, direction="in", kind="mission") == 1
    assert run_rol(h, incoming("create", "mission", metadata("stara"))) is None
    assert len([c for c in h.marti.calls if c[0] == "create"]) == 1


def test_orphan_from_another_partner_is_not_adopted():
    h = Harness()
    h.marti.missions["stara"] = orphan_mission("stara", origin="taklab-charlie")
    assert run_rol(h, incoming("create", "mission", metadata("stara"))) == "mission_name_conflict"
    assert run_rol(h, incoming("update", "mission", update("stara", "ADD_CONTENT", uids=["m-1"]))) \
        == "mission_foreign_federation"
    assert run_rol(h, delete_rol("stara")) == "mission_not_owner"
    assert not any(c[0] in ("create", "delete") for c in h.marti.calls)
    assert "stara" in h.marti.missions


def test_orphan_without_origin_keyword_is_not_adopted():
    h = Harness()
    h.marti.missions["stara"] = orphan_mission("stara", origin=None)
    assert run_rol(h, incoming("create", "mission", metadata("stara"))) == "mission_name_conflict"


def test_orphan_already_back_in_another_federation_is_not_adopted_again():
    h = Harness()
    h.marti.missions["stara"] = orphan_mission("stara", groups=(OTHER,))
    assert run_rol(h, incoming("create", "mission", metadata("stara"))) == "mission_name_conflict"
    assert run_rol(h, incoming("update", "mission", update("stara", "ADD_CONTENT", uids=["m-1"]))) \
        == "mission_foreign_federation"
    assert not any(c[0] == "create" for c in h.marti.calls)


def test_partner_create_for_password_protected_orphan_reports_password():
    h = Harness()
    h.marti.missions["stara"] = orphan_mission("stara") | {"passwordProtected": True}
    assert run_rol(h, incoming("create", "mission", metadata("stara"))) == "mission_password"
    assert not any(c[0] == "create" for c in h.marti.calls)


def test_partner_delete_removes_adopted_orphan_with_owner_token():
    h = Harness()
    h.marti.missions["stara"] = orphan_mission("stara")
    run_rol(h, incoming("create", "mission", metadata("stara")))
    assert run_rol(h, delete_rol("stara")) is None
    assert ("delete", "stara", "owner-stara") in h.marti.calls
    assert "stara" not in h.marti.missions


@pytest.mark.parametrize("change_type", ["ADD_CONTENT", "REMOVE_CONTENT"])
def test_partner_update_adopts_orphan_mission(change_type):
    h = Harness()
    h.marti.missions["stara"] = orphan_mission("stara")
    h.marti.missions["stara"]["uids"] = [{"data": "m-1"}]
    assert run_rol(h, incoming("update", "mission", update("stara", change_type, uids=["m-1"]))) is None
    assert ("create", "stara", TECH, GROUP, "od partnera", "public") in h.marti.calls
    assert h.bridge.is_federated(GROUP, "stara")
    assert h.value("fed_sidecar_dropped_total", group=GROUP, reason="mission_foreign_federation") is None
    if change_type == "REMOVE_CONTENT":
        assert ("remove_uid", "stara", "owner-stara", "m-1") in h.marti.calls


HUB_ID = "3be05008ff4d4c918eab5f30f2e74acd-LB3IZMw2"  # hub dopisuje wlasne pochodzenie przed nadawca


def test_origin_keyword_names_sender_not_hub():
    h = Harness()
    assert run_rol(h, incoming("create", "mission", metadata("op-1"), provenance=[HUB_ID, PARTNER])) is None
    assert h.marti.missions["op-1"]["keywords"] == [f"taklab-origin:{PARTNER}"]


def test_hub_only_provenance_writes_no_origin_and_does_not_adopt():
    h = Harness()
    assert run_rol(h, incoming("create", "mission", metadata("op-1"), provenance=[HUB_ID])) is None
    assert "keywords" not in h.marti.missions["op-1"]
    h.marti.missions["stara"] = orphan_mission("stara") | {"keywords": [f"taklab-origin:{HUB_ID}"]}
    assert run_rol(h, incoming("update", "mission", update("stara", "ADD_CONTENT", uids=["m-1"]),
                               provenance=[HUB_ID])) == "mission_foreign_federation"


def test_adoption_reads_sender_behind_hub_provenance():
    h = Harness()
    h.marti.missions["stara"] = orphan_mission("stara")
    assert run_rol(h, incoming("update", "mission", update("stara", "ADD_CONTENT", uids=["m-1"]),
                               provenance=[HUB_ID, PARTNER])) is None
    assert h.bridge.is_federated(GROUP, "stara")


def test_partner_add_to_orphan_writes_uids_itself():
    """CoT z dest mission dochodzi, zanim misja wroci do grupy, wiec OTS go do misji nie dopisuje."""
    h = Harness()
    h.marti.missions["stara"] = orphan_mission("stara")
    assert run_rol(h, incoming("update", "mission", update("stara", "ADD_CONTENT", uids=["m-1", "m-2"]))) is None
    assert ("add_uids", "stara", "owner-stara", ["m-1", "m-2"]) in h.marti.calls


def test_failed_uid_write_after_adoption_is_logged_and_dropped(caplog):
    h = Harness()
    h.marti.missions["stara"] = orphan_mission("stara")
    h.marti.scripted["add_uids"] = [500]
    assert run_rol(h, incoming("update", "mission", update("stara", "ADD_CONTENT", uids=["m-1"]))) == "marti"
    assert "m-1" in caplog.text
    assert h.value("fed_sidecar_messages_total", group=GROUP, direction="in", kind="mission") is None


def test_uid_write_on_vanished_mission_is_not_counted():
    h = Harness()
    h.marti.missions["stara"] = orphan_mission("stara")
    h.marti.scripted["add_uids"] = [404]
    run_rol(h, incoming("update", "mission", update("stara", "ADD_CONTENT", uids=["m-1"])))
    assert h.value("fed_sidecar_messages_total", group=GROUP, direction="in", kind="mission") is None


def test_partner_add_to_federated_mission_leaves_uids_to_event_stream():
    h = Harness()
    h.marti.missions["stara"] = orphan_mission("stara", groups=(GROUP,))
    assert run_rol(h, incoming("update", "mission", update("stara", "ADD_CONTENT", uids=["m-1"]))) is None
    assert not any(c[0] == "add_uids" for c in h.marti.calls)


def test_partner_delete_of_orphan_adopts_and_deletes():
    h = Harness()
    h.marti.missions["stara"] = orphan_mission("stara")
    assert run_rol(h, delete_rol("stara")) is None
    assert ("delete", "stara", "owner-stara") in h.marti.calls
    assert "stara" not in h.marti.missions


def test_local_change_does_not_adopt_orphan():
    """Zmiana lokalna nie odzyskuje misji: inaczej trafilaby do kazdej federacji z misjami."""
    h = Harness()
    h.marti.missions["stara"] = orphan_mission("stara")
    assert h.event(GROUP, "OTS-NODE", add_content("stara", "marker-1")) == "mission_foreign_federation"
    assert h.sent == [] and not h.bridge.is_federated(GROUP, "stara")
    assert not any(c[0] == "create" for c in h.marti.calls)


def test_local_change_to_adopted_orphan_after_restart_sends_update_only():
    h = Harness()
    h.marti.missions["stara"] = orphan_mission("stara", groups=(GROUP,))
    assert h.event(GROUP, "OTS-NODE", add_content("stara", "marker-1")) is None
    assert [(p.operation, p.resource) for p in h.programs()] == [("update", "mission")]
    assert h.programs()[0].parameters["missionCreatorUid"] == OLD_TECH
    assert not any(c[0] == "create" for c in h.marti.calls)


def test_mission_of_configured_group_with_missions_off_stays_foreign():
    h = Harness()
    h.marti.missions["z-innej"] = partner_mission("z-innej", creator="fed_FED_BBBB") | {
        "keywords": [f"taklab-origin:{PARTNER}"]}
    assert run_rol(h, incoming("create", "mission", metadata("z-innej"))) == "mission_name_conflict"
    assert run_rol(h, incoming("update", "mission", update("z-innej", "ADD_CONTENT", uids=["m-1"]))) \
        == "mission_foreign_federation"
    assert not any(c[0] == "create" for c in h.marti.calls)


def test_without_configured_list_no_mission_is_an_orphan():
    h = Harness()
    h.bridge.set_groups({GROUP: SimpleNamespace(cert="c", key="k", ca="ca")}, {GROUP: Scope(all=True)})
    h.marti.missions["stara"] = orphan_mission("stara")
    assert run_rol(h, incoming("create", "mission", metadata("stara"))) == "mission_name_conflict"


def test_refresh_does_not_send_or_adopt_orphan_mission():
    h = Harness()
    h.marti.missions["stara"] = orphan_mission("stara")
    asyncio.run(h.bridge.refresh())
    assert h.sent == []
    assert not h.bridge.is_federated(GROUP, "stara")
    assert not any(c[0] == "create" for c in h.marti.calls)


def test_refresh_registers_adopted_orphan_after_restart_without_sending():
    h = Harness()
    h.marti.missions["stara"] = orphan_mission("stara", groups=(GROUP,))
    asyncio.run(h.bridge.refresh())
    assert h.sent == [] and h.bridge.is_federated(GROUP, "stara")


def test_orphan_already_in_group_after_restart_subscribes_as_original_creator():
    h = Harness()
    h.marti.missions["stara"] = orphan_mission("stara", groups=(GROUP,))
    assert run_rol(h, delete_rol("stara")) is None
    assert not any(c[0] == "create" for c in h.marti.calls)
    assert ("subscribe", "stara", OLD_TECH) in h.marti.calls
    assert ("delete", "stara", f"sub-stara-{OLD_TECH}") in h.marti.calls


def test_orphan_after_restart_falls_back_to_tech_subscription():
    h = Harness()
    h.marti.missions["stara"] = orphan_mission("stara", groups=(GROUP,))
    h.marti.missions["stara"]["uids"] = [{"data": "m-1"}]
    h.marti.scripted["subscribe"] = [400]  # EUD dawnego tworcy juz nie istnieje
    assert run_rol(h, incoming("update", "mission", update("stara", "REMOVE_CONTENT", uids=["m-1"]))) is None
    assert [c for c in h.marti.calls if c[0] == "subscribe"] == [("subscribe", "stara", OLD_TECH),
                                                                   ("subscribe", "stara", TECH)]
    assert ("remove_uid", "stara", "sub-stara", "m-1") in h.marti.calls


def test_concurrent_adoption_takes_the_path_without_put():
    """Druga adopcja trafia na grupe juz dopisana: OTS oddaje odpowiedz bez tokenu."""
    h = Harness()
    h.marti.missions["stara"] = orphan_mission("stara")
    original = h.marti.create_mission

    async def racing(name, **kwargs):
        h.marti.missions[name]["groups"].append({"name": GROUP})  # ktos zdazyl przed nami
        return await original(name, **kwargs)
    h.marti.create_mission = racing
    assert run_rol(h, incoming("create", "mission", metadata("stara"))) is None
    assert h.bridge.is_federated(GROUP, "stara")
    assert run_rol(h, delete_rol("stara")) is None
    assert ("subscribe", "stara", OLD_TECH) in h.marti.calls


def test_mission_from_partner_group_name_is_accepted_through_alias():
    """TAK Server oznacza ROL nazwa wlasnej grupy; sidecar mapuje ja na grupe federacji."""
    h = Harness()
    h.bridge.aliases = {"cwiczenia_krasnystaw": GROUP}
    program = incoming("create", "mission", metadata("wspolna"), groups=("cwiczenia_krasnystaw",))
    assert run_rol(h, program) is None
    assert h.bridge.is_federated(GROUP, "wspolna")


def test_mission_from_partner_group_name_without_alias_is_dropped():
    h = Harness()
    program = incoming("create", "mission", metadata("wspolna"), groups=("cwiczenia_krasnystaw",))
    assert run_rol(h, program) == "group"


# --- stage 2: per-federation links ---

def test_rol_bound_group():
    h = Harness()
    h.bridge.direct_labels = {GROUP: ("partner_out",)}
    # labels of a direct partner are ignored: the bound group decides
    assert run_rol(h, incoming("create", "mission", metadata("op-d"), groups=("whatever",)), group=GROUP) is None
    assert "op-d" in h.marti.missions
    assert run_rol(h, incoming("create", "mission", metadata("op-e")), group="FED-ZZZZ") == "group"
    assert run_rol(h, incoming("create", "mission", metadata("op-f"), provenance="taklab-alfa"),
                   group=GROUP) == "loop"


def test_hub_rol_cannot_target_direct_group():
    h = Harness()
    h.bridge.direct_labels = {GROUP: ()}
    assert run_rol(h, incoming("create", "mission", metadata("op-g"))) == "group"
    assert "op-g" not in h.marti.missions


def test_outgoing_rol_to_direct_group_carries_labels():
    h = Harness()
    h.bridge.direct_labels = {GROUP: ("partner_out",)}
    h.marti.missions["op-1"] = {"name": "op-1", "guid": "guid-op-1", "creatorUid": "ANDROID-1",
                                "description": "", "tool": "public", "passwordProtected": False}
    assert h.event(GROUP, "OTS-NODE", mission_event("t-x-m-n", "op-1")) is None
    assert h.sent_groups == [GROUP]
    assert list(h.sent[0].federateGroups) == [GROUP, "partner_out"]


def test_rol_unsupported_link_drops_mission_event_without_raising():
    from ots_federation_daemon.links import RolUnsupported
    h = Harness()
    h.marti.missions["op-1"] = {"name": "op-1", "guid": "g", "creatorUid": "A", "passwordProtected": False}
    h.hub_error = RolUnsupported("no ClientROLStream")
    assert h.event(GROUP, "OTS-NODE", mission_event("t-x-m-n", "op-1")) == "rol_unsupported"
    assert h.value("fed_sidecar_dropped_total", group=GROUP, reason="rol_unsupported") == 1
    assert h.metrics.drops.latest(1)[0]["direction"] == "out"


def test_refresh_with_rol_unsupported_link_counts_one_drop():
    from ots_federation_daemon.links import RolUnsupported
    h = Harness()
    h.marti.missions["op-1"] = {"name": "op-1", "guid": "g1", "creatorUid": "A", "passwordProtected": False,
                                "description": "", "tool": "public"}
    h.hub_error = RolUnsupported("no ClientROLStream")
    asyncio.run(h.bridge.refresh())
    asyncio.run(h.bridge.refresh())
    assert h.value("fed_sidecar_dropped_total", group=GROUP, reason="rol_unsupported") == 1
    assert h.metrics.drops.latest(1)[0]["direction"] == "out"


def test_hub_rol_reaches_only_hub_groups():
    """A configured group that is not an active hub federation (e.g. a direct one without its
    partner CA, so without labels) is known to the metrics but never reachable from the hub."""
    h = Harness()
    h.bridge.hub_groups = set()
    assert run_rol(h, incoming("create", "mission", metadata("op-h"))) == "group"
    assert "op-h" not in h.marti.missions
    h.bridge.hub_groups = {GROUP}
    assert run_rol(h, incoming("create", "mission", metadata("op-h"))) is None
