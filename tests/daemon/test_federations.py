import itertools
import json

import pytest

from ots_federation_daemon.federations import (
    GROUP_PATTERN, FederationEntry, InvalidFederations, Scope, dump_federations, new_group_name,
    parse_federations,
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
    json.dumps({"version": 2, "federations": []}), json.dumps({"federations": []}), "[]", "{",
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
