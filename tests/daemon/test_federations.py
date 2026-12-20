import itertools
import json

import pytest

from ots_federation_daemon.federations import (
    GROUP_PATTERN, FederationEntry, InvalidFederations, Scope, dump_federations, new_group_name,
    parse_address, parse_federations,
)
from ots_federation_daemon.config import ConfigWatcher


def doc(*federations):
    return json.dumps({"version": 1, "federations": list(federations)})


def fed(group="FED-AAAA", **extra):
    return {"group": group, "federation": group.lower(), "partner": "nts", **extra}


def test_parse_minimal_entry_has_empty_scope():
    [e] = parse_federations(
        '{"version":1,"federations":[{"group":"FED-AB12","federation":"fed-ab12","partner":"nts"}]}')
    assert e.scope.empty and e.incoming_group == ""


def test_scope_groups_and_missions_roundtrip():
    entries = [
        FederationEntry("FED-BBBB", "fed-bbbb", "nts"),
        FederationEntry("FED-AAAA", "fed-aaaa", "tak", Scope(False, ("alfa", "bravo"), ("m1",)),
                        "incoming", ("cwiczenia_krasnystaw",)),
        FederationEntry("FED-CCCC", "fed-cccc", "x", Scope(all=True)),
    ]
    text = dump_federations(entries)
    assert [e["group"] for e in json.loads(text)["federations"]] == ["FED-AAAA", "FED-BBBB", "FED-CCCC"]
    assert parse_federations(text) == sorted(entries, key=lambda e: e.group)


def test_empty_list_is_valid():
    assert parse_federations(doc()) == []


@pytest.mark.parametrize("text", [
    json.dumps({"version": 3, "federations": []}), json.dumps({"federations": []}), "[]", "{",
    doc({"group": "FED-AAAA", "federation": "a"}),
    doc(fed(), fed()), doc(fed("FED-AAAI")), doc(fed(scope="x")),
    doc(fed(scope={"all": "yes"})), doc(fed(scope={"groups": "a"})), doc(fed(incoming_group=5)),
    "[" * 100000,
])
def test_rejects_malformed(text):
    with pytest.raises(InvalidFederations):
        parse_federations(text)


@pytest.mark.parametrize("bad", ["a.b", "#", "*", "", "a b", "x" * 65])
def test_rejects_scope_group_with_dot_or_wildcard(bad):
    with pytest.raises(InvalidFederations):
        parse_federations(doc(fed(scope={"groups": [bad]})))
    if bad:  # empty incoming_group means "not set"
        with pytest.raises(InvalidFederations):
            parse_federations(doc(fed(incoming_group=bad)))


@pytest.mark.parametrize("name", ["Ćwiczenie Żółw 2", "a.b #1 *", "x" * 128])
def test_mission_names_allow_spaces_and_letters(name):
    # Missions are only compared, never used as a routing key: ATAK names keep their spaces.
    [entry] = parse_federations(doc(fed(scope={"missions": [name]})))
    assert entry.scope.missions == (name,)


@pytest.mark.parametrize("bad", ["", "a\nb", "tab\there", "x" * 129, 5])
def test_rejects_bad_mission_names(bad):
    with pytest.raises(InvalidFederations):
        parse_federations(doc(fed(scope={"missions": [bad]})))


def test_rejects_bad_version_key_types():
    with pytest.raises(InvalidFederations):
        parse_federations(json.dumps({"version": True, "federations": []}))


@pytest.mark.parametrize("partner", [["FED-BBBB"], ["ze spacja"], "tekst", [1]])
def test_rejects_bad_partner_groups(partner):
    with pytest.raises(InvalidFederations):
        parse_federations(doc(fed(partner_groups=partner)))


def test_rejects_duplicate_partner_group_alias():
    with pytest.raises(InvalidFederations):
        parse_federations(doc(fed("FED-AAAA", partner_groups=["x"]), fed("FED-BBBB", partner_groups=["x"])))


def test_new_group_name_skips_taken_names():
    letters = itertools.cycle("AAAABBBB")
    assert new_group_name({"FED-AAAA"}, choice=lambda alphabet: next(letters)) == "FED-BBBB"


def test_new_group_name_matches_pattern():
    assert GROUP_PATTERN.match(new_group_name(set()))


def test_bad_file_keeps_last_good_entries(tmp_path):
    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "federations.json").write_text(doc(fed()))
    w = ConfigWatcher(cfg, tmp_path / "tls", tmp_path / "users")
    assert [e.group for e in w.poll().entries] == ["FED-AAAA"]
    (cfg / "federations.json").write_text("{")
    assert [e.group for e in w.poll().entries] == ["FED-AAAA"]


def doc2(*federations):
    return json.dumps({"version": 2, "federations": list(federations)})


def fed2(group="FED-AAAA", **extra):
    return {"group": group, "federation": "f", "partner": "p", **extra}


def test_v1_file_parses_as_hub_links():
    entries = parse_federations(doc(fed()))
    assert entries[0].link == "hub"
    assert (entries[0].direction, entries[0].partner_address, entries[0].partner_server_name) == ("", "", "")


def test_v2_direct_outbound_requires_address():
    ok = parse_federations(doc2(fed2(link="direct", direction="outbound",
                                     partner_address="tak.example.org:9102",
                                     partner_server_name="tak.example.org")))[0]
    assert (ok.link, ok.direction, ok.partner_address, ok.partner_server_name) == (
        "direct", "outbound", "tak.example.org:9102", "tak.example.org")
    for extra in ({"link": "direct", "direction": "outbound"},
                  {"link": "direct", "direction": "outbound", "partner_address": "nohost"},
                  {"link": "direct"},
                  {"link": "direct", "direction": "sideways", "partner_address": "a:1"},
                  {"link": "bogus"}):
        with pytest.raises(InvalidFederations):
            parse_federations(doc2(fed2(**extra)))


def test_v2_inbound_rejects_address():
    ok = parse_federations(doc2(fed2(link="direct", direction="inbound")))[0]
    assert (ok.direction, ok.partner_address) == ("inbound", "")
    for extra in ({"partner_address": "a:1"}, {"partner_server_name": "x.example"}):
        with pytest.raises(InvalidFederations):
            parse_federations(doc2(fed2(link="direct", direction="inbound", **extra)))


def test_direction_only_for_direct():
    for extra in ({"direction": "outbound"}, {"partner_address": "a:1"},
                  {"link": "hub", "partner_server_name": "x.example"}):
        with pytest.raises(InvalidFederations):
            parse_federations(doc2(fed2(**extra)))


@pytest.mark.parametrize("value,expected", [
    ("[::1]:9102", ("::1", 9102)), ("[2001:db8::5]:65535", ("2001:db8::5", 65535)),
    ("tak.example.org:9102", ("tak.example.org", 9102)), ("10.0.0.5:1", ("10.0.0.5", 1)),
])
def test_parse_address_accepts_ipv6_brackets(value, expected):
    assert parse_address(value) == expected


@pytest.mark.parametrize("value", [
    "", "host", "host:", ":9102", "host:0", "host:65536", "host:abc", "::1:9102", "[::1]",
    "[::1]9102", "-bad.example:9102", "bad_host:9102", "a b:9102", "[nope]:9102",
])
def test_parse_address_rejects_missing_port_and_port_zero(value):
    with pytest.raises(InvalidFederations):
        parse_address(value)


def test_dump_roundtrip_v2():
    entries = parse_federations(doc2(
        fed2("FED-AAAA", link="direct", direction="outbound", partner_address="[::1]:9102",
             partner_server_name="tak.example.org", partner_groups=["g1"]),
        fed2("FED-BBBB", link="direct", direction="inbound"),
        fed2("FED-CCCC")))
    text = dump_federations(entries)
    assert json.loads(text)["version"] == 2
    assert parse_federations(text) == sorted(entries, key=lambda e: e.group)
