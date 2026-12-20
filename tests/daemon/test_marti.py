# tests/fedsidecar/test_marti.py
import asyncio

import pytest

from ots_federation_daemon.marti import MartiClient, MartiError, OtsAdminClient
from tests.daemon.fake_marti import FakeMarti
from tests.daemon.tls_material import ots_material, write_identity


@pytest.fixture
def marti(tmp_path):
    material = ots_material()
    fake = FakeMarti(material)
    port = fake.start()
    identity = write_identity(tmp_path / "users", material)
    client = MartiClient(identity, port=port, server_name="opentakserver", timeout=5.0)
    yield fake, client
    fake.stop()


def test_create_mission_sends_cert_query_and_returns_owner_ticket(marti):
    fake, client = marti
    ticket = asyncio.run(client.create_mission("op-1", creator_uid="fed_FED_AAAA", group="FED-AAAA",
                                               description="opis", tool="public"))
    method, path, query, _, _ = fake.calls[-1]
    assert (method, path) == ("PUT", "/Marti/api/missions/op-1")
    assert query == {"creatorUid": "fed_FED_AAAA", "group": "FED-AAAA", "description": "opis", "tool": "public"}
    assert (ticket.name, ticket.guid, ticket.token, ticket.owner) == ("op-1", "guid-op-1", "jwt-test", True)


def test_get_mission_returns_none_for_404(marti):
    fake, client = marti
    assert asyncio.run(client.get_mission("brak")) is None
    fake.missions["op-1"] = {"name": "op-1", "guid": "g", "passwordProtected": False}
    assert asyncio.run(client.get_mission("op-1"))["guid"] == "g"


def test_subscribe_returns_subscriber_ticket(marti):
    fake, client = marti
    fake.missions["op-1"] = {"name": "op-1", "guid": "g", "passwordProtected": False}
    ticket = asyncio.run(client.subscribe("op-1", "fed_FED_AAAA"))
    assert fake.calls[-1][2] == {"uid": "fed_FED_AAAA"}
    assert ticket.owner is False and ticket.token == "jwt-test"


def test_add_and_remove_uids_use_bearer_token(marti):
    fake, client = marti
    fake.missions["op-1"] = {"name": "op-1", "guid": "g", "passwordProtected": False, "uids": []}
    asyncio.run(client.add_uids("op-1", "jwt-test", ["u1", "u2"], "fed_FED_AAAA"))
    method, path, query, body, headers = fake.calls[-1]
    assert (method, path, body) == ("PUT", "/Marti/api/missions/op-1/contents", b'{"uids": ["u1", "u2"]}')
    # OTS zapisuje creatorUid z zapytania w mission_changes (NOT NULL)
    assert query == {"creatorUid": "fed_FED_AAAA"}
    assert headers["Authorization"] == "Bearer jwt-test"
    asyncio.run(client.remove_uid("op-1", "jwt-test", "u1", "fed_FED_AAAA"))
    assert fake.calls[-1][:3] == ("DELETE", "/Marti/api/missions/op-1/contents",
                                  {"uid": "u1", "creatorUid": "fed_FED_AAAA"})
    assert [u["data"] for u in fake.missions["op-1"]["uids"]] == ["u2"]


def test_set_keywords_sends_json_list_with_bearer_token(marti):
    fake, client = marti
    fake.missions["op-1"] = {"name": "op-1", "guid": "g", "passwordProtected": False, "uids": []}
    asyncio.run(client.set_keywords("op-1", "jwt-test", ["taklab-origin:taklab-bravo"]))
    method, path, _, body, headers = fake.calls[-1]
    assert (method, path, body) == ("PUT", "/Marti/api/missions/op-1/keywords", b'["taklab-origin:taklab-bravo"]')
    assert headers["Authorization"] == "Bearer jwt-test"
    assert fake.missions["op-1"]["keywords"] == ["taklab-origin:taklab-bravo"]


def test_server_error_raises_marti_error_with_status(marti):
    fake, client = marti
    fake.fail_next = (500, b"boom")
    with pytest.raises(MartiError) as info:
        asyncio.run(client.get_mission("op-1"))
    assert info.value.status == 500


def test_unreachable_server_raises_marti_error(tmp_path):
    identity = write_identity(tmp_path / "users", ots_material())
    client = MartiClient(identity, port=1, timeout=1.0)
    with pytest.raises(MartiError) as info:
        asyncio.run(client.get_mission("op-1"))
    assert info.value.status is None


def test_admin_client_logs_in_once_and_lists_missions():
    fake = FakeMarti()
    port = fake.start()
    try:
        fake.missions["op-1"] = {"name": "op-1", "guid": "g", "passwordProtected": False}
        client = OtsAdminClient("tajne", port=port, timeout=5.0)
        assert [m["name"] for m in asyncio.run(client.list_missions())] == ["op-1"]
        assert [m["name"] for m in asyncio.run(client.list_missions())] == ["op-1"]
        assert [c[1] for c in fake.calls] == ["/api/login", "/api/missions", "/api/missions"]
        assert fake.calls[0][3] == b'{"username": "administrator", "password": "tajne"}'
    finally:
        fake.stop()


def test_create_existing_mission_returns_subscriber_ticket(marti):
    fake, client = marti
    kwargs = dict(creator_uid="u", group="FED-AAAA", description="", tool="public")
    assert asyncio.run(client.create_mission("op-1", **kwargs)).owner is True
    assert asyncio.run(client.create_mission("op-1", **kwargs)).owner is False


def test_delete_mission_sends_bearer_token(marti):
    fake, client = marti
    fake.missions["op-1"] = {"name": "op-1", "guid": "g"}
    asyncio.run(client.delete_mission("op-1", "jwt-test", "fed_FED_AAAA"))
    method, path, query, _, headers = fake.calls[-1]
    assert (method, path) == ("DELETE", "/Marti/api/missions/op-1")
    assert query == {"creatorUid": "fed_FED_AAAA"}
    assert headers["Authorization"] == "Bearer jwt-test"
    assert "op-1" not in fake.missions


def test_mission_name_is_percent_encoded(marti):
    fake, client = marti
    assert asyncio.run(client.get_mission("a b/c")) is None
    assert fake.calls[-1][1] == "/Marti/api/missions/a%20b%2Fc"


def test_non_json_body_raises_marti_error_with_status(marti):
    fake, client = marti
    fake.fail_next = (200, b"<html>nie json</html>")
    with pytest.raises(MartiError) as info:
        asyncio.run(client.get_mission("op-1"))
    assert info.value.status == 200


def test_wrong_server_name_raises_marti_error(tmp_path):
    material = ots_material()
    fake = FakeMarti(material)
    port = fake.start()
    try:
        identity = write_identity(tmp_path / "users", material)
        client = MartiClient(identity, port=port, server_name="inna-nazwa", timeout=5.0)
        with pytest.raises(MartiError) as info:
            asyncio.run(client.get_mission("op-1"))
        assert info.value.status is None
    finally:
        fake.stop()


def test_missing_identity_files_raise_marti_error(tmp_path):
    identity = write_identity(tmp_path / "users", ots_material())
    identity.key.unlink()
    with pytest.raises(MartiError) as info:
        asyncio.run(MartiClient(identity, port=1, timeout=1.0).get_mission("op-1"))
    assert info.value.status is None


@pytest.fixture
def admin_fake():
    fake = FakeMarti()
    port = fake.start()
    yield fake, OtsAdminClient("tajne", port=port, timeout=5.0)
    fake.stop()


def test_admin_lists_two_pages(admin_fake):
    fake, client = admin_fake
    fake.listing = [{"name": f"m{i}"} for i in range(150)]
    assert len(asyncio.run(client.list_missions())) == 150
    pages = [c[2]["page"] for c in fake.calls if c[1] == "/api/missions"]
    assert pages == ["1", "2"]


def test_admin_page_cap_raises_instead_of_truncating(admin_fake, monkeypatch):
    fake, client = admin_fake
    monkeypatch.setattr("ots_federation_daemon.marti.MAX_LIST_PAGES", 2)
    fake.listing = [{"name": f"m{i}"} for i in range(500)]
    with pytest.raises(MartiError):
        asyncio.run(client.list_missions())


def test_admin_relogs_in_after_401(admin_fake):
    fake, client = admin_fake
    fake.missions["op-1"] = {"name": "op-1"}
    asyncio.run(client.list_missions())
    fake.reject_next_list = 1
    assert [m["name"] for m in asyncio.run(client.list_missions())] == ["op-1"]
    assert [c[1] for c in fake.calls].count("/api/login") == 2


def test_admin_second_consecutive_401_raises(admin_fake):
    fake, client = admin_fake
    fake.reject_next_list = 2
    with pytest.raises(MartiError) as info:
        asyncio.run(client.list_missions())
    assert info.value.status == 401


def test_admin_bad_pagination_payload_raises_marti_error(admin_fake):
    fake, client = admin_fake
    fake.fail_next = (200, b'{"results": "x", "total_pages": "many"}')
    client._token = "tok-admin"
    with pytest.raises(MartiError) as info:
        asyncio.run(client.list_missions())
    assert info.value.status == 200
