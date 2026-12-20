import pytest

from ots_federation_daemon.proto import fig_pb2
from ots_federation_daemon.convert import parse_event
from ots_federation_daemon.filters import (
    MemberDirectory, RemoteDirectory, has_own_provenance, incoming_groups,
    incoming_membership_verdict, outgoing_verdict,
)

LOCAL = "ANDROID-local-alfa"


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def cot(detail="", *, uid="u-1", type_="a-f-G-U-C"):
    return parse_event(
        f'<event version="2.0" uid="{uid}" type="{type_}" how="h-e" time="2026-09-30T10:00:00Z" '
        f'start="2026-09-30T10:00:00Z" stale="2026-09-30T10:05:00Z">'
        f'<point lat="0" lon="0" hae="0" ce="0" le="0"/><detail>{detail}</detail></event>')


def directory_with_bravo(clock=None):
    directory = RemoteDirectory(clock=clock or Clock())
    directory.remember_contact("R-BRAVO", "BRAVO")
    return directory


def verdict(root, directory, *, sender=LOCAL, from_dms=False, in_scope=lambda uid: True):
    return outgoing_verdict(sender, root, from_dms=from_dms, directory=directory, in_scope=in_scope)


def test_remember_contact_returns_new_keys_once():
    directory = RemoteDirectory(clock=Clock())
    assert directory.remember_contact("R-1", "BRAVO") == ["R-1", "BRAVO"]
    assert directory.remember_contact("R-1", "BRAVO") == []
    assert directory.dms_keys() == ["BRAVO", "R-1"]


def test_entries_expire_after_ten_minutes_and_refresh_extends_them():
    clock = Clock()
    directory = directory_with_bravo(clock)
    clock.now = 500
    directory.remember_contact("R-BRAVO", "BRAVO")
    clock.now = 1000
    assert directory.expire() == []
    clock.now = 1101
    assert directory.expire() == ["BRAVO", "R-BRAVO"]
    assert not directory.is_remote("R-BRAVO")
    assert not directory.is_remote_callsign("BRAVO")


def test_event_uids_expire_without_dms_keys():
    clock = Clock()
    directory = RemoteDirectory(clock=clock)
    directory.remember_event("MARKER-1")
    assert directory.is_remote("MARKER-1")
    clock.now = 601
    assert directory.expire() == []
    assert not directory.is_remote("MARKER-1")


def test_empty_uid_is_never_remote():
    directory = RemoteDirectory(clock=Clock())
    directory.remember_event("")
    assert not directory.is_remote("")


def test_drops_messages_written_by_technical_users():
    assert verdict(cot(), RemoteDirectory(clock=Clock()), sender="fed_FED_AAAA") == "loop"


def test_drops_remote_event_coming_back():
    directory = RemoteDirectory(clock=Clock())
    directory.remember_event("R-MARKER")
    assert verdict(cot(uid="R-MARKER"), directory) == "loop"


def test_drops_delete_of_remote_object_by_link():
    directory = RemoteDirectory(clock=Clock())
    directory.remember_event("R-MARKER")
    root = cot('<link uid="R-MARKER" relation="none" type="none"/>', uid="del-1", type_="t-x-d-d")
    assert verdict(root, directory) == "loop"


def test_local_position_passes():
    assert verdict(cot(uid=LOCAL), directory_with_bravo()) is None


def test_dms_to_remote_callsign_passes():
    root = cot('<marti><dest callsign="BRAVO"/></marti>', type_="a-f-G")
    assert verdict(root, directory_with_bravo(), from_dms=True) is None


def test_dms_to_remote_uid_passes():
    root = cot('<marti><dest uid="R-BRAVO"/></marti>', type_="a-f-G")
    assert verdict(root, directory_with_bravo(), from_dms=True) is None


def test_dms_to_nobody_remote_is_dropped():
    root = cot('<marti><dest callsign="CHARLIE"/></marti>')
    assert verdict(root, directory_with_bravo(), from_dms=True) == "group"


def test_private_chat_to_remote_user_passes():
    root = cot('<__chat><chatgrp uid0="ANDROID-local-alfa" uid1="R-BRAVO"/></__chat>'
               '<marti><dest callsign="BRAVO"/></marti>', type_="b-t-f")
    assert verdict(root, directory_with_bravo(), from_dms=True) is None


def test_flat_chatgrp_is_accepted():
    root = cot('<chatgrp uid0="ANDROID-local-alfa" uid1="R-BRAVO"/>'
               '<marti><dest callsign="BRAVO"/></marti>', type_="b-t-f")
    assert verdict(root, directory_with_bravo(), from_dms=True) is None


def test_chat_to_local_namesake_is_not_forwarded():
    # R3: lokalny BRAVO ma ten sam callsign co zdalny.
    root = cot('<__chat><chatgrp uid0="ANDROID-local-alfa" uid1="ANDROID-local-bravo"/></__chat>'
               '<marti><dest callsign="BRAVO"/></marti>', type_="b-t-f")
    assert verdict(root, directory_with_bravo(), from_dms=True) == "group"


def test_chat_without_chatgrp_is_not_forwarded_from_dms():
    root = cot('<marti><dest callsign="BRAVO"/></marti>', type_="b-t-f")
    assert verdict(root, directory_with_bravo(), from_dms=True) == "group"


def test_incoming_groups_is_intersection_without_duplicates():
    event = fig_pb2.FederatedEvent(federateGroups=["FED-AAAA", "FED-ZZZZ", "FED-AAAA"])
    assert incoming_groups(event, {"FED-AAAA", "FED-BBBB"}) == ["FED-AAAA"]
    assert incoming_groups(event, set()) == []


def test_own_provenance():
    event = fig_pb2.FederatedEvent(federateProvenance=[
        fig_pb2.FederateProvenance(federationServerId="taklab-alfa", federationServerName="fed-alfa")])
    assert has_own_provenance(event, "alfa")
    assert not has_own_provenance(event, "bravo")


def test_cap_evicts_least_recently_seen_and_reports_its_keys():
    directory = RemoteDirectory(clock=Clock(), max_entries=2)
    directory.remember_contact("R-1", "ONE")
    directory.remember_contact("R-2", "TWO")
    directory.remember_contact("R-1", "ONE")  # odswiezony, wiec najdawniej widziany to R-2
    assert directory.remember_contact("R-3", "THREE") == ["R-3", "THREE"]
    assert not directory.is_remote_contact("R-2")
    assert not directory.is_remote_callsign("TWO")
    assert directory.is_remote_contact("R-1") and directory.is_remote_contact("R-3")
    assert directory.expire() == ["R-2", "TWO"]
    assert directory.expire() == []
    assert len(directory.dms_keys()) == 4


def test_cap_bounds_event_uids():
    directory = RemoteDirectory(clock=Clock(), max_entries=2)
    for uid in ("A", "B", "C"):
        directory.remember_event(uid)
    assert not directory.is_remote("A") and directory.is_remote("C")
    assert directory.expire() == []


def test_forget_uid_drops_linked_callsign_and_returns_dms_keys():
    directory = RemoteDirectory(clock=Clock())
    directory.remember_contact("U1", "ALFA")
    directory.remember_contact("U2", "BRAVO")
    assert directory.forget(uid="U1") == ["ALFA", "U1"]
    assert not directory.is_remote("U1")
    assert not directory.is_remote_callsign("ALFA")
    assert directory.dms_keys() == ["BRAVO", "U2"]
    assert directory.expire() == []


def test_forget_callsign_keeps_uid_and_unknown_keys_are_ignored():
    directory = RemoteDirectory(clock=Clock())
    directory.remember_contact("U1", "ALFA")
    assert directory.forget(callsign="ALFA") == ["ALFA"]
    assert directory.is_remote_contact("U1")
    assert directory.forget(uid="NIKT", callsign="NIKT") == []
    directory.remember_contact("U1", "ALFA")
    assert directory.dms_keys() == ["ALFA", "U1"]


def test_forget_event_only_uid():
    directory = RemoteDirectory(clock=Clock())
    directory.remember_event("E1")
    assert directory.forget(uid="E1") == []
    assert not directory.is_remote("E1")


# --- R9: czlonkostwo w federacji ---

def test_member_directory_remembers_uid_and_callsign_for_ten_minutes():
    clock = Clock()
    members = MemberDirectory(clock=clock)
    members.remember("U-ALFA", "ALFA")
    assert members.has_uid("U-ALFA") and members.has_callsign("ALFA")
    assert not members.has_uid("ALFA") and not members.has_callsign("U-ALFA")
    clock.now = 500
    members.remember("U-ALFA")  # ruch bez pozycji odswieza tylko uid
    clock.now = 601
    members.expire()
    assert members.has_uid("U-ALFA")
    assert not members.has_callsign("ALFA")
    clock.now = 1101
    members.expire()
    assert not members.has_uid("U-ALFA")


def test_member_directory_ignores_empty_values():
    members = MemberDirectory(clock=Clock())
    members.remember("", "")
    assert not members.has_uid("") and not members.has_callsign("")
    assert not members.has_uid(None) and not members.has_callsign(None)


def test_member_directory_is_bounded():
    members = MemberDirectory(clock=Clock(), max_entries=2)
    members.remember("U1", "ONE")
    members.remember("U2", "TWO")
    members.remember("U1", "ONE")  # odswiezony, wiec najdawniej widziany to U2
    members.remember("U3", "THREE")
    assert members.has_uid("U1") and members.has_uid("U3") and not members.has_uid("U2")
    assert members.has_callsign("ONE") and not members.has_callsign("TWO")


def members_alfa():
    members = MemberDirectory(clock=Clock())
    members.remember("U-ALFA", "ALFA")
    return members


@pytest.mark.parametrize("detail", [
    "",
    '<contact callsign="BRAVO"/>',
])
def test_undirected_incoming_needs_no_membership(detail):
    assert incoming_membership_verdict(cot(detail), MemberDirectory(clock=Clock())) is None


@pytest.mark.parametrize("dest", [
    '<dest callsign="ALFA"/>',
    '<dest uid="U-ALFA"/>',
    '<dest callsign="ALFA"/><dest uid="U-ALFA"/>',
    # OTS bierze callsign, gdy jest niepusty, i wtedy nie patrzy na uid
    '<dest callsign="ALFA" uid="U-CHARLIE"/>',
    '<dest callsign="" uid="U-ALFA"/>',
])
def test_incoming_directed_to_members_passes(dest):
    root = cot(f'<marti>{dest}</marti>', type_="b-t-f")
    assert incoming_membership_verdict(root, members_alfa()) is None


@pytest.mark.parametrize("detail", [
    '<marti><dest callsign="CHARLIE"/></marti>',
    '<marti><dest uid="U-CHARLIE"/></marti>',
    # callsign czlonka nie przepuszcza uid kogos innego i odwrotnie
    '<marti><dest uid="ALFA"/></marti>',
    '<marti><dest callsign="U-ALFA"/></marti>',
    # jeden adresat spoza federacji odrzuca cale zdarzenie
    '<marti><dest callsign="ALFA"/><dest callsign="CHARLIE"/></marti>',
    '<marti><dest uid=""/></marti>',
    # OTS szuka <dest> w calym zdarzeniu (find_all), nie tylko w marti
    '<cokolwiek><dest callsign="CHARLIE"/></cokolwiek>',
    '<marti xmlns:x="urn:x"><x:dest callsign="CHARLIE"/></marti>',
    '<marti><dest xmlns="urn:x" callsign="CHARLIE"/></marti>',
])
def test_incoming_directed_to_non_member_is_dropped(detail):
    root = cot(detail, type_="b-t-f")
    assert incoming_membership_verdict(root, members_alfa()) == "membership"


def test_incoming_groups_maps_partner_group_to_federation_group():
    event = fig_pb2.FederatedEvent(federateGroups=["cwiczenia_krasnystaw"])
    assert incoming_groups(event, {"FED-AAAA"}) == []
    assert incoming_groups(event, {"FED-AAAA"}, {"cwiczenia_krasnystaw": "FED-AAAA"}) == ["FED-AAAA"]


def test_incoming_groups_counts_group_and_its_alias_once():
    event = fig_pb2.FederatedEvent(federateGroups=["FED-AAAA", "cwiczenia_krasnystaw"])
    assert incoming_groups(event, {"FED-AAAA"}, {"cwiczenia_krasnystaw": "FED-AAAA"}) == ["FED-AAAA"]


def test_alias_of_inactive_group_is_ignored():
    event = fig_pb2.FederatedEvent(federateGroups=["cwiczenia_krasnystaw"])
    assert incoming_groups(event, {"FED-BBBB"}, {"cwiczenia_krasnystaw": "FED-AAAA"}) == []


def test_foreign_destinations_lists_only_outsiders():
    from ots_federation_daemon.filters import foreign_destinations
    members = MemberDirectory()
    root = cot('<marti><dest callsign="OBCY"/><dest uid="X-1"/></marti>')
    assert foreign_destinations(root, members) == ["callsign=OBCY", "uid=X-1"]


DM_TO_BRAVO = ('<__chat chatroom="BRAVO"><chatgrp uid0="ANDROID-local-alfa" uid1="R-BRAVO"/></__chat>'
               '<marti><dest callsign="BRAVO"/></marti>')


def dm():
    return cot(DM_TO_BRAVO, type_="b-t-f")


def test_dm_from_sender_outside_scope_dropped():
    assert verdict(dm(), directory_with_bravo(), from_dms=True, in_scope=lambda uid: False) == "scope"


def test_dm_from_sender_in_scope_passes():
    seen = []

    def in_scope(uid):
        seen.append(uid)
        return True

    assert verdict(dm(), directory_with_bravo(), from_dms=True, in_scope=in_scope) is None
    assert seen == [LOCAL]


def test_dm_with_scope_all_passes_without_history():
    from ots_federation_daemon.federations import Scope
    scope = Scope(all=True)
    assert verdict(dm(), directory_with_bravo(), from_dms=True,
                   in_scope=lambda uid: scope.all) is None


def test_scope_does_not_affect_non_dm():
    assert verdict(cot(), directory_with_bravo(), in_scope=lambda uid: False) is None
