import datetime
import json
import os
import stat

import pytest
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import ec

from ots_federation.daemon_files import write_daemon_files
from ots_federation.pki import CaMissing, ensure_federation_ca, fingerprint, issue_hub_identity, issue_server_identity
from ots_federation.state import Federation, HubSettings, Saved, Scope, ServerRole, State, StateError, StateStore
from ots_federation_daemon.federations import FederationEntry
from ots_federation_daemon.federations import Scope as DScope
from ots_federation_daemon.federations import parse_federations


def test_new_server_gets_ca(tmp_path):
    pem, key = ensure_federation_ca(tmp_path, has_federations=False)
    assert (tmp_path / "ca/ca.pem").read_bytes() == pem
    assert stat.S_IMODE(os.stat(tmp_path / "ca/ca.key").st_mode) == 0o600
    assert b"PRIVATE KEY" in key


def test_existing_ca_reused(tmp_path):
    first = ensure_federation_ca(tmp_path, has_federations=False)
    assert ensure_federation_ca(tmp_path, has_federations=True) == first
    assert ensure_federation_ca(tmp_path, has_federations=False) == first


def test_missing_ca_with_federations_raises(tmp_path):
    with pytest.raises(CaMissing):
        ensure_federation_ca(tmp_path, has_federations=True)
    assert not (tmp_path / "ca").exists()


def test_half_present_ca_raises(tmp_path):
    ensure_federation_ca(tmp_path, has_federations=False)
    (tmp_path / "ca/ca.key").unlink()
    with pytest.raises(CaMissing):
        ensure_federation_ca(tmp_path, has_federations=False)


def test_corrupted_state_raises_and_keeps_file(tmp_path):
    (tmp_path / "state.json").write_text("{not json")
    store = StateStore(tmp_path)
    with pytest.raises(StateError):
        store.load()
    assert (tmp_path / "state.json").read_text() == "{not json"


def test_state_roundtrip_and_mode(tmp_path):
    store = StateStore(tmp_path)
    assert store.load() == State()
    hub = HubSettings("hub:443", "hub", "PEM")
    state = State("srv", hub, [
        Federation("fed-ab12", "FED-AB12", "p", "CA", Scope(False, ("g",), ("m",)), "in",
                   ("pg",), "fedtech", "admin", "2026-12-19")], saved=Saved("srv", hub, True))
    store.save(state)
    assert store.load() == state
    assert stat.S_IMODE(os.stat(tmp_path / "state.json").st_mode) == 0o600


def test_hub_identity_chain_verifies(tmp_path):
    ca_pem, ca_key = ensure_federation_ca(tmp_path, has_federations=False)
    chain, key = issue_hub_identity(ca_pem, ca_key, "srv.example")
    certs = x509.load_pem_x509_certificates(chain)
    assert len(certs) == 2 and certs[1].public_bytes(
        __import__("cryptography").hazmat.primitives.serialization.Encoding.PEM) == ca_pem
    leaf = certs[0]
    assert leaf.subject.rfc4514_string() == "CN=srv.example"
    leaf.verify_directly_issued_by(certs[1])
    assert leaf.not_valid_after_utc - leaf.not_valid_before_utc >= datetime.timedelta(days=729)
    assert b"PRIVATE KEY" in key


def test_fingerprint_format(tmp_path):
    pem, _ = ensure_federation_ca(tmp_path, has_federations=False)
    fp = fingerprint(pem)
    groups = fp.split(" ")
    assert len(groups) == 16 and all(len(g) == 4 for g in groups)


def _state():
    return State("srv", HubSettings("hub:443", "hub", "HUBCA"), [
        Federation("fed-ab12", "FED-AB12", "partner", "CA", Scope(False, ("g",), ("m",)), "in", ("pg",))])


def test_daemon_files_parse_with_daemon_parser(tmp_path):
    write_daemon_files(tmp_path, _state(), tech_identities={"FED-AB12": (b"C", b"K")},
                       ots_ca_pem=b"OTSCA", client_identity=(b"CHAIN", b"TLSKEY"))
    entries = parse_federations((tmp_path / "daemon/federations.json").read_text())
    assert entries == [FederationEntry("FED-AB12", "fed-ab12", "partner",
                                       DScope(False, ("g",), ("m",)), "in", ("pg",), "hub")]
    u, t = tmp_path / "daemon/users", tmp_path / "daemon/tls"
    assert (u / "FED-AB12.pem").read_bytes() == b"C" and (u / "ca.pem").read_bytes() == b"OTSCA"
    assert stat.S_IMODE(os.stat(u / "FED-AB12.key").st_mode) == 0o600
    assert (t / "tls.crt").read_bytes() == b"CHAIN" and (t / "hub-ca.pem").read_bytes() == b"HUBCA"
    assert stat.S_IMODE(os.stat(t / "tls.key").st_mode) == 0o600


def test_daemon_files_written_atomically(tmp_path):
    write_daemon_files(tmp_path, _state(), tech_identities={"FED-AB12": (b"C", b"K")},
                       ots_ca_pem=b"X", client_identity=(b"A", b"B"))
    assert list(tmp_path.rglob("*.tmp")) == []


def test_removed_federation_files_deleted(tmp_path):
    two = _state()
    two.federations.append(Federation("fed-cd34", "FED-CD34", "p2", "CA"))
    ids = {"FED-AB12": (b"C", b"K"), "FED-CD34": (b"C2", b"K2")}
    write_daemon_files(tmp_path, two, tech_identities=ids, ots_ca_pem=b"X", client_identity=(b"A", b"B"))
    one = _state()
    write_daemon_files(tmp_path, one, tech_identities={"FED-AB12": ids["FED-AB12"]}, ots_ca_pem=b"X")
    u = tmp_path / "daemon/users"
    assert sorted(p.name for p in u.iterdir()) == ["FED-AB12.key", "FED-AB12.pem", "ca.pem"]
    assert "FED-CD34" not in (tmp_path / "daemon/federations.json").read_text()
    assert (tmp_path / "daemon/tls/tls.crt").exists()
    one.hub = None
    write_daemon_files(tmp_path, one, tech_identities={"FED-AB12": ids["FED-AB12"]}, ots_ca_pem=b"X")
    assert list((tmp_path / "daemon/tls").iterdir()) == []


def test_state_dirs_are_0700(tmp_path):
    root = tmp_path / "federation"
    ensure_federation_ca(root, has_federations=False)
    StateStore(root).save(_state())
    write_daemon_files(root, _state(), tech_identities={"FED-AB12": (b"C", b"K")},
                       ots_ca_pem=b"X", client_identity=(b"A", b"B"))
    for d in (root, root / "ca", root / "daemon", root / "daemon/tls", root / "daemon/users"):
        assert stat.S_IMODE(os.stat(d).st_mode) == 0o700, d


def _direct(group, direction, ca="PARTNERCA", **kw):
    return Federation(f"fed-{group[-4:].lower()}", group, "p", ca, link="direct", direction=direction, **kw)


def test_old_state_loads_as_hub_links(tmp_path):
    old = {"version": 1, "server_name": "srv", "hub": None, "federations": [
        {"id": "fed-ab12", "group": "FED-AB12", "partner": "p", "partner_ca_pem": "CA"}]}
    (tmp_path / "state.json").write_text(json.dumps(old))
    state = StateStore(tmp_path).load()
    fed = state.federations[0]
    assert (fed.link, fed.direction, fed.partner_address, fed.partner_server_name) == ("hub", "", "", "")
    assert state.server_role == ServerRole(False, 9001)


def test_direct_state_roundtrip(tmp_path):
    state = State("srv", None, [_direct("FED-AB12", "outbound", partner_address="h:1", partner_server_name="h")],
                  ServerRole(True, 9100), Saved("srv", server_role=ServerRole(True, 9100)))
    StateStore(tmp_path).save(state)
    assert StateStore(tmp_path).load() == state


def test_server_identity_has_san_and_both_ekus(tmp_path):
    ca_pem, ca_key = ensure_federation_ca(tmp_path, has_federations=False)
    chain, key = issue_server_identity(ca_pem, ca_key, "srv.example")
    leaf, ca = x509.load_pem_x509_certificates(chain)
    leaf.verify_directly_issued_by(ca)
    assert leaf.subject.rfc4514_string() == "CN=srv.example"
    san = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert san.get_values_for_type(x509.DNSName) == ["srv.example"]
    eku = leaf.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    assert set(eku) == {x509.ExtendedKeyUsageOID.SERVER_AUTH, x509.ExtendedKeyUsageOID.CLIENT_AUTH}
    assert leaf.not_valid_after_utc - leaf.not_valid_before_utc >= datetime.timedelta(days=729)
    assert b"PRIVATE KEY" in key


def test_server_identity_ip_san(tmp_path):
    import ipaddress
    ca_pem, ca_key = ensure_federation_ca(tmp_path, has_federations=False)
    chain, _ = issue_server_identity(ca_pem, ca_key, "203.0.113.7")
    leaf = x509.load_pem_x509_certificates(chain)[0]
    assert leaf.subject.rfc4514_string() == "CN=203.0.113.7"
    san = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert san.get_values_for_type(x509.IPAddress) == [ipaddress.ip_address("203.0.113.7")]
    assert san.get_values_for_type(x509.DNSName) == []


def test_daemon_files_v2_direct_entries_parse(tmp_path):
    state = State("srv", None, [
        _direct("FED-AB12", "outbound", partner_address="[2001:db8::1]:9001", partner_server_name="p.example"),
        _direct("FED-CD34", "inbound")])
    ids = {"FED-AB12": (b"C", b"K"), "FED-CD34": (b"C", b"K")}
    write_daemon_files(tmp_path, state, tech_identities=ids, ots_ca_pem=b"X", client_identity=(b"A", b"B"))
    entries = parse_federations((tmp_path / "daemon/federations.json").read_text())
    assert [(e.link, e.direction, e.partner_address, e.partner_server_name) for e in entries] == [
        ("direct", "outbound", "[2001:db8::1]:9001", "p.example"), ("direct", "inbound", "", "")]


def test_client_identity_without_hub_for_outbound_direct(tmp_path):
    state = State("srv", None, [_direct("FED-AB12", "outbound", partner_address="h:1")])
    ids = {"FED-AB12": (b"C", b"K")}
    write_daemon_files(tmp_path, state, tech_identities=ids, ots_ca_pem=b"X", client_identity=(b"A", b"B"))
    tls = tmp_path / "daemon/tls"
    assert (tls / "tls.crt").exists() and not (tls / "hub-ca.pem").exists()
    # Only an inbound direct link left: no client identity needed any more.
    state.federations = [_direct("FED-AB12", "inbound")]
    write_daemon_files(tmp_path, state, tech_identities=ids, ots_ca_pem=b"X")
    assert not (tls / "tls.crt").exists() and not (tls / "tls.key").exists()


def test_partner_ca_files_written_before_list_and_removed_after(tmp_path, monkeypatch):
    import ots_federation.daemon_files as df
    seen = {}
    real = df.atomic_write

    def spy(path, data, mode=0o600):
        if path.name == "federations.json":
            seen["pem_at_list_write"] = (tmp_path / "daemon/partners/FED-AB12.pem").exists()
            seen["old_pem_at_list_write"] = (tmp_path / "daemon/partners/FED-CD34.pem").exists()
        real(path, data, mode)
    monkeypatch.setattr(df, "atomic_write", spy)
    ids = {"FED-CD34": (b"C", b"K")}
    write_daemon_files(tmp_path, State("srv", None, [_direct("FED-CD34", "inbound")]), tech_identities=ids,
                       ots_ca_pem=b"X")
    ids = {"FED-AB12": (b"C", b"K")}
    write_daemon_files(tmp_path, State("srv", None, [_direct("FED-AB12", "inbound", ca="NEWCA")]),
                       tech_identities=ids, ots_ca_pem=b"X")
    assert seen == {"pem_at_list_write": True, "old_pem_at_list_write": True}
    assert (tmp_path / "daemon/partners/FED-AB12.pem").read_text() == "NEWCA"
    assert not (tmp_path / "daemon/partners/FED-CD34.pem").exists()


def test_hub_federation_has_no_partner_file_and_hub_ca_only_with_hub(tmp_path):
    write_daemon_files(tmp_path, _state(), tech_identities={"FED-AB12": (b"C", b"K")}, ots_ca_pem=b"X",
                       client_identity=(b"A", b"B"))
    assert list((tmp_path / "daemon/partners").iterdir()) == []


def test_server_identity_files_written_and_removed(tmp_path):
    state = State("srv", None, [], ServerRole(True, 9001))
    write_daemon_files(tmp_path, state, tech_identities={}, ots_ca_pem=b"X", server_identity=(b"S", b"SK"))
    tls = tmp_path / "daemon/tls"
    assert (tls / "server.crt").read_bytes() == b"S"
    assert stat.S_IMODE(os.stat(tls / "server.key").st_mode) == 0o600
    state.server_role = ServerRole(False, 9001)
    write_daemon_files(tmp_path, state, tech_identities={}, ots_ca_pem=b"X")
    assert not (tls / "server.crt").exists() and not (tls / "server.key").exists()


@pytest.mark.parametrize("port", [0, -1, 65536, 99999])
def test_state_with_role_port_out_of_range_is_corrupted(tmp_path, port):
    store = StateStore(tmp_path)
    store.save(State())
    raw = json.loads((tmp_path / "state.json").read_text())
    raw["settings"]["server_role"] = {"enabled": True, "port": port}
    (tmp_path / "state.json").write_text(json.dumps(raw))
    with pytest.raises(StateError):
        store.load()


def test_v1_state_values_become_saved_settings(tmp_path):
    """An upgrade keeps what version 1 held: name, hub and role become layer 3."""
    old = {"version": 1, "server_name": "ots-a.example.org",
           "hub": {"address": "hub.example.org:9102", "server_name": "hub.example.org", "ca_pem": "HUBCA"},
           "server_role": {"enabled": True, "port": 9443}, "federations": []}
    (tmp_path / "state.json").write_text(json.dumps(old))
    state = StateStore(tmp_path).load()
    assert state.saved == Saved("ots-a.example.org", HubSettings("hub.example.org:9102", "hub.example.org", "HUBCA"),
                                True, ServerRole(True, 9443))
    assert state.saved.keys() == ["server_name", "hub", "server_role"]


def test_v1_state_without_name_and_hub_leaves_them_to_defaults(tmp_path):
    """Version 1 wrote the role always (off by default): it stays off after the upgrade."""
    old = {"version": 1, "server_name": "", "hub": None,
           "server_role": {"enabled": False, "port": 9001}, "federations": []}
    (tmp_path / "state.json").write_text(json.dumps(old))
    state = StateStore(tmp_path).load()
    assert state.saved == Saved(None, None, False, ServerRole(False, 9001))


def test_v1_state_is_rewritten_as_v2_with_the_same_settings(tmp_path):
    old = {"version": 1, "server_name": "srv", "hub": None, "federations": []}
    (tmp_path / "state.json").write_text(json.dumps(old))
    store = StateStore(tmp_path)
    store.save(store.load())
    raw = json.loads((tmp_path / "state.json").read_text())
    assert raw["version"] == 2
    assert raw["settings"] == {"server_name": "srv", "server_role": {"enabled": False, "port": 9001}}
    assert store.load().saved == Saved("srv", None, False, ServerRole(False, 9001))


def test_v2_saved_hub_removal_is_kept(tmp_path):
    store = StateStore(tmp_path)
    store.save(State(saved=Saved(hub=None, hub_saved=True)))
    assert json.loads((tmp_path / "state.json").read_text())["settings"] == {"hub": None}
    assert store.load().saved == Saved(hub_saved=True)


def test_v2_empty_settings_save_nothing(tmp_path):
    store = StateStore(tmp_path)
    store.save(State("ignored", HubSettings("h:1", "h", "X"), [], ServerRole(True, 1)))
    assert json.loads((tmp_path / "state.json").read_text())["settings"] == {}
    assert store.load() == State()


@pytest.mark.parametrize("settings", ["text", {"server_name": 5}, {"server_role": {"port": "x"}}])
def test_v2_bad_settings_are_corrupted(tmp_path, settings):
    (tmp_path / "state.json").write_text(json.dumps({"version": 2, "settings": settings, "federations": []}))
    with pytest.raises(StateError):
        StateStore(tmp_path).load()


def test_server_files_removed_while_role_waits_for_a_name(tmp_path):
    state = State("srv", None, [], ServerRole(True, 9001))
    write_daemon_files(tmp_path, state, tech_identities={}, ots_ca_pem=b"X", server_identity=(b"S", b"SK"))
    state.server_name = ""
    write_daemon_files(tmp_path, state, tech_identities={}, ots_ca_pem=b"X")
    assert not (tmp_path / "daemon/tls/server.crt").exists()
