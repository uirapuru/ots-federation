"""Tekst ROL <-> dane (spec podprojektu 6, F2).

TAK Server buduje ROL jako "<operacja> <zasob>\n" + JSON + ";" i rozpoznaje
klase JSON po kolejnych probach deserializacji. Nie potrzebujemy ANTLR:
naglowek dzielony po bialych znakach i json.loads (bez regexa: liniowy czas). Ksztalt slownikow odwzorowuje
MissionMetadata, MissionUpdateDetails i Resource z 5.7-RELEASE-14.
"""

import json
from dataclasses import dataclass

MAX_ROL_BYTES = 256 * 1024


class RolError(ValueError):
    pass


@dataclass(frozen=True)
class RolProgram:
    operation: str
    resource: str
    parameters: dict


def parse_rol(text: str) -> RolProgram:
    if not isinstance(text, str) or not text.strip():
        raise RolError("pusty program ROL")
    size = len(text.encode())
    if size > MAX_ROL_BYTES:
        raise RolError(f"program ROL ma {size} B, limit to {MAX_ROL_BYTES} B")
    header, sep, body = text.partition("\n")
    if not sep:
        raise RolError("program ROL nie ma znaku nowej linii po naglowku")
    tokens = header.split()
    if len(tokens) != 2:
        raise RolError("naglowek ROL musi miec dokladnie dwa slowa: operacja i zasob")
    operation, resource = tokens[0].lower(), tokens[1].lower()
    body = body.strip()
    if not body.endswith(";"):
        raise RolError("program ROL musi konczyc sie na ';'")
    try:
        parameters = json.loads(body[:-1])
    except ValueError as exc:
        raise RolError(f"parametry ROL nie sa JSON-em: {exc}") from exc
    if not isinstance(parameters, dict):
        raise RolError("parametry ROL musza byc obiektem JSON")
    return RolProgram(operation, resource, parameters)


def build_rol(operation: str, resource: str, parameters: dict) -> str:
    return f"{operation} {resource}\n{json.dumps(parameters, separators=(',', ':'))};"


def classify(parameters: dict) -> str:
    if parameters.get("type") == "MissionMetadata":
        return "MissionMetadata"
    if "changeType" in parameters:
        return "MissionUpdateDetails"
    if "hash" in parameters:
        return "Resource"
    return "unknown"


def mission_metadata(*, name: str, creator_uid: str, description: str = "", chat_room: str = "",
                     tool: str = "public", guid: str = "", base_layer: str = "", bbox: str = "",
                     path: str = "", classification: str = "") -> dict:
    return {
        "type": "MissionMetadata", "name": name, "creatorUid": creator_uid,
        "description": description or "", "chatRoom": chat_room or "", "tool": tool or "public",
        "boundingPolygon": None, "bbox": bbox or "", "passwordHash": None, "path": path or "",
        "classification": classification or "", "baseLayer": base_layer or "",
        "parentMissionId": None, "defaultRoleId": None, "expiration": -1, "inviteOnly": False,
        "guid": guid or "",
    }


def mission_update(*, mission_name: str, change_type: str, creator_uid: str, uids: list[str],
                   hashes: list[str], mission_creator_uid: str, mission_tool: str,
                   mission_description: str, date_ms: int, mission_chat_room: str = "") -> dict:
    return {
        "content": {"hashes": list(hashes), "uids": list(uids), "paths": None, "after": None},
        "creatorUid": creator_uid, "changeType": change_type, "missionName": mission_name,
        "missionCreatorUid": mission_creator_uid, "missionChatRoom": mission_chat_room or "",
        "missionTool": mission_tool or "public", "missionDescription": mission_description or "",
        "date": int(date_ms), "xmlContentForNotification": None,
    }
