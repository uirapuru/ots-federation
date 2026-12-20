import json

import pytest

from ots_federation_daemon.config import ConfigWatcher


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def feds(*items):
    return json.dumps({"version": 1, "federations": [{"partner": "nts", **i} for i in items]})


def groups(tmp_path, *names):
    write(tmp_path / "config" / "federations.json", feds(*[{"group": n, "federation": n.lower()} for n in names]))


def identity(tmp_path, group):
    users = tmp_path / "users"
    write(users / f"{group}.pem", f"cert {group}")
    write(users / f"{group}.key", f"key {group}")
    write(users / "ca.pem", "ca")


def watcher(tmp_path):
    return ConfigWatcher(tmp_path / "config", tmp_path / "tls", tmp_path / "users")


def test_missing_configmap_means_no_groups(tmp_path):
    w = watcher(tmp_path)
    snapshot = w.poll()
    assert snapshot.configured == [] and snapshot.active == []
    assert w.poll() is None


def test_group_is_active_only_with_identity(tmp_path):
    groups(tmp_path, "FED-AAAA", "FED-BBBB")
    identity(tmp_path, "FED-AAAA")
    snapshot = watcher(tmp_path).poll()
    assert snapshot.configured == ["FED-AAAA", "FED-BBBB"]
    assert snapshot.active == ["FED-AAAA"]
    assert snapshot.missing_identity == ["FED-BBBB"]
    assert snapshot.identities["FED-AAAA"].cert.name == "FED-AAAA.pem"


def test_poll_reports_only_changes(tmp_path):
    groups(tmp_path, "FED-AAAA")
    w = watcher(tmp_path)
    assert w.poll().active == []
    assert w.poll() is None
    identity(tmp_path, "FED-AAAA")
    assert w.poll().active == ["FED-AAAA"]


def test_removing_group(tmp_path):
    groups(tmp_path, "FED-AAAA", "FED-BBBB")
    w = watcher(tmp_path)
    w.poll()
    groups(tmp_path, "FED-AAAA")
    assert w.poll().configured == ["FED-AAAA"]


def test_corrupted_federations_json_fails_closed(tmp_path, caplog):
    """A broken file keeps the groups (incoming side) but sends nothing: every scope is empty."""
    write(tmp_path / "config" / "federations.json", feds(
        {"group": "FED-AAAA", "federation": "fed-aaaa", "incoming_group": "partner-x",
         "scope": {"all": True, "groups": ["blue"], "missions": ["op"]}}))
    identity(tmp_path, "FED-AAAA")
    w = watcher(tmp_path)
    assert w.poll().entries[0].scope.all is True
    write(tmp_path / "config" / "federations.json", "{")
    snapshot = w.poll()
    assert snapshot.configured == ["FED-AAAA"]
    assert snapshot.entries[0].scope.empty
    assert snapshot.entries[0].incoming_group == "partner-x"
    assert snapshot.missions == []
    assert "federations.json" in caplog.text and "ERROR" in caplog.text


def test_tls_digest_changes_only_with_tls_files(tmp_path):
    write(tmp_path / "tls" / "tls.crt", "cert 1")
    w = watcher(tmp_path)
    first = w.poll().tls_digest
    groups(tmp_path, "FED-AAAA")
    assert w.poll().tls_digest == first
    write(tmp_path / "tls" / "tls.crt", "cert 2")
    assert w.poll().tls_digest != first


def test_hidden_kubelet_files_are_ignored(tmp_path):
    groups(tmp_path, "FED-AAAA")
    w = watcher(tmp_path)
    w.poll()
    write(tmp_path / "config" / "..2026_10_01_10_00_00.123", "kubelet")
    assert w.poll() is None


def test_snapshot_lists_groups_with_missions_flag(tmp_path):
    write(tmp_path / "config" / "federations.json", feds(
        {"group": "FED-AAAA", "federation": "a", "scope": {"missions": ["m1"]}},
        {"group": "FED-BBBB", "federation": "b"},
        {"group": "FED-CCCC", "federation": "c", "scope": {"all": True}},
        {"group": "FED-DDDD", "federation": "d", "scope": {"groups": ["g"]}}))
    identity(tmp_path, "FED-AAAA")
    identity(tmp_path, "FED-BBBB")
    snapshot = watcher(tmp_path).poll()
    # FED-CCCC bez tozsamosci: misje tylko dla grup aktywnych; zakres samych grup nie daje misji
    assert snapshot.missions == ["FED-AAAA"]


def test_snapshot_aliases_only_for_active_groups(tmp_path):
    write(tmp_path / "config" / "federations.json", feds(
        {"group": "FED-AAAA", "federation": "a", "partner_groups": ["cwiczenia_krasnystaw"]},
        {"group": "FED-BBBB", "federation": "b", "partner_groups": ["bez_tozsamosci"]}))
    identity(tmp_path, "FED-AAAA")
    snapshot = watcher(tmp_path).poll()
    assert snapshot.aliases == {"cwiczenia_krasnystaw": "FED-AAAA"}


PEM = '-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n'


def feds2(*items):
    return json.dumps({"version": 2, "federations": [{"partner": "nts", **i} for i in items]})


def direct(group="FED-AAAA", **extra):
    return {"group": group, "federation": group.lower(), "link": "direct", "direction": "inbound", **extra}


def test_snapshot_direct_reads_partner_ca(tmp_path):
    write(tmp_path / "config" / "federations.json", feds2(
        direct("FED-AAAA", partner_groups=["theirs"]),
        {"group": "FED-BBBB", "federation": "b", "partner_groups": ["hubside"]}))
    identity(tmp_path, "FED-AAAA")
    identity(tmp_path, "FED-BBBB")
    write(tmp_path / "config" / "partners" / "FED-AAAA.pem", PEM + "A")
    snapshot = watcher(tmp_path).poll()
    peer = snapshot.direct["FED-AAAA"]
    assert (peer.entry.group, peer.ca_pem) == ("FED-AAAA", (PEM + "A").encode())
    assert snapshot.hub_groups == ["FED-BBBB"]
    assert snapshot.active == ["FED-AAAA", "FED-BBBB"]
    # direct partner groups are outgoing labels: never announced to the hub
    assert snapshot.aliases == {"hubside": "FED-BBBB"}


def test_direct_without_partner_ca_is_missing_identity(tmp_path, caplog):
    write(tmp_path / "config" / "federations.json", feds2(direct("FED-AAAA")))
    identity(tmp_path, "FED-AAAA")
    snapshot = watcher(tmp_path).poll()
    assert snapshot.direct == {}
    assert snapshot.missing_identity == ["FED-AAAA"]
    assert snapshot.active == [] and snapshot.missions == []
    assert "FED-AAAA" in caplog.text


@pytest.mark.parametrize("content", ["  \n", "not a pem"])
def test_direct_with_non_pem_partner_file_is_missing_identity(tmp_path, content):
    write(tmp_path / "config" / "federations.json", feds2(direct("FED-AAAA")))
    identity(tmp_path, "FED-AAAA")
    write(tmp_path / "config" / "partners" / "FED-AAAA.pem", content)
    snapshot = watcher(tmp_path).poll()
    assert snapshot.direct == {} and snapshot.missing_identity == ["FED-AAAA"]


def test_partner_ca_change_changes_digest(tmp_path):
    write(tmp_path / "config" / "federations.json", feds2(direct("FED-AAAA")))
    identity(tmp_path, "FED-AAAA")
    write(tmp_path / "config" / "partners" / "FED-AAAA.pem", PEM + "1")
    w = watcher(tmp_path)
    assert w.poll() is not None
    assert w.poll() is None
    write(tmp_path / "config" / "partners" / "FED-AAAA.pem", PEM + "2")
    snapshot = w.poll()
    assert snapshot is not None and snapshot.direct["FED-AAAA"].ca_pem == (PEM + "2").encode()
