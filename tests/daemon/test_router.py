import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from ots_federation_daemon.proto import fig_pb2
from ots_federation_daemon.convert import ConversionError, parse_event
from ots_federation_daemon.federations import Scope
from ots_federation_daemon.hub_link import HubUnavailable
from ots_federation_daemon.metrics import Metrics
from ots_federation_daemon.missions import MissionBridge
from ots_federation_daemon.router import Router
from tests.daemon.test_missions import FakeAdmin, FakeMartiClient, mission_event

DATA = Path(__file__).parent / "data" / "cot"
LOCAL = "ANDROID-alfa000000000001"


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


# czas scienny testow: chwila utworzenia znacznika z data/cot/marker.xml
WALL_BASE = datetime(2026, 9, 30, 10, 1, tzinfo=timezone.utc).timestamp()


class Harness:
    def __init__(self, groups=("FED-AAAA",)):
        self.metrics = Metrics()
        self.clock = Clock()
        self.sent, self.submitted, self.bound, self.unbound = [], [], [], []
        self.sent_groups = []
        self.hub_error = None
        self.router = Router("alfa", self.metrics, link_send=self._send,
                             socket_submit=lambda group, cot: self.submitted.append((group, cot)),
                             bind_dms=self._bind, unbind_dms=self._unbind, clock=self.clock,
                             wall_clock=lambda: WALL_BASE + self.clock.now)
        self.router.set_groups(groups)
        self.router.set_scopes({g: Scope(all=True) for g in groups})

    async def _send(self, group, event):
        if self.hub_error is not None:
            raise self.hub_error
        self.sent.append(event)
        self.sent_groups.append(group)

    async def _bind(self, group, keys):
        self.bound.append((group, list(keys)))

    async def _unbind(self, group, keys):
        self.unbound.append((group, list(keys)))

    def out(self, cot: bytes, *, sender=LOCAL, group="FED-AAAA", from_dms=False, source_group=None):
        body = json.dumps({"uid": sender, "cot": cot.decode()}).encode()
        return asyncio.run(self.router.handle_outgoing(
            group, body, from_dms=from_dms, source_group=source_group))

    def incoming(self, event, *, group=None):
        asyncio.run(self.router.handle_incoming(event, group=group))

    def value(self, name, **labels):
        return self.metrics.registry.get_sample_value(name, labels)


def sample(name):
    return (DATA / f"{name}.xml").read_bytes()


def remote(uid="R-BRAVO", callsign="BRAVO", *, user=True, groups=("FED-AAAA",),
           provenance="taklab-bravo", other=None):
    if other is None:
        extra = '<takv platform="ATAK-CIV"/>' if user else ""
        other = f'<detail><contact callsign="{callsign}"/>{extra}</detail>'
    return fig_pb2.FederatedEvent(
        event=fig_pb2.GeoEvent(uid=uid, type="a-f-G-U-C" if user else "a-h-G", coordSource="m-g",
                               sendTime=1, startTime=1, staleTime=600_000, other=other),
        federateGroups=list(groups),
        federateProvenance=[fig_pb2.FederateProvenance(federationServerId=provenance)])


def test_local_position_is_sent_and_counted():
    h = Harness()
    assert h.out(sample("position")) is None
    assert [e.event.uid for e in h.sent] == [LOCAL]
    assert list(h.sent[0].federateGroups) == ["FED-AAAA"]
    assert h.value("fed_sidecar_messages_total", group="FED-AAAA", direction="out", kind="position") == 1


def test_message_from_technical_user_is_a_loop():
    h = Harness()
    assert h.out(sample("marker"), sender="fed_FED_AAAA") == "loop"
    assert h.sent == []
    assert h.value("fed_sidecar_dropped_total", group="FED-AAAA", reason="loop") == 1


@pytest.mark.parametrize("body", [b"nie json", b'{"uid": "x"}', b'{"uid": "x", "cot": "<event"}', b"[1]"])
def test_unreadable_outgoing_message_is_dropped_as_convert(body):
    h = Harness()
    assert asyncio.run(h.router.handle_outgoing("FED-AAAA", body, from_dms=False)) == "convert"
    assert h.value("fed_sidecar_dropped_total", group="FED-AAAA", reason="convert") == 1


def test_message_for_inactive_group_is_dropped():
    assert Harness().out(sample("position"), group="FED-ZZZZ") == "group"


def test_hub_unavailable_propagates():
    h = Harness()
    h.hub_error = HubUnavailable("brak huba")
    with pytest.raises(HubUnavailable):
        h.out(sample("position"))


def test_incoming_position_goes_to_socket_and_binds_dms_once():
    h = Harness()
    h.incoming(remote())
    assert [group for group, _ in h.submitted] == ["FED-AAAA"]
    assert parse_event(h.submitted[0][1]).get("uid") == "R-BRAVO"
    assert h.bound == [("FED-AAAA", ["R-BRAVO", "BRAVO"])]
    h.incoming(remote())
    assert len(h.bound) == 1
    assert h.value("fed_sidecar_messages_total", group="FED-AAAA", direction="in", kind="position") == 2


def test_remote_marker_does_not_bind_dms():
    h = Harness()
    h.incoming(remote(uid="R-MARKER", callsign="Punkt zborny", user=False))
    assert h.bound == []
    assert len(h.submitted) == 1
    dm = sample("chat_private").replace(b'callsign="BRAVO"', b'callsign="Punkt zborny"')
    assert h.out(dm, from_dms=True) == "group"


def test_unknown_group_drop_uses_fixed_label():
    h = Harness()
    h.incoming(remote(groups=("FED-EVIL", "cokolwiek innego")))
    assert h.submitted == []
    assert h.value("fed_sidecar_dropped_total", group="-", reason="group") == 1
    assert h.value("fed_sidecar_dropped_total", group="FED-EVIL", reason="group") is None


def test_own_provenance_is_a_loop():
    h = Harness()
    h.incoming(remote(provenance="taklab-alfa"))
    assert h.submitted == []
    assert h.value("fed_sidecar_dropped_total", group="FED-AAAA", reason="loop") == 1


def test_incoming_bad_xml_is_dropped_not_fatal():
    h = Harness()
    h.incoming(remote(other='<!DOCTYPE d [<!ENTITY a "b">]><detail>&a;</detail>'))
    assert h.value("fed_sidecar_dropped_total", group="FED-AAAA", reason="convert") == 1
    h.incoming(remote())
    assert len(h.submitted) == 1


def test_remote_event_is_not_sent_back():
    h = Harness()
    h.incoming(remote())
    echo = sample("position").replace(LOCAL.encode(), b"R-BRAVO")
    assert h.out(echo) == "loop"


def test_private_chat_to_remote_user_goes_out_via_dms():
    h = Harness()
    h.incoming(remote(uid="ANDROID-bravo0000000001", callsign="BRAVO"))
    assert h.out(sample("position")) is None  # R9: nadawca czatu jest czlonkiem grupy
    assert h.out(sample("chat_private"), from_dms=True) is None
    assert list(h.sent[-1].event.ptpCallsigns) == ["BRAVO"]


def test_expire_unbinds_after_ten_minutes():
    h = Harness()
    h.incoming(remote())
    h.clock.now = 601
    asyncio.run(h.router.expire())
    assert h.unbound == [("FED-AAAA", ["BRAVO", "R-BRAVO"])]


def test_set_groups_replaces_active_groups():
    h = Harness(groups=("FED-AAAA", "FED-BBBB"))
    h.router.set_groups(["FED-BBBB"])
    assert h.router.active_groups == {"FED-BBBB"}
    assert h.router.directory("FED-AAAA") is None


# --- orzeczenia kontrolera A-D ---

def test_partner_claiming_local_uid_is_dropped_as_collision():
    h = Harness()
    assert h.out(sample("position")) is None
    h.incoming(remote(uid=LOCAL, callsign="PODSZYWACZ"))
    assert h.submitted == []
    assert h.bound == []
    assert h.value("fed_sidecar_dropped_total", group="FED-AAAA", reason="collision") == 1
    assert not h.router.directory("FED-AAAA").is_remote(LOCAL)
    h.clock.now += 11  # poza oknem deduplikacji
    assert h.out(sample("position")) is None
    assert [e.event.uid for e in h.sent] == [LOCAL, LOCAL]


def test_partner_claiming_local_callsign_gets_no_dms_binding():
    h = Harness()
    assert h.out(sample("position")) is None
    h.incoming(remote(uid="R-PODSZYWACZ", callsign="ALFA"))
    assert h.submitted == []
    assert h.bound == []
    assert h.value("fed_sidecar_dropped_total", group="FED-AAAA", reason="collision") == 1
    dm = sample("chat_private").replace(b'callsign="BRAVO"', b'callsign="ALFA"')
    assert h.out(dm, sender="ANDROID-charlie", from_dms=True) == "group"
    assert len(h.sent) == 1


def test_partner_deleting_local_contact_is_a_collision():
    h = Harness()
    h.out(sample("position"))
    h.incoming(fig_pb2.FederatedEvent(
        contact=fig_pb2.ContactListEntry(uid=LOCAL, callsign="ALFA", operation=fig_pb2.DELETE),
        federateGroups=["FED-AAAA"],
        federateProvenance=[fig_pb2.FederateProvenance(federationServerId="taklab-bravo")]))
    assert h.submitted == []
    assert h.value("fed_sidecar_dropped_total", group="FED-AAAA", reason="collision") == 1


def test_local_identities_expire_after_ten_minutes():
    h = Harness()
    h.out(sample("position"))
    h.clock.now = 601
    asyncio.run(h.router.expire())
    h.incoming(remote(uid=LOCAL, callsign="ALFA"))
    assert len(h.submitted) == 1


def test_local_identities_are_bounded():
    from ots_federation_daemon.router import LocalIdentities
    local = LocalIdentities(clock=Clock(), max_entries=2)
    for uid in ("a", "b", "c"):
        local.remember(uid, uid.upper())
    assert not local.has_uid("a") and not local.has_callsign("A")
    assert local.has_uid("c") and local.has_callsign("C")


def test_metrics_map_unknown_group_to_fixed_label():
    metrics = Metrics()
    metrics.set_groups(["FED-AAAA"])
    metrics.message("FED-EVIL", "in", "chat")
    metrics.drop("FED-EVIL", "group")
    metrics.drop("FED-AAAA", "loop")
    assert metrics.registry.get_sample_value(
        "fed_sidecar_messages_total", {"group": "-", "direction": "in", "kind": "chat"}) == 1
    assert metrics.registry.get_sample_value(
        "fed_sidecar_dropped_total", {"group": "-", "reason": "group"}) == 1
    assert metrics.registry.get_sample_value(
        "fed_sidecar_dropped_total", {"group": "FED-EVIL", "reason": "group"}) is None
    assert metrics.registry.get_sample_value(
        "fed_sidecar_dropped_total", {"group": "FED-AAAA", "reason": "loop"}) == 1


def test_router_keeps_metrics_groups_in_sync():
    h = Harness(groups=("FED-AAAA", "FED-BBBB"))
    h.router.set_groups(["FED-BBBB"])
    h.metrics.drop("FED-AAAA", "loop")
    assert h.value("fed_sidecar_dropped_total", group="-", reason="loop") == 1


def test_outgoing_conversion_error_is_dropped_as_convert():
    h = Harness()
    no_point = sample("position").replace(b'<point lat="51.107883" lon="17.038538" hae="152.3" ce="9.9" le="9999999.0"/>', b"")
    assert h.out(no_point) == "convert"
    assert h.value("fed_sidecar_dropped_total", group="FED-AAAA", reason="convert") == 1


def test_outgoing_unexpected_error_is_dropped_as_internal():
    h = Harness()
    h.hub_error = RuntimeError("cos niespodziewanego")
    assert h.out(sample("position")) == "internal"
    assert h.value("fed_sidecar_dropped_total", group="FED-AAAA", reason="internal") == 1
    h.hub_error = None
    assert h.out(sample("position")) is None


def test_incoming_unexpected_error_is_dropped_as_internal():
    h = Harness()
    calls = []

    def broken(group, cot):
        calls.append(group)
        if len(calls) == 1:
            raise RuntimeError("gniazdo padlo")
        h.submitted.append((group, cot))

    h.router._socket_submit = broken
    h.incoming(remote())
    assert h.value("fed_sidecar_dropped_total", group="FED-AAAA", reason="internal") == 1
    h.incoming(remote(uid="R-CHARLIE", callsign="CHARLIE"))
    assert len(h.submitted) == 1


def test_incoming_goes_only_to_this_environments_groups():
    h = Harness()
    h.incoming(remote(groups=("FED-EVIL", "FED-AAAA")))
    assert [group for group, _ in h.submitted] == ["FED-AAAA"]
    assert h.router.directory("FED-EVIL") is None


def test_incoming_over_hop_limit_is_dropped():
    h = Harness()
    event = remote()
    event.federateHops.maxHops = 1
    event.federateHops.currentHops = 3
    h.incoming(event)
    assert h.submitted == []
    assert h.value("fed_sidecar_dropped_total", group="FED-AAAA", reason="loop") == 1
    event.federateHops.currentHops = 1
    h.incoming(event)
    assert len(h.submitted) == 1


def test_tak_server_event_through_hub_has_two_hops_and_passes():
    """TAK Server dolicza skok przy wysylce, hub drugi: przychodzi currentHops=2."""
    h = Harness()
    event = remote(uid="R-TS", callsign="TS")
    event.federateHops.maxHops = -1
    event.federateHops.currentHops = 2
    h.incoming(event)
    assert len(h.submitted) == 1


def test_incoming_drops_are_logged_at_most_once_a_minute(caplog):
    import logging
    h = Harness()
    caplog.set_level(logging.INFO, logger="ots_federation_daemon.router")
    for _ in range(3):
        h.incoming(remote(groups=("obca",)))
    assert len([r for r in caplog.records if "Odrzucam zdarzenie" in r.message]) == 1
    h.clock.now += 61
    h.incoming(remote(groups=("obca",)))
    assert len([r for r in caplog.records if "Odrzucam zdarzenie" in r.message]) == 2


def test_expire_unbinds_evicted_contacts():
    h = Harness()
    h.router.directory("FED-AAAA")._max = 1
    h.incoming(remote(uid="R-1", callsign="ONE"))
    h.incoming(remote(uid="R-2", callsign="TWO"))
    asyncio.run(h.router.expire())
    assert h.unbound == [("FED-AAAA", ["ONE", "R-1"])]


def test_failed_bind_is_retried_on_expire():
    h = Harness()
    fail = {"on": True}
    original = h._bind

    async def flaky(group, keys):
        if fail["on"]:
            raise RuntimeError("rabbit niedostepny")
        await original(group, keys)

    h.router._bind_dms = flaky
    h.incoming(remote())
    assert len(h.submitted) == 1
    fail["on"] = False
    asyncio.run(h.router.expire())
    assert h.bound == [("FED-AAAA", ["R-BRAVO", "BRAVO"])]


def test_failed_unbind_is_retried_on_next_expire():
    h = Harness()
    h.incoming(remote())
    h.clock.now = 601
    original = h._unbind

    async def broken(group, keys):
        raise RuntimeError("rabbit niedostepny")

    h.router._unbind_dms = broken
    asyncio.run(h.router.expire())
    h.router._unbind_dms = original
    asyncio.run(h.router.expire())
    assert h.unbound == [("FED-AAAA", ["BRAVO", "R-BRAVO"])]


def test_local_user_reclaims_uid_claimed_by_partner_first():
    h = Harness()
    h.incoming(remote(uid=LOCAL, callsign="ALFA"))
    assert h.bound == [("FED-AAAA", [LOCAL, "ALFA"])]
    assert h.out(sample("position")) is None
    assert [e.event.uid for e in h.sent] == [LOCAL]
    assert h.unbound == [("FED-AAAA", ["ALFA", LOCAL])]
    assert h.router.directory("FED-AAAA").dms_keys() == []
    h.incoming(remote(uid=LOCAL, callsign="ALFA"))
    assert h.value("fed_sidecar_dropped_total", group="FED-AAAA", reason="collision") == 1
    assert len(h.bound) == 1


def test_local_user_reclaims_callsign_claimed_by_partner_first():
    h = Harness()
    h.incoming(remote(uid="R-PODSZYWACZ", callsign="ALFA"))
    assert h.out(sample("position")) is None
    assert h.unbound == [("FED-AAAA", ["ALFA"])]
    dm = sample("chat_private").replace(b'callsign="BRAVO"', b'callsign="ALFA"')
    assert h.out(dm, sender="ANDROID-charlie", from_dms=True) == "group"


def test_metrics_keep_labels_of_configured_inactive_groups():
    h = Harness()
    h.router.set_groups(["FED-AAAA"], configured=["FED-AAAA", "FED-BBBB"])
    h.metrics.drop("FED-BBBB", "socket")
    h.metrics.drop("FED-EVIL", "socket")
    assert h.value("fed_sidecar_dropped_total", group="FED-BBBB", reason="socket") == 1
    assert h.value("fed_sidecar_dropped_total", group="-", reason="socket") == 1
    assert h.router.active_groups == {"FED-AAAA"}


MARKER_UID = "8f0c1d52-6b1e-4d7a-9c55-3e2f1a0b9d11"


def test_partner_echo_of_local_object_uid_is_a_collision():
    h = Harness()
    assert h.out(sample("marker")) is None
    h.incoming(remote(uid=MARKER_UID, callsign="Nadpisany", user=False))
    assert h.submitted == []
    assert h.value("fed_sidecar_dropped_total", group="FED-AAAA", reason="collision") == 1
    assert not h.router.directory("FED-AAAA").is_remote(MARKER_UID)
    h.clock.now += 11  # poza oknem deduplikacji
    assert h.out(sample("marker")) is None
    assert len(h.sent) == 2


def test_partner_delete_by_link_of_local_object_is_a_collision():
    h = Harness()
    h.out(sample("marker"))
    event = remote(uid="R-DELETE", user=False, other=(
        f'<detail><link uid="{MARKER_UID}" relation="none" type="none"/><__forcedelete/></detail>'))
    event.event.type = "t-x-d-d"
    h.incoming(event)
    assert h.submitted == []
    assert h.value("fed_sidecar_dropped_total", group="FED-AAAA", reason="collision") == 1


def test_dropped_local_event_does_not_record_object_uid():
    h = Harness()
    h.incoming(remote(uid=MARKER_UID, user=False))
    assert h.out(sample("marker")) == "loop"
    h.incoming(remote(uid=MARKER_UID, user=False))
    assert len(h.submitted) == 2


def test_incoming_for_several_own_groups_is_dropped():
    h = Harness(groups=("FED-AAAA", "FED-BBBB"))
    h.incoming(remote(groups=("FED-AAAA", "FED-BBBB")))
    assert h.submitted == []
    assert h.bound == []
    assert h.value("fed_sidecar_dropped_total", group="FED-AAAA", reason="group") == 1
    h.incoming(remote(groups=("FED-AAAA", "FED-XXXX")))
    assert [group for group, _ in h.submitted] == ["FED-AAAA"]


def test_pending_bind_is_capped(monkeypatch):
    from ots_federation_daemon import router as router_module
    monkeypatch.setattr(router_module, "MAX_PENDING_BIND", 3)
    h = Harness()

    async def broken(group, keys):
        raise RuntimeError("rabbit niedostepny")

    h.router._bind_dms = broken
    h.incoming(remote(uid="R-1", callsign="ONE"))
    h.incoming(remote(uid="R-2", callsign="TWO"))
    assert h.router._pending_bind["FED-AAAA"] == ["ONE", "R-2", "TWO"]


DAY = 86_400


def delete_by_link(uid):
    event = remote(uid="R-DELETE", user=False, other=(
        f'<detail><link uid="{uid}" relation="none" type="none"/><__forcedelete/></detail>'))
    event.event.type = "t-x-d-d"
    return event


def marker_with_stale(stale):
    return sample("marker").replace(b'stale="2026-10-01T10:01:00.000Z"', f'stale="{stale}"'.encode())


def advance(h, seconds):
    h.clock.now += seconds
    asyncio.run(h.router.expire())


def test_local_object_outlives_device_ttl_until_its_stale():
    h = Harness()
    assert h.out(sample("marker")) is None  # stale = +1 dzien
    advance(h, 601)
    h.incoming(delete_by_link(MARKER_UID))
    h.incoming(remote(uid=MARKER_UID, callsign="Nadpisany", user=False))
    assert h.submitted == []
    assert h.value("fed_sidecar_dropped_total", group="FED-AAAA", reason="collision") == 2
    assert h.out(sample("marker")) is None


def test_local_object_with_long_stale_is_protected_after_a_day():
    h = Harness()
    assert h.out(marker_with_stale("2026-10-10T10:01:00.000Z")) is None
    advance(h, 2 * DAY)
    h.incoming(delete_by_link(MARKER_UID))
    h.incoming(remote(uid=MARKER_UID, user=False))
    assert h.submitted == []
    assert h.out(sample("marker")) is None


def test_local_object_is_forgotten_after_stale_and_ten_minutes():
    h = Harness()
    h.out(sample("marker"))
    advance(h, DAY + 1)
    h.incoming(remote(uid=MARKER_UID, user=False))
    assert len(h.submitted) == 1


def test_local_object_with_short_stale_is_kept_ten_minutes():
    h = Harness()
    h.out(marker_with_stale("2026-09-30T10:02:00.000Z"))
    advance(h, 599)
    h.incoming(remote(uid=MARKER_UID, user=False))
    assert h.submitted == []
    advance(h, 2)
    h.incoming(remote(uid=MARKER_UID, user=False))
    assert len(h.submitted) == 1


def test_local_object_protection_is_capped_at_thirty_days():
    h = Harness()
    h.out(marker_with_stale("2030-01-01T00:00:00.000Z"))
    advance(h, 30 * DAY - 1)
    h.incoming(remote(uid=MARKER_UID, user=False))
    assert h.submitted == []
    advance(h, 2)
    h.incoming(remote(uid=MARKER_UID, user=False))
    assert len(h.submitted) == 1


def test_object_flood_does_not_evict_device_identities():
    from ots_federation_daemon.router import LocalIdentities
    local = LocalIdentities(clock=Clock(), max_entries=2, max_objects=2)
    local.remember("DEVICE", "ALFA")
    for uid in ("o1", "o2", "o3"):
        local.remember_object(uid, 3600)
    assert local.has_uid("DEVICE") and local.has_callsign("ALFA")
    assert not local.has_uid("o1")
    assert local.has_uid("o2") and local.has_uid("o3")


@pytest.mark.parametrize("claim", [
    {"uid": "R-BRAVO", "callsign": "OTHER"},
    {"uid": "R-OTHER", "callsign": "BRAVO"},
])
def test_partner_cannot_claim_identity_known_in_another_group(claim):
    h = Harness(groups=("FED-AAAA", "FED-BBBB"))
    h.incoming(remote(groups=("FED-BBBB",)))
    h.incoming(remote(groups=("FED-AAAA",), **claim))
    assert [group for group, _ in h.submitted] == ["FED-BBBB"]
    assert h.bound == [("FED-BBBB", ["R-BRAVO", "BRAVO"])]
    assert h.router.directory("FED-AAAA").dms_keys() == []
    assert h.value("fed_sidecar_dropped_total", group="FED-AAAA", reason="collision") == 1


def test_cross_group_claim_is_refused_in_both_arrival_orders():
    h = Harness(groups=("FED-AAAA", "FED-BBBB"))
    h.incoming(remote(groups=("FED-AAAA",)))
    h.incoming(remote(groups=("FED-BBBB",)))
    assert [group for group, _ in h.submitted] == ["FED-AAAA"]
    assert h.router.directory("FED-BBBB").dms_keys() == []
    assert h.value("fed_sidecar_dropped_total", group="FED-BBBB", reason="collision") == 1


def test_remote_object_uid_of_another_group_is_a_collision():
    h = Harness(groups=("FED-AAAA", "FED-BBBB"))
    h.incoming(remote(uid="R-MARKER", user=False, groups=("FED-BBBB",)))
    h.incoming(delete_by_link("R-MARKER"))  # grupa FED-AAAA
    assert [group for group, _ in h.submitted] == ["FED-BBBB"]
    assert h.value("fed_sidecar_dropped_total", group="FED-AAAA", reason="collision") == 1


def test_same_group_refresh_is_not_a_cross_group_collision():
    h = Harness(groups=("FED-AAAA", "FED-BBBB"))
    h.incoming(remote(groups=("FED-AAAA",)))
    h.incoming(remote(groups=("FED-AAAA",)))
    assert len(h.submitted) == 2
    assert h.value("fed_sidecar_dropped_total", group="FED-AAAA", reason="collision") in (None, 0)


def test_dms_key_longer_than_amqp_limit_is_never_bound(caplog):
    h = Harness()
    long_callsign = "Ł" * 128  # 256 bajtow w UTF-8, 128 znakow
    h.incoming(remote(uid="R-LONG", callsign=long_callsign))
    assert len(h.submitted) == 1
    assert h.bound == [("FED-AAAA", ["R-LONG"])]
    assert "255" in caplog.text
    advance(h, 1)
    assert h.bound == [("FED-AAAA", ["R-LONG"])]
    assert h.router._pending_bind.get("FED-AAAA", []) == []


def test_dms_key_of_exactly_255_bytes_is_bound():
    h = Harness()
    callsign = "C" * 255
    h.incoming(remote(uid="R-EDGE", callsign=callsign))
    assert h.bound == [("FED-AAAA", ["R-EDGE", callsign])]


# --- R9: ruch skierowany tylko dla czlonkow federacji ---

def remote_dm(dests, *, uid="GeoChat.R-BRAVO.X.1", groups=("FED-AAAA",)):
    other = (f'<detail><__chat chatroom="ALFA" senderCallsign="BRAVO">'
             f'<chatgrp uid0="R-BRAVO" uid1="{LOCAL}"/></__chat>'
             f'<marti>{dests}</marti><remarks>hej</remarks></detail>')
    return fig_pb2.FederatedEvent(
        event=fig_pb2.GeoEvent(uid=uid, type="b-t-f", coordSource="h-g-i-g-o",
                               sendTime=1, startTime=1, staleTime=600_000, other=other),
        federateGroups=list(groups),
        federateProvenance=[fig_pb2.FederateProvenance(federationServerId="taklab-bravo")])


def membership_drops(h, group="FED-AAAA"):
    return h.value("fed_sidecar_dropped_total", group=group, reason="membership") or 0


def test_incoming_dm_to_non_member_is_dropped():
    h = Harness()
    h.incoming(remote_dm('<dest callsign="CHARLIE"/>'))
    assert h.submitted == []
    assert membership_drops(h) == 1
    assert h.value("fed_sidecar_messages_total", group="FED-AAAA", direction="in", kind="chat") is None


def test_incoming_dm_to_member_by_callsign_is_delivered():
    h = Harness()
    assert h.out(sample("position")) is None  # ALFA wysyla do grupy, wiec jest czlonkiem
    h.incoming(remote_dm('<dest callsign="ALFA"/>'))
    assert len(h.submitted) == 1
    assert membership_drops(h) == 0


def test_incoming_dm_to_member_by_uid_is_delivered():
    h = Harness()
    assert h.out(sample("marker")) is None  # znacznik z grupy: uid nadawcy bez callsignu
    h.incoming(remote_dm(f'<dest uid="{LOCAL}"/>'))
    assert len(h.submitted) == 1
    h.incoming(remote_dm('<dest callsign="ALFA"/>', uid="GeoChat.R-BRAVO.X.2"))
    assert len(h.submitted) == 1  # callsign zna tylko pozycja
    assert membership_drops(h) == 1


def test_incoming_dm_with_one_non_member_recipient_is_dropped_whole():
    h = Harness()
    h.out(sample("position"))
    h.incoming(remote_dm('<dest callsign="ALFA"/><dest callsign="CHARLIE"/>'))
    assert h.submitted == []
    assert membership_drops(h) == 1


def test_dropped_incoming_dm_leaves_no_trace_in_remote_directory():
    h = Harness()
    h.incoming(remote_dm('<dest callsign="CHARLIE"/>', uid="R-OBJ-1"))
    assert not h.router.directory("FED-AAAA").is_remote("R-OBJ-1")
    assert h.bound == []


def test_membership_is_learned_only_from_group_routing_key():
    h = Harness()
    h.incoming(remote(uid="ANDROID-bravo0000000001", callsign="BRAVO"))
    # pozycja przyszla przez dms (adresowana) - nadawca nie jest przez to czlonkiem
    position_to_bravo = sample("position").replace(
        b"<detail>", b'<detail><marti><dest callsign="BRAVO"/></marti>', 1)
    assert h.out(position_to_bravo, from_dms=True) == "membership"
    h.incoming(remote_dm('<dest callsign="ALFA"/>'))
    assert len(h.submitted) == 1  # tylko pozycja BRAVO, DM do ALFA odrzucony
    assert h.out(sample("chat_private"), from_dms=True) == "membership"
    assert membership_drops(h) == 3


def test_outgoing_dm_from_non_member_is_dropped():
    h = Harness()
    h.incoming(remote(uid="ANDROID-bravo0000000001", callsign="BRAVO"))
    assert h.out(sample("chat_private"), from_dms=True, sender="ANDROID-charlie") == "membership"
    assert h.sent == []
    assert membership_drops(h) == 1


def test_outgoing_dm_from_member_is_forwarded():
    h = Harness()
    h.incoming(remote(uid="ANDROID-bravo0000000001", callsign="BRAVO"))
    assert h.out(sample("position")) is None
    assert h.out(sample("chat_private"), from_dms=True) is None
    assert [e.event.type for e in h.sent] == ["a-f-G-U-C", "b-t-f"]


def test_dm_to_non_remote_is_still_group_not_membership():
    # Kolejnosc regul: najpierw filtry petli i adresata, potem czlonkostwo.
    h = Harness()
    assert h.out(sample("chat_private"), from_dms=True, sender="ANDROID-charlie") == "group"


def test_membership_expires_after_ten_minutes_and_position_restores_it():
    h = Harness()
    h.out(sample("position"))
    advance(h, 601)
    h.incoming(remote(uid="ANDROID-bravo0000000001", callsign="BRAVO"))
    assert h.out(sample("chat_private"), from_dms=True) == "membership"
    h.incoming(remote_dm('<dest callsign="ALFA"/>'))
    assert len(h.submitted) == 1  # tylko pozycja BRAVO
    h.out(sample("position"))
    assert h.out(sample("chat_private"), from_dms=True) is None
    h.incoming(remote_dm('<dest callsign="ALFA"/>', uid="GeoChat.R-BRAVO.X.2"))
    assert len(h.submitted) == 2


def test_membership_is_per_group():
    h = Harness(groups=("FED-AAAA", "FED-BBBB"))
    h.out(sample("position"), group="FED-AAAA")
    h.incoming(remote_dm('<dest callsign="ALFA"/>', groups=("FED-BBBB",)))
    assert h.submitted == []
    assert membership_drops(h, "FED-BBBB") == 1
    h.incoming(remote_dm('<dest callsign="ALFA"/>', uid="GeoChat.R-BRAVO.X.2"))
    assert [group for group, _ in h.submitted] == ["FED-AAAA"]


def test_removed_group_forgets_its_members():
    h = Harness()
    h.out(sample("position"))
    h.router.set_groups([])
    h.router.set_groups(["FED-AAAA"])
    h.incoming(remote_dm('<dest callsign="ALFA"/>'))
    assert h.submitted == []


def test_technical_sender_is_never_a_member():
    h = Harness()
    assert h.out(sample("position"), sender="fed_FED_AAAA") == "loop"
    h.incoming(remote_dm('<dest uid="fed_FED_AAAA"/>'))
    assert h.submitted == []
    assert membership_drops(h) == 1


def test_private_chat_round_trip_between_members():
    h = Harness()
    h.out(sample("position"))
    h.incoming(remote(uid="ANDROID-bravo0000000001", callsign="BRAVO"))
    assert h.out(sample("chat_private"), from_dms=True) is None
    reply = remote_dm('<dest callsign="ALFA"/>', uid="GeoChat.ANDROID-bravo0000000001.X.1")
    h.incoming(reply)
    assert len(h.submitted) == 2
    assert b'<dest callsign="ALFA"' in h.submitted[1][1]
    # ochrona przed lokalnym imiennikiem (Review Focus 3) dziala dalej
    namesake = sample("chat_private").replace(b'uid1="ANDROID-bravo0000000001"', b'uid1="ANDROID-local-bravo"')
    assert h.out(namesake, from_dms=True) == "group"


def test_incoming_mission_dest_is_stripped_before_ots():
    # R9: <dest mission> nie trafia do OTS, wiec zdarzenie idzie tylko do czlonkow grupy.
    h = Harness()
    h.incoming(remote(other='<detail><contact callsign="BRAVO"/><takv/>'
                            '<marti><dest mission="misja"/></marti></detail>'))
    assert len(h.submitted) == 1
    assert b"mission" not in h.submitted[0][1]
    assert membership_drops(h) == 0


class BridgeHarness(Harness):
    def __init__(self):
        super().__init__()
        self.marti = FakeMartiClient()
        self.rols = []

        async def send_rol(group, program):
            self.rols.append(program)

        self.bridge = MissionBridge("alfa", self.metrics, link_send_rol=send_rol,
                                    marti_factory=lambda g, i: self.marti, admin=FakeAdmin(self.marti),
                                    clock=self.clock, wall_clock=lambda: WALL_BASE + self.clock.now)
        self.bridge.set_groups({"FED-AAAA": object()}, {"FED-AAAA": Scope(all=True)})
        self.bridge.hub_groups = {"FED-AAAA"}
        self.router.set_bridge(self.bridge)

    def mission_out(self, cot: bytes, *, sender=LOCAL, group="FED-AAAA"):
        body = json.dumps({"uid": sender, "cot": cot.decode()}).encode()
        return asyncio.run(self.router.handle_mission_outgoing(group, body))


def mission_object(uid="m-1", mission="op-1"):
    return (f'<event version="2.0" uid="{uid}" type="a-h-G" how="h-e" time="2026-10-10T10:00:00.000Z" '
            f'start="2026-10-10T10:00:00.000Z" stale="2026-10-10T10:10:00.000Z"><point lat="51.1" lon="17.0" '
            f'hae="0" ce="10" le="10"/><detail><contact callsign="CEL"/><marti><dest mission="{mission}"/>'
            f'</marti></detail></event>').encode()


def test_mission_object_goes_to_hub_with_mission_names():
    h = BridgeHarness()
    h.marti.missions["op-1"] = {"name": "op-1", "guid": "g", "creatorUid": "A", "passwordProtected": False}
    asyncio.run(h.bridge.refresh())
    labels = dict(group="FED-AAAA", direction="out", kind="mission")
    before = h.value("fed_sidecar_messages_total", **labels) or 0
    assert h.mission_out(mission_object()) is None
    assert list(h.sent[-1].event.missionNames) == ["op-1"]
    assert h.value("fed_sidecar_messages_total", **labels) == before + 1


def test_mission_object_of_unknown_mission_is_dropped():
    h = BridgeHarness()
    assert h.mission_out(mission_object(mission="obca")) == "mission_unknown"
    assert h.sent == []
    assert h.value("fed_sidecar_dropped_total", group="FED-AAAA", reason="mission_unknown") == 1


def test_mission_object_written_by_sidecar_is_a_loop():
    h = BridgeHarness()
    h.marti.missions["op-1"] = {"name": "op-1", "guid": "g", "creatorUid": "A", "passwordProtected": False}
    asyncio.run(h.bridge.refresh())
    assert h.mission_out(mission_object(), sender="fed_FED_AAAA") == "loop"
    assert h.sent == []


def test_mission_event_in_mission_queue_goes_to_bridge():
    h = BridgeHarness()
    h.marti.missions["op-1"] = {"name": "op-1", "guid": "g", "creatorUid": "A", "passwordProtected": False}
    assert h.mission_out(mission_event("t-x-m-n", "op-1").encode(), sender="OTS-NODE") is None
    assert h.rols and h.rols[0].program.startswith("create mission")


def test_bridge_drop_is_counted_once():
    h = BridgeHarness()
    reason = h.mission_out(mission_event("t-x-m-n", "brak").encode(), sender="OTS-NODE")
    assert reason == "mission_unknown"
    assert h.value("fed_sidecar_dropped_total", group="FED-AAAA", reason="mission_unknown") == 1


def test_mission_hub_unavailable_propagates():
    h = BridgeHarness()
    h.marti.missions["op-1"] = {"name": "op-1", "guid": "g", "creatorUid": "A", "passwordProtected": False}
    asyncio.run(h.bridge.refresh())
    h.hub_error = HubUnavailable("hub")
    with pytest.raises(HubUnavailable):
        h.mission_out(mission_object())


def test_mission_garbage_is_dropped_as_convert():
    h = BridgeHarness()
    body = b"nie json"
    assert asyncio.run(h.router.handle_mission_outgoing("FED-AAAA", body)) == "convert"


def test_incoming_mission_names_become_dest_mission_for_known_missions():
    h = BridgeHarness()
    h.marti.missions["op-1"] = {"name": "op-1", "guid": "g", "creatorUid": "A", "passwordProtected": False}
    asyncio.run(h.bridge.refresh())
    event = remote("R-OBJ", "CEL", user=False)
    event.event.missionNames.extend(["op-1", "obca"])
    h.incoming(event)
    root = parse_event(h.submitted[-1][1])
    assert [d.get("mission") for d in root.findall("detail/marti/dest")] == ["op-1"]


def test_incoming_mission_names_for_unknown_mission_are_dropped_from_cot():
    h = BridgeHarness()
    event = remote("R-OBJ", "CEL", user=False)
    event.event.missionNames.append("obca")
    h.incoming(event)
    root = parse_event(h.submitted[-1][1])
    assert root.findall("detail/marti/dest") == []


def test_router_without_bridge_ignores_mission_names():
    h = Harness()
    event = remote("R-OBJ", "CEL", user=False)
    event.event.missionNames.append("op-1")
    h.incoming(event)
    assert parse_event(h.submitted[-1][1]).findall("detail/marti/dest") == []
    assert asyncio.run(h.router.handle_mission_outgoing("FED-AAAA", b"{}")) == "missions_off"


def test_mission_event_on_stage_a_path_goes_to_bridge_not_hub():
    h = BridgeHarness()
    h.marti.missions["op-1"] = {"name": "op-1", "guid": "g", "creatorUid": "A", "passwordProtected": False}
    assert h.out(mission_event("t-x-m-n", "op-1").encode(), sender="OTS-NODE") is None
    assert h.rols and h.rols[0].program.startswith("create mission")
    assert h.sent == []


def test_mission_event_on_stage_a_path_with_missions_off_is_dropped():
    h = Harness()
    assert h.out(mission_event("t-x-m-n", "op-1").encode(), sender="OTS-NODE") == "missions_off"
    assert h.sent == []
    assert h.value("fed_sidecar_dropped_total", group="FED-AAAA", reason="missions_off") == 1


def test_error_after_parsing_mission_object_is_internal():
    h = BridgeHarness()
    h.marti.missions["op-1"] = {"name": "op-1", "guid": "g", "creatorUid": "A", "passwordProtected": False}
    asyncio.run(h.bridge.refresh())

    async def boom(*a, **k):
        raise ConversionError("pozno")

    h.router._remember_local = boom
    assert h.mission_out(mission_object()) == "internal"


def test_incoming_mission_names_reach_partner_mission_after_restart():
    # I1: swiezy most nad OTS, w ktorym jest juz misja od partnera
    h = BridgeHarness()
    h.marti.missions["z-partnera"] = {"name": "z-partnera", "guid": "g", "creatorUid": "fed_FED_AAAA",
                                      "passwordProtected": False}
    asyncio.run(h.bridge.refresh())
    assert h.rols == []
    event = remote("R-OBJ", "CEL", user=False)
    event.event.missionNames.append("z-partnera")
    h.incoming(event)
    root = parse_event(h.submitted[-1][1])
    assert [d.get("mission") for d in root.findall("detail/marti/dest")] == ["z-partnera"]


@pytest.mark.parametrize("kind", ["t-x-m-n", "t-x-m-c", "t-x-m-d", "t-x-m-c-l"])
def test_incoming_mission_notification_is_not_published_into_ots(kind):
    # M2: TAK Server nie przekazuje t-x-m-* federacja; podrobione powiadomienie nie trafia do ATAK
    h = Harness()
    event = remote("R-MIS", "CEL", user=False)
    event.event.type = kind
    h.incoming(event)
    assert h.submitted == []
    assert h.value("fed_sidecar_dropped_total", group="FED-AAAA", reason="unsupported") == 1


def test_incoming_with_partner_group_name_goes_to_federation_group():
    """TAK Server wysyla zdarzenia z nazwa wlasnej grupy (np. cwiczenia_krasnystaw)."""
    h = Harness()
    h.router.set_groups(["FED-AAAA"], aliases={"cwiczenia_krasnystaw": "FED-AAAA"})
    h.incoming(remote(groups=("cwiczenia_krasnystaw",)))
    assert [group for group, _ in h.submitted] == ["FED-AAAA"]
    assert h.value("fed_sidecar_messages_total", group="FED-AAAA", direction="in", kind="position") == 1


def test_partner_group_name_without_alias_is_still_dropped():
    h = Harness()
    h.incoming(remote(groups=("cwiczenia_krasnystaw",)))
    assert h.submitted == []
    assert h.value("fed_sidecar_dropped_total", group="-", reason="group") == 1


def test_alias_to_inactive_group_is_ignored():
    h = Harness()
    h.router.set_groups(["FED-AAAA"], aliases={"cwiczenia_krasnystaw": "FED-BBBB"})
    h.incoming(remote(groups=("cwiczenia_krasnystaw",)))
    assert h.submitted == []


# --- zakres wysylki: duplikaty i tranzyt ---

def test_duplicate_from_two_scoped_groups_sent_once():
    h = Harness()
    assert h.out(sample("position")) is None
    assert h.out(sample("position")) == "duplicate"
    assert len(h.sent) == 1
    h.clock.now += 11
    assert h.out(sample("position")) is None
    assert len(h.sent) == 2


def test_dedup_is_per_federation():
    h = Harness(groups=("FED-AAAA", "FED-BBBB"))
    assert h.out(sample("position"), group="FED-AAAA") is None
    assert h.out(sample("position"), group="FED-BBBB") is None


def test_dedup_is_bounded(monkeypatch):
    monkeypatch.setattr("ots_federation_daemon.router.DEDUP_MAX_ENTRIES", 2)
    h = Harness()
    for n in range(3):
        h.router._remember_sent("FED-AAAA", str(n).encode())
    assert len(h.router._dedup["FED-AAAA"]) == 2


def test_hub_failure_does_not_burn_dedup_slot():
    h = Harness()
    h.hub_error = HubUnavailable("down")
    with pytest.raises(HubUnavailable):
        h.out(sample("position"))
    h.hub_error = None
    assert h.out(sample("position")) is None


def test_incoming_group_in_scope_does_not_echo():
    # zdarzenie wstrzykniete kontem technicznym tej federacji wraca na partner-nts.OUT
    h = Harness()
    h.router.set_scopes({"FED-AAAA": Scope(groups=("partner-nts",))})
    assert h.out(sample("marker"), sender="fed_FED_AAAA", source_group="partner-nts") == "loop"
    assert h.sent == []
    assert h.value("fed_sidecar_dropped_total", group="FED-AAAA", reason="loop") == 1


def test_transit_from_other_federation_needs_explicit_group():
    h = Harness(groups=("FED-AAAA", "FED-BBBB"))
    h.router.set_scopes({"FED-BBBB": Scope(groups=("partner-a",))})
    # konto techniczne federacji A, zdarzenie z grupy partner-a jawnie w zakresie B
    assert h.out(sample("marker"), sender="fed_FED_AAAA", group="FED-BBBB", source_group="partner-a") is None
    assert len(h.sent) == 1


def test_transit_under_scope_all_is_dropped():
    h = Harness(groups=("FED-AAAA", "FED-BBBB"))
    h.router.set_scopes({"FED-BBBB": Scope(all=True)})
    assert h.out(sample("marker"), sender="fed_FED_AAAA", group="FED-BBBB", source_group="partner-a") == "transit"
    assert h.sent == []
    assert h.value("fed_sidecar_dropped_total", group="FED-BBBB", reason="transit") == 1


def test_message_queued_before_scope_narrowed_is_dropped():
    h = Harness()
    h.router.set_scopes({"FED-AAAA": Scope(groups=("a",))})
    assert h.out(sample("position"), source_group="b") == "scope"
    assert h.sent == []
    assert h.out(sample("position"), source_group="a") is None


def test_missing_source_group_is_dropped_unless_scope_all():
    h = Harness()
    h.router.set_scopes({"FED-AAAA": Scope(groups=("a",))})
    assert h.out(sample("position")) == "scope"
    h.router.set_scopes({"FED-AAAA": Scope()})
    assert h.out(sample("position"), source_group="a") == "scope"
    h.router.set_scopes({"FED-AAAA": Scope(all=True)})
    assert h.out(sample("position")) is None


def test_technical_sender_without_source_group_is_dropped_under_groups():
    h = Harness(groups=("FED-AAAA", "FED-BBBB"))
    h.router.set_scopes({"FED-BBBB": Scope(groups=("a",))})
    assert h.out(sample("marker"), sender="fed_FED_AAAA", group="FED-BBBB") is not None
    assert h.sent == []


def scoped_harness(**scope):
    h = Harness()
    h.router.set_scopes({"FED-AAAA": Scope(**scope)})
    h.incoming(remote(uid="ANDROID-bravo0000000001", callsign="BRAVO"))
    return h


def test_dm_from_sender_never_seen_in_scope_is_dropped():
    h = scoped_harness(groups=("a",))
    # nadawca byl widziany tylko w grupie spoza zakresu
    assert h.out(sample("position"), source_group="b") == "scope"
    assert h.out(sample("chat_private"), from_dms=True) == "scope"
    assert [e.event.type for e in h.sent] == []
    assert h.value("fed_sidecar_dropped_total", group="FED-AAAA", reason="scope") == 2


def test_dm_from_sender_seen_in_scope_group_is_forwarded():
    h = scoped_harness(groups=("a",))
    assert h.out(sample("position"), source_group="a") is None
    assert h.out(sample("chat_private"), from_dms=True) is None
    assert [e.event.type for e in h.sent] == ["a-f-G-U-C", "b-t-f"]


def test_in_scope_sender_expires_after_ttl():
    h = scoped_harness(groups=("a",))
    h.out(sample("position"), source_group="a")
    h.clock.now = 601
    asyncio.run(h.router.expire())
    h.incoming(remote(uid="ANDROID-bravo0000000001", callsign="BRAVO"))  # adresat zdalny znow widoczny
    assert h.out(sample("chat_private"), from_dms=True) == "scope"


def test_in_scope_registry_is_per_federation():
    h = Harness(groups=("FED-AAAA", "FED-BBBB"))
    h.router.set_scopes({"FED-AAAA": Scope(groups=("a",)), "FED-BBBB": Scope(groups=("b",))})
    h.incoming(remote(uid="ANDROID-bravo0000000001", callsign="BRAVO"))
    h.incoming(remote(uid="ANDROID-delta0000000001", callsign="DELTA", groups=("FED-BBBB",)))
    h.out(sample("position"), source_group="a")  # w zakresie tylko federacji A
    to_delta = sample("chat_private").replace(
        b"ANDROID-bravo0000000001", b"ANDROID-delta0000000001").replace(b"BRAVO", b"DELTA")
    assert h.out(to_delta, from_dms=True, group="FED-BBBB") == "scope"
    assert h.out(sample("chat_private"), from_dms=True, group="FED-AAAA") is None


def test_narrowing_scope_forgets_senders():
    h = scoped_harness(groups=("a", "b"))
    h.out(sample("position"), source_group="a")
    h.router.set_scopes({"FED-AAAA": Scope(groups=("b",))})
    assert h.out(sample("chat_private"), from_dms=True) == "scope"


def _partner_mission_harness(scope):
    h = BridgeHarness()
    h.marti.missions["z-partnera"] = {"name": "z-partnera", "guid": "g", "creatorUid": "fed_FED_AAAA",
                                      "passwordProtected": False}
    h.bridge.set_groups({"FED-AAAA": object()}, {"FED-AAAA": scope})
    asyncio.run(h.bridge.refresh())
    assert h.bridge.has_record("FED-AAAA", "z-partnera")
    return h


def test_mission_object_removed_from_scope_is_not_sent():
    h = BridgeHarness()
    h.marti.missions["op-1"] = {"name": "op-1", "guid": "g", "creatorUid": "A", "passwordProtected": False}
    asyncio.run(h.bridge.refresh())
    assert h.mission_out(mission_object()) is None
    sent = len(h.sent)
    h.bridge.set_groups({"FED-AAAA": object()}, {"FED-AAAA": Scope(missions=("inna",))})
    assert h.mission_out(mission_object(uid="m-2")) == "mission_unknown"
    assert len(h.sent) == sent


def test_local_object_in_partner_mission_with_empty_scope_is_not_sent():
    h = _partner_mission_harness(Scope())
    assert h.mission_out(mission_object(mission="z-partnera")) == "mission_unknown"
    assert h.sent == []


def test_local_object_in_partner_mission_listed_in_scope_is_sent():
    h = _partner_mission_harness(Scope(missions=("z-partnera",)))
    assert h.mission_out(mission_object(mission="z-partnera")) is None
    assert list(h.sent[-1].event.missionNames) == ["z-partnera"]


def test_incoming_objects_for_partner_mission_accepted_with_empty_scope():
    h = _partner_mission_harness(Scope())
    event = remote("R-OBJ", "CEL", user=False)
    event.event.missionNames.append("z-partnera")
    h.incoming(event)
    root = parse_event(h.submitted[-1][1])
    assert [d.get("mission") for d in root.findall("detail/marti/dest")] == ["z-partnera"]


# --- stage 2: per-federation links ---

def test_router_sends_via_group_link():
    h = Harness(groups=("FED-AAAA", "FED-BBBB"))
    assert h.out(sample("position"), group="FED-BBBB") is None
    assert h.sent_groups == ["FED-BBBB"]
    assert list(h.sent[0].federateGroups) == ["FED-BBBB"]


def test_link_unavailable_propagates():
    from ots_federation_daemon.links import LinkUnavailable
    h = Harness()
    h.hub_error = LinkUnavailable("no link")
    with pytest.raises(LinkUnavailable):
        h.out(sample("position"))


def test_direct_outgoing_carries_group_and_labels():
    h = Harness(groups=("FED-AAAA", "FED-DDDD"))
    h.router.set_direct_labels({"FED-DDDD": ("partner_out", "second")})
    assert h.out(sample("position"), group="FED-DDDD") is None
    assert list(h.sent[0].federateGroups) == ["FED-DDDD", "partner_out", "second"]
    h.clock.now += 11
    assert h.out(sample("position"), group="FED-AAAA") is None
    assert list(h.sent[1].federateGroups) == ["FED-AAAA"]


def test_incoming_with_bound_group_ignores_event_labels():
    h = Harness(groups=("FED-AAAA", "FED-DDDD"))
    h.router.set_direct_labels({"FED-DDDD": ("partner_out",)})
    # labels name another group (and an unknown one): the bound group wins
    h.incoming(remote(groups=("FED-AAAA", "whatever")), group="FED-DDDD")
    assert [group for group, _ in h.submitted] == ["FED-DDDD"]
    h.incoming(remote(uid="R-TWO", callsign="TWO", groups=()), group="FED-DDDD")
    assert [group for group, _ in h.submitted] == ["FED-DDDD", "FED-DDDD"]
    h.incoming(remote(uid="R-THREE", callsign="THREE"), group="FED-ZZZZ")
    assert len(h.submitted) == 2
    assert h.value("fed_sidecar_dropped_total", group="-", reason="group") == 1


def test_hub_incoming_cannot_target_direct_group():
    h = Harness(groups=("FED-AAAA", "FED-DDDD"))
    h.router.set_direct_labels({"FED-DDDD": ()})
    h.incoming(remote(groups=("FED-DDDD",)))
    assert h.submitted == []
    assert h.value("fed_sidecar_dropped_total", group="-", reason="group") == 1


def test_incoming_bound_group_still_rejects_collision_and_hops():
    h = Harness(groups=("FED-AAAA", "FED-DDDD"))
    h.router.set_direct_labels({"FED-DDDD": ()})
    assert h.out(sample("position"), group="FED-AAAA") is None
    h.incoming(remote(uid=LOCAL, callsign="IMPOSTOR", groups=()), group="FED-DDDD")
    assert h.value("fed_sidecar_dropped_total", group="FED-DDDD", reason="collision") == 1
    event = remote(groups=())
    event.federateHops.maxHops = 1
    event.federateHops.currentHops = 3
    h.incoming(event, group="FED-DDDD")
    assert h.value("fed_sidecar_dropped_total", group="FED-DDDD", reason="loop") == 1
    h.incoming(remote(groups=(), provenance="taklab-alfa"), group="FED-DDDD")
    assert h.value("fed_sidecar_dropped_total", group="FED-DDDD", reason="loop") == 2
    assert h.submitted == []


def test_bound_dm_only_to_known_member():
    h = Harness(groups=("FED-AAAA", "FED-DDDD"))
    h.router.set_direct_labels({"FED-DDDD": ()})
    dm = remote_dm('<dest callsign="ALFA"/>')
    del dm.federateGroups[:]
    h.incoming(dm, group="FED-DDDD")
    assert h.submitted == []
    assert membership_drops(h, "FED-DDDD") == 1
    # ALFA is a member of FED-AAAA only, not of the direct federation
    assert h.out(sample("position"), group="FED-AAAA") is None
    h.incoming(dm, group="FED-DDDD")
    assert membership_drops(h, "FED-DDDD") == 2
    h.clock.now += 11
    assert h.out(sample("position"), group="FED-DDDD") is None
    h.incoming(dm, group="FED-DDDD")
    assert [group for group, _ in h.submitted] == ["FED-DDDD"]
