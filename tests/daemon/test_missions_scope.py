"""Misje wychodza wedlug zakresu federacji: scope.all (bez hasla) albo nazwa w scope.missions."""
import asyncio
from types import SimpleNamespace

from ots_federation_daemon.federations import Scope
from tests.daemon.test_missions import GROUP, Harness, add_content, mission_event

IDENTITY = SimpleNamespace(cert="c", key="k", ca="ca")


def scoped(scope: Scope, **kwargs) -> Harness:
    h = Harness(**kwargs)
    h.bridge.set_groups({GROUP: IDENTITY}, {GROUP: scope}, configured=(GROUP,))
    return h


def add(h, name, protected=False):
    h.marti.missions[name] = {"name": name, "guid": f"guid-{name}", "creatorUid": "ANDROID-1",
                              "description": "", "tool": "public", "passwordProtected": protected}


def test_mission_not_in_scope_not_sent():
    h = scoped(Scope(missions=("op-1",)))
    add(h, "op-2")
    assert h.event(GROUP, "OTS-NODE", mission_event("t-x-m-n", "op-2")) == "mission_not_in_scope"
    assert h.event(GROUP, "OTS-NODE", add_content("op-2", "u1")) == "mission_not_in_scope"
    assert h.sent == [] and not h.bridge.is_federated(GROUP, "op-2")


def test_empty_scope_sends_nothing():
    h = scoped(Scope())
    add(h, "op-1")
    assert h.event(GROUP, "OTS-NODE", mission_event("t-x-m-n", "op-1")) == "mission_not_in_scope"
    assert h.sent == []


def test_mission_in_scope_sent_even_with_password():
    # wysylka czyta tylko metadane (GET misji bez hasla) i uid ze zdarzenia, wiec haslo nie przeszkadza
    h = scoped(Scope(missions=("tajna",)))
    add(h, "tajna", protected=True)
    assert h.event(GROUP, "OTS-NODE", mission_event("t-x-m-n", "tajna")) is None
    assert [p.operation for p in h.programs()] == ["create"]
    assert h.event(GROUP, "OTS-NODE", add_content("tajna", "u1")) is None
    assert [p.operation for p in h.programs()] == ["create", "update"]


def test_scope_all_skips_password_protected():
    h = scoped(Scope(all=True))
    add(h, "tajna", protected=True)
    add(h, "jawna")
    assert h.event(GROUP, "OTS-NODE", mission_event("t-x-m-n", "tajna")) == "mission_password"
    assert h.event(GROUP, "OTS-NODE", mission_event("t-x-m-n", "jawna")) is None
    asyncio.run(h.bridge.refresh())
    assert [p.parameters["name"] for p in h.programs()] == ["jawna"]


def test_refresh_sends_only_scoped_missions():
    h = scoped(Scope(missions=("tajna", "op-1")))
    add(h, "tajna", protected=True)
    add(h, "op-1")
    add(h, "op-2")
    asyncio.run(h.bridge.refresh())
    assert sorted(p.parameters["name"] for p in h.programs()) == ["op-1", "tajna"]


def test_removing_mission_from_scope_stops_changes():
    h = scoped(Scope(missions=("op-1",)))
    add(h, "op-1")
    assert h.event(GROUP, "OTS-NODE", mission_event("t-x-m-n", "op-1")) is None
    assert h.event(GROUP, "OTS-NODE", add_content("op-1", "u1")) is None
    assert len(h.sent) == 2
    h.bridge.set_groups({GROUP: IDENTITY}, {GROUP: Scope(missions=("inna",))}, configured=(GROUP,))
    assert h.event(GROUP, "OTS-NODE", add_content("op-1", "u2")) == "mission_not_in_scope"
    assert len(h.sent) == 2


def test_repeated_set_groups_keeps_state():
    h = scoped(Scope(missions=("op-1",)))
    add(h, "op-1")
    h.event(GROUP, "OTS-NODE", mission_event("t-x-m-n", "op-1"))
    state = h.bridge._groups[GROUP]
    h.bridge.set_groups({GROUP: IDENTITY}, {GROUP: Scope(missions=("op-1",))}, configured=(GROUP,))
    assert h.bridge._groups[GROUP] is state and h.bridge.is_federated(GROUP, "op-1")
