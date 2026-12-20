from datetime import datetime, timezone
from pathlib import Path

import pytest
from lxml import etree

from ots_federation_daemon.proto import fig_pb2
from ots_federation_daemon.convert import (
    ConversionError, add_mission_dests, classify_kind, cot_millis, cot_time, cot_to_event, event_to_cot,
    mission_dest_names, parse_event,
)
from tests.daemon.cot_compare import assert_round_trip

DATA = Path(__file__).parent / "data" / "cot"
SAMPLES = sorted(DATA.glob("*.xml"))
HEAD = ('<event version="2.0" uid="{uid}" type="{type}" how="h-e" time="2026-09-30T10:00:00Z" '
        'start="2026-09-30T10:00:00Z" stale="2026-09-30T10:05:00Z">'
        '<point lat="{lat}" lon="17.0" hae="0" ce="{ce}" le="1"/>')


def cot(detail="", *, uid="u-1", type_="a-f-G-U-C", lat="51.0", ce="5"):
    return (HEAD.format(uid=uid, type=type_, lat=lat, ce=ce) + f"<detail>{detail}</detail></event>").encode()


def sample(name):
    return (DATA / f"{name}.xml").read_bytes()


def test_all_sample_kinds_are_present():
    assert {p.stem for p in SAMPLES} >= {
        "position", "marker", "drawing", "chat_all", "chat_private", "alert", "delete"}


@pytest.mark.parametrize("path", SAMPLES, ids=lambda p: p.stem)
def test_round_trip(path):
    data = path.read_bytes()
    back = event_to_cot(cot_to_event(data, group="FED-TEST", env="alfa"))
    # <__serverdestination> celowo nie wraca (test_golden.test_incoming_drops_server_destination)
    root = etree.fromstring(data)
    for element in root.iter("__serverdestination"):
        element.getparent().remove(element)
    assert_round_trip(etree.tostring(root), back)


def test_outgoing_envelope():
    event = cot_to_event(sample("position"), group="FED-TEST", env="alfa")
    assert list(event.federateGroups) == ["FED-TEST"]
    assert (event.federateHops.maxHops, event.federateHops.currentHops) == (1, 0)
    assert [(p.federationServerId, p.federationServerName) for p in event.federateProvenance] \
        == [("taklab-alfa", "fed-alfa")]


def test_position_fields_move_out_of_detail():
    geo = cot_to_event(sample("position"), group="FED-TEST", env="alfa").event
    expected_ms = int(datetime(2026, 9, 30, 10, tzinfo=timezone.utc).timestamp() * 1000)
    assert (geo.sendTime, geo.startTime) == (expected_ms, expected_ms)
    assert (geo.uid, geo.type, geo.coordSource) == ("ANDROID-alfa000000000001", "a-f-G-U-C", "h-e")
    assert (geo.lat, geo.lon, geo.hae, geo.ce, geo.le) == (51.107883, 17.038538, 152.3, 9.9, 9999999.0)
    assert (geo.speed, geo.course, geo.battery, geo.ploc, geo.palt) == (1.2, 123.4, 87, "GPS", "GPS")
    for tag in ("<track", "<status", "<precisionlocation"):
        assert tag not in geo.other
    assert "<takv" in geo.other


def test_status_with_readiness_stays_in_detail():
    geo = cot_to_event(sample("marker"), group="FED-TEST", env="alfa").event
    assert geo.battery == 0
    assert "<status" in geo.other


def test_private_chat_copies_dest_to_ptp_and_keeps_marti():
    geo = cot_to_event(sample("chat_private"), group="FED-TEST", env="alfa").event
    assert list(geo.ptpCallsigns) == ["BRAVO"]
    assert "<marti>" in geo.other


def test_mission_dest_and_origin_do_not_leave_environment():
    detail = ('<marti><dest mission="tajna"/><dest callsign="X"/></marti>'
              '<_taklab_origin user="jan.kowalski"/>')
    geo = cot_to_event(cot(detail), group="FED-TEST", env="alfa").event
    assert list(geo.ptpCallsigns) == ["X"]
    assert list(geo.missionNames) == []
    assert "mission" not in geo.other and "_taklab_origin" not in geo.other


def test_image_goes_to_binary_and_back():
    geo = cot_to_event(cot("<image>aGVsbG8=</image>"), group="FED-TEST", env="alfa").event
    assert geo.binary.type == fig_pb2.IMAGE and geo.binary.data == b"hello"
    assert "aGVsbG8" not in geo.other
    back = parse_event(event_to_cot(fig_pb2.FederatedEvent(event=geo)))
    assert back.find("detail/image").text == "aGVsbG8="


def test_invalid_numbers_use_tak_server_defaults():
    geo = cot_to_event(cot(lat="abc", ce="x"), group="FED-TEST", env="alfa").event
    assert (geo.lat, geo.ce) == (0.0, 999999.0)


@pytest.mark.parametrize("data", [
    b'<event version="2.0" type="a-f-G" how="h-e" time="2026-09-30T10:00:00Z" '
    b'start="2026-09-30T10:00:00Z" stale="2026-09-30T10:05:00Z"><point lat="1" lon="1" hae="0" ce="1" le="1"/></event>',
    b'<event version="2.0" uid="u" type="a-f-G" how="h-e" time="2026-09-30T10:00:00Z" '
    b'start="2026-09-30T10:00:00Z" stale="2026-09-30T10:05:00Z"/>',
    b'<event version="2.0" uid="u" type="a-f-G" how="h-e" time="wczoraj" '
    b'start="2026-09-30T10:00:00Z" stale="2026-09-30T10:05:00Z"><point lat="1" lon="1" hae="0" ce="1" le="1"/></event>',
    b"<detail/>",
    b"<event",
])
def test_broken_events_are_conversion_errors(data):
    with pytest.raises(ConversionError):
        cot_to_event(data, group="FED-TEST", env="alfa")


def test_rejects_doctype_and_entities():
    bomb = b'<!DOCTYPE event [<!ENTITY a "aaaaaaaaaa">]>' + cot("<remarks>&a;</remarks>")
    with pytest.raises(ConversionError):
        cot_to_event(bomb, group="FED-TEST", env="alfa")
    geo = fig_pb2.GeoEvent(uid="u", type="a-f-G",
                           other='<!DOCTYPE detail [<!ENTITY a "b">]><detail>&a;</detail>')
    with pytest.raises(ConversionError):
        event_to_cot(fig_pb2.FederatedEvent(event=geo))


def test_rejects_oversize_event():
    big = "<remarks>" + "x" * 300_000 + "</remarks>"
    with pytest.raises(ConversionError):
        cot_to_event(cot(big), group="FED-TEST", env="alfa")
    with pytest.raises(ConversionError):
        event_to_cot(fig_pb2.FederatedEvent(
            event=fig_pb2.GeoEvent(uid="u", type="a-f-G", other=f"<detail>{big}</detail>")))


def test_incoming_detail_must_be_detail():
    with pytest.raises(ConversionError):
        event_to_cot(fig_pb2.FederatedEvent(
            event=fig_pb2.GeoEvent(uid="u", type="a-f-G", other="<script/>")))


def test_incoming_adds_dest_for_ptp_without_marti():
    geo = fig_pb2.GeoEvent(uid="u", type="b-t-f", other="<detail/>", ptpCallsigns=["ALFA"],
                           ptpUids=["ANDROID-1"])
    root = parse_event(event_to_cot(fig_pb2.FederatedEvent(event=geo)))
    dests = root.findall("detail/marti/dest")
    assert [(d.get("callsign"), d.get("uid")) for d in dests] == [("ALFA", None), (None, "ANDROID-1")]


def test_incoming_without_other_still_has_point_track_and_status():
    root = parse_event(event_to_cot(fig_pb2.FederatedEvent(
        event=fig_pb2.GeoEvent(uid="u", type="a-f-G", coordSource="m-g", lat=1.5))))
    assert root.find("point").get("lat") == "1.5"
    assert root.find("detail/track") is not None and root.find("detail/status") is not None
    assert root.get("version") == "2.0"


def test_incoming_drops_origin_marker():
    root = parse_event(event_to_cot(fig_pb2.FederatedEvent(event=fig_pb2.GeoEvent(
        uid="u", type="a-f-G", other='<detail><_taklab_origin user="x"/></detail>'))))
    assert root.find("detail/_taklab_origin") is None


def test_delete_contact_becomes_t_x_d_d():
    event = fig_pb2.FederatedEvent(contact=fig_pb2.ContactListEntry(
        operation=fig_pb2.DELETE, uid="ANDROID-9", callsign="BRAVO"))
    root = parse_event(event_to_cot(event))
    assert root.get("type") == "t-x-d-d"
    assert root.find("detail/link").get("uid") == "ANDROID-9"


def test_event_without_geo_or_contact_is_error():
    with pytest.raises(ConversionError):
        event_to_cot(fig_pb2.FederatedEvent())


def test_time_formats():
    ms = cot_millis("2026-09-30T10:00:00Z")
    assert ms == cot_millis("2026-09-30T10:00:00.000Z") == cot_millis("2026-09-30T12:00:00.0000000+02:00")
    assert cot_time(ms) == "2026-09-30T10:00:00.000Z"
    assert cot_time(ms + 7) == "2026-09-30T10:00:00.007Z"


@pytest.mark.parametrize("name,kind", [
    ("position", "position"), ("marker", "marker"), ("drawing", "marker"),
    ("chat_all", "chat"), ("chat_private", "chat"), ("alert", "alert"), ("delete", "other"),
])
def test_classify_kind(name, kind):
    assert classify_kind(parse_event(sample(name))) == kind


def test_emergency_is_alert_regardless_of_type():
    assert classify_kind(parse_event(cot("<emergency>x</emergency>", type_="a-f-G"))) == "alert"


@pytest.mark.parametrize("stamp", ["2026-09-30T10:00:00+99:99", "2026-09-30T10:00:00+2400",
                                   "2026-09-30T10:00:00-24:00", "2026-13-40T10:00:00Z"])
def test_bad_time_zone_is_conversion_error(stamp):
    with pytest.raises(ConversionError):
        cot_millis(stamp)


@pytest.mark.parametrize("millis", [3 * 10**14, -(2**62), 2**62])
def test_time_out_of_range_is_conversion_error(millis):
    with pytest.raises(ConversionError):
        cot_time(millis)
    with pytest.raises(ConversionError):
        event_to_cot(fig_pb2.FederatedEvent(
            event=fig_pb2.GeoEvent(uid="u", type="a-f-G", sendTime=millis)))


@pytest.mark.parametrize("field", ["uid", "type", "coordSource"])
@pytest.mark.parametrize("bad", ["a\x00b", "a\x01b"])
def test_control_chars_in_event_are_conversion_errors(field, bad):
    values = {"uid": "u", "type": "a-f-G", "coordSource": "h-e", field: bad}
    with pytest.raises(ConversionError):
        event_to_cot(fig_pb2.FederatedEvent(event=fig_pb2.GeoEvent(**values)))


@pytest.mark.parametrize("field", ["ptpCallsigns", "ptpUids"])
def test_control_chars_in_ptp_are_conversion_errors(field):
    geo = fig_pb2.GeoEvent(uid="u", type="b-t-f", **{field: ["a\x01b"]})
    with pytest.raises(ConversionError):
        event_to_cot(fig_pb2.FederatedEvent(event=geo))


def test_control_chars_in_contact_are_conversion_errors():
    for uid, callsign in (("a\x00", "X"), ("u", "a\x01")):
        with pytest.raises(ConversionError):
            event_to_cot(fig_pb2.FederatedEvent(contact=fig_pb2.ContactListEntry(
                operation=fig_pb2.DELETE, uid=uid, callsign=callsign)))


@pytest.mark.parametrize("battery", ["99999999999", "-99999999999", "2147483648"])
def test_battery_outside_int32_defaults_to_zero(battery):
    geo = cot_to_event(cot(f'<status battery="{battery}"/>'), group="FED-TEST", env="alfa").event
    assert geo.battery == 0


@pytest.mark.parametrize("bad", ["nan", "inf", "-inf", "1e999"])
def test_non_finite_numbers_use_defaults(bad):
    geo = cot_to_event(cot(lat=bad, ce=bad), group="FED-TEST", env="alfa").event
    assert (geo.lat, geo.ce) == (0.0, 999999.0)


def test_non_finite_outgoing_number_is_conversion_error():
    with pytest.raises(ConversionError):
        event_to_cot(fig_pb2.FederatedEvent(
            event=fig_pb2.GeoEvent(uid="u", type="a-f-G", lat=float("nan"))))


def test_rejects_utf16_doctype():
    data = '<!DOCTYPE event [<!ENTITY a "b">]><event/>'.encode("utf-16")
    with pytest.raises(ConversionError):
        cot_to_event(data, group="FED-TEST", env="alfa")


@pytest.mark.parametrize("other", [
    '<detail><marti><dest mission="M"/></marti></detail>',
    '<detail><cokolwiek><dest mission="M"/></cokolwiek></detail>',
    '<detail><marti xmlns:x="urn:x"><x:dest mission="M"/></marti></detail>',
    '<detail><marti><dest xmlns="urn:x" mission="M"/></marti></detail>',
    '<detail><marti xmlns:x="urn:x"><dest x:mission="M"/></marti></detail>',
])
def test_incoming_mission_dest_never_reaches_ots(other):
    # R9: OTS (generate_mission_change) rozsyla <dest mission> do kazdego subskrybenta misji
    # i zapisuje ja w bazie, bez sprawdzania grup; misje to etap B.
    cot = event_to_cot(fig_pb2.FederatedEvent(event=fig_pb2.GeoEvent(
        uid="u", type="a-f-G", other=other)))
    assert b"mission" not in cot
    assert all(not el.tag.endswith("dest") for el in parse_event(cot).iter())


def test_incoming_mission_attribute_is_removed_but_directed_dest_stays():
    cot = event_to_cot(fig_pb2.FederatedEvent(event=fig_pb2.GeoEvent(
        uid="u", type="b-t-f",
        other='<detail><marti><dest callsign="ALFA" mission="M"/></marti></detail>')))
    dests = parse_event(cot).findall("detail/marti/dest")
    assert [dict(d.attrib) for d in dests] == [{"callsign": "ALFA"}]


def test_mission_names_go_to_geo_event_and_dest_mission_leaves_other():
    cot = (b'<event version="2.0" uid="m-1" type="a-h-G" how="h-e" time="2026-10-10T10:00:00.000Z" '
           b'start="2026-10-10T10:00:00.000Z" stale="2026-10-10T10:10:00.000Z"><point lat="51.1" lon="17.0" '
           b'hae="0" ce="10" le="10"/><detail><contact callsign="CEL"/><marti><dest mission="op-1"/></marti>'
           b'</detail></event>')
    event = cot_to_event(cot, group="FED-AAAA", env="alfa", mission_names=["op-1"])
    assert list(event.event.missionNames) == ["op-1"]
    assert "mission" not in event.event.other and "<marti/>" in event.event.other.replace(" ", "")


def test_mission_dest_names_reads_every_dest_in_detail():
    root = parse_event(b'<event uid="x" type="a-h-G" how="h-e" time="2026-10-10T10:00:00.000Z" '
                       b'start="2026-10-10T10:00:00.000Z" stale="2026-10-10T10:10:00.000Z"><point lat="0" lon="0" '
                       b'hae="0" ce="1" le="1"/><detail><marti><dest mission="op-1"/><dest callsign="A"/></marti>'
                       b'<x><dest mission="op-2"/><dest mission="op-1"/></x></detail></event>')
    assert mission_dest_names(root) == ["op-1", "op-2"]


def test_add_mission_dests_appends_to_existing_marti_or_creates_it():
    bare = (b'<event version="2.0" uid="m-1" type="a-h-G" how="h-e" time="2026-10-10T10:00:00.000Z" '
            b'start="2026-10-10T10:00:00.000Z" stale="2026-10-10T10:10:00.000Z"><point lat="0" lon="0" hae="0" '
            b'ce="1" le="1"/><detail><contact callsign="CEL"/></detail></event>')
    root = parse_event(add_mission_dests(bare, ["op-1", "op-2"]))
    assert [d.get("mission") for d in root.findall("detail/marti/dest")] == ["op-1", "op-2"]
    with_marti = bare.replace(b"<contact callsign=\"CEL\"/>", b'<marti><dest callsign="B"/></marti>')
    root = parse_event(add_mission_dests(with_marti, ["op-1"]))
    assert [(d.get("callsign"), d.get("mission")) for d in root.findall("detail/marti/dest")] == [("B", None), (None, "op-1")]
    assert add_mission_dests(bare, []) == bare


def test_add_mission_dests_escapes_hostile_names_and_skips_empty():
    bare = cot()
    out = add_mission_dests(bare, ['a"/><evil/>', "", "ok"])
    root = parse_event(out)
    assert root.find(".//evil") is None
    assert [d.get("mission") for d in root.findall("detail/marti/dest")] == ['a"/><evil/>', "ok"]


@pytest.mark.parametrize("bad", ["a\x00b", "a\x01b"])
def test_add_mission_dests_bad_name_raises_conversion_error(bad):
    with pytest.raises(ConversionError):
        add_mission_dests(cot(), [bad])


def test_add_mission_dests_malformed_xml_raises_conversion_error():
    with pytest.raises(ConversionError):
        add_mission_dests(b"<event", ["op-1"])


def test_add_mission_dests_deduplicates_names_and_existing_dests():
    base = cot('<marti><dest mission="op-1"/></marti>')
    root = parse_event(add_mission_dests(base, ["op-1", "op-2", "op-2"]))
    assert [d.get("mission") for d in root.findall("detail/marti/dest")] == ["op-1", "op-2"]
