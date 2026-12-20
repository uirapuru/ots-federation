import datetime
import json
import os
import stat

import pytest
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import ec

from ots_federation.daemon_files import write_daemon_files
from ots_federation.pki import CaMissing, ensure_federation_ca, fingerprint, issue_hub_identity
from ots_federation.state import Federation, HubSettings, Scope, State, StateError, StateStore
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
    state = State("srv", HubSettings("hub:443", "hub", "PEM"), [
        Federation("fed-ab12", "FED-AB12", "p", "CA", Scope(False, ("g",), ("m",)), "in",
                   ("pg",), "fedtech", "admin", "2026-12-19")])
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
                       ots_ca_pem=b"OTSCA", hub_identity=(b"CHAIN", b"TLSKEY"))
    entries = parse_federations((tmp_path / "daemon/federations.json").read_text())
    assert entries == [FederationEntry("FED-AB12", "fed-ab12", "partner",
                                       DScope(False, ("g",), ("m",)), "in", ("pg",))]
    u, t = tmp_path / "daemon/users", tmp_path / "daemon/tls"
    assert (u / "FED-AB12.pem").read_bytes() == b"C" and (u / "ca.pem").read_bytes() == b"OTSCA"
    assert stat.S_IMODE(os.stat(u / "FED-AB12.key").st_mode) == 0o600
    assert (t / "tls.crt").read_bytes() == b"CHAIN" and (t / "hub-ca.pem").read_bytes() == b"HUBCA"
    assert stat.S_IMODE(os.stat(t / "tls.key").st_mode) == 0o600


def test_daemon_files_written_atomically(tmp_path):
    write_daemon_files(tmp_path, _state(), tech_identities={"FED-AB12": (b"C", b"K")},
                       ots_ca_pem=b"X", hub_identity=(b"A", b"B"))
    assert list(tmp_path.rglob("*.tmp")) == []


def test_removed_federation_files_deleted(tmp_path):
    two = _state()
    two.federations.append(Federation("fed-cd34", "FED-CD34", "p2", "CA"))
    ids = {"FED-AB12": (b"C", b"K"), "FED-CD34": (b"C2", b"K2")}
    write_daemon_files(tmp_path, two, tech_identities=ids, ots_ca_pem=b"X", hub_identity=(b"A", b"B"))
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
                       ots_ca_pem=b"X", hub_identity=(b"A", b"B"))
    for d in (root, root / "ca", root / "daemon", root / "daemon/tls", root / "daemon/users"):
        assert stat.S_IMODE(os.stat(d).st_mode) == 0o700, d
