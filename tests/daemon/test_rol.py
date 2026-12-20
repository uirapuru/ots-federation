# tests/fedsidecar/test_rol.py
import json

import pytest

from ots_federation_daemon.rol import (
    RolError, build_rol, classify, mission_metadata, mission_update, parse_rol,
)


def test_build_and_parse_round_trip():
    text = build_rol("create", "mission", {"type": "MissionMetadata", "name": "op-1"})
    assert text.startswith("create mission\n") and text.endswith(";")
    program = parse_rol(text)
    assert (program.operation, program.resource) == ("create", "mission")
    assert program.parameters == {"type": "MissionMetadata", "name": "op-1"}


def test_parse_accepts_tak_server_shape_with_trailing_newline():
    text = 'update mission\n{"changeType":"ADD_CONTENT","missionName":"op-1","content":{"uids":["u1"]}}\n;'
    program = parse_rol(text)
    assert program.parameters["content"]["uids"] == ["u1"]


@pytest.mark.parametrize("text", ["", "create\n{};", "create mission\nnie json;", "create mission\n{}",
                                  "create mission\n[1];", "x" * 300_000])
def test_parse_rejects_malformed_programs(text):
    with pytest.raises(RolError):
        parse_rol(text)


def test_classify_by_shape():
    assert classify({"type": "MissionMetadata", "name": "a"}) == "MissionMetadata"
    assert classify({"changeType": "ADD_CONTENT", "missionName": "a"}) == "MissionUpdateDetails"
    assert classify({"hash": "ab", "name": "f.jpg"}) == "Resource"
    assert classify({"missionName": "a", "parentMissionName": "b"}) == "unknown"


def test_mission_metadata_has_every_tak_server_field():
    data = mission_metadata(name="op-1", creator_uid="fed_FED_AAAA", description="opis",
                            chat_room="", tool="public", guid="g-1")
    assert data["type"] == "MissionMetadata"
    for field in ("name", "creatorUid", "description", "chatRoom", "tool", "boundingPolygon", "bbox",
                  "passwordHash", "path", "classification", "baseLayer", "parentMissionId",
                  "defaultRoleId", "expiration", "inviteOnly", "guid"):
        assert field in data, field
    assert data["passwordHash"] is None and data["expiration"] == -1 and data["inviteOnly"] is False


def test_mission_update_carries_uids_and_mission_context():
    data = mission_update(mission_name="op-1", change_type="ADD_CONTENT", creator_uid="ANDROID-1",
                          uids=["u1"], hashes=[], mission_creator_uid="fed_FED_AAAA",
                          mission_tool="public", mission_description="opis", date_ms=1700000000000)
    assert data["content"] == {"hashes": [], "uids": ["u1"], "paths": None, "after": None}
    assert data["changeType"] == "ADD_CONTENT" and data["missionName"] == "op-1"
    assert data["date"] == 1700000000000 and data["xmlContentForNotification"] is None
    json.dumps(data)


def test_semicolon_inside_json_string_round_trips():
    text = build_rol("create", "mission", {"name": "a;b"})
    assert parse_rol(text).parameters == {"name": "a;b"}


def test_whitespace_heavy_input_is_rejected_quickly():
    import time
    text = "create mission\n{" + " " * 20000 + "x"
    started = time.perf_counter()
    with pytest.raises(RolError):
        parse_rol(text)
    assert time.perf_counter() - started < 1.0
