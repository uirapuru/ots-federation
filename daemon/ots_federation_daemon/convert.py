"""Zamiana CoT XML <-> FederatedEvent.

Odwzorowuje ProtoBufHelper.java z TAK Server 5.7-RELEASE-14 (cot2protoBuf,
proto2cot), zeby partner TAK Server widzial te same obiekty. Odstepstwa
(spec podprojektu 2, tabela "Zamiana CoT <-> FederatedEvent"):
- <dest mission> usuwamy (etap A), a _taklab_origin nie opuszcza srodowiska;
- w przychodzacych usuwamy kazdy atrybut mission z kazdego <dest> w calym
  detail (R9): OTS rozsyla taki <dest> do subskrybentow misji bez sprawdzania
  grup; <dest>, ktoremu nie zostal callsign ani uid, znika w calosci;
- przychodzace ptpCallsigns i ptpUids wracaja jako <marti><dest>, bo OTS
  kieruje wiadomosc prywatna wylacznie po tym elemencie (F4);
- nazwy misji obiektu wychodzacego trafiaja do GeoEvent.missionNames
  (cot_to_event(mission_names=...)); mission_dest_names czyta je z <dest mission>,
  a add_mission_dests dopisuje <marti><dest mission> dla OTS (F6) - to osobne
  funkcje, stripowanie z R9 zostaje bez zmian;
- <detail> powstaje zawsze, takze gdy pole other jest puste.
XML od partnera czytamy bez encji, bez sieci i bez DOCTYPE, do 256 KiB (D11).
"""

import base64
import binascii
import copy
import math
import re
import time
import uuid
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone

from lxml import etree

from ots_federation_daemon.proto import fig_pb2
from ots_federation_daemon.names import server_id, sidecar_common_name

MAX_EVENT_BYTES = 256 * 1024
ORIGIN_TAG = "_taklab_origin"
MAX_HOPS = 1
# Limit przy odbiorze: hub dolicza jeden skok, a TAK Server partnera dolicza
# swoj juz przy wysylce, wiec jego zdarzenia przychodza z currentHops=2.
# Przed petla chroni przede wszystkim federateProvenance.
INCOMING_MAX_HOPS = 2
DEFAULT_CE_LE = 999999.0
DELETE_STALE_MS = 20_000
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_TIME = re.compile(
    r"^([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})(?:\.([0-9]+))?(Z|[+-][0-9]{2}:?[0-9]{2})?$")
_PARSER = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False,
                          remove_comments=True, remove_pis=True, huge_tree=False)


class ConversionError(ValueError):
    pass


def parse_xml(data: bytes | str, *, root_tag: str) -> etree._Element:
    raw = data.encode() if isinstance(data, str) else bytes(data)
    if len(raw) > MAX_EVENT_BYTES:
        raise ConversionError(f"dokument ma {len(raw)} B, limit to {MAX_EVENT_BYTES} B")
    if b"<!DOCTYPE" in raw or b"<!ENTITY" in raw:
        raise ConversionError("DOCTYPE i encje sa zabronione")
    try:
        root = etree.fromstring(raw, _PARSER)
    except etree.XMLSyntaxError as exc:
        raise ConversionError(f"niepoprawny XML: {exc}") from exc
    if root.getroottree().docinfo.doctype:
        raise ConversionError("DOCTYPE i encje sa zabronione")
    if root.tag != root_tag:
        raise ConversionError(f"korzen <{root.tag}>, oczekiwano <{root_tag}>")
    return root


def parse_event(data: bytes | str) -> etree._Element:
    return parse_xml(data, root_tag="event")


def cot_millis(value: str | None) -> int:
    if not value:
        raise ConversionError("brak czasu zdarzenia")
    match = _TIME.match(value.strip())
    if not match:
        raise ConversionError(f"zly czas zdarzenia: {value!r}")
    year, month, day, hour, minute, second = (int(part) for part in match.groups()[:6])
    micro = int((match.group(7) or "")[:6].ljust(6, "0"))
    zone = match.group(8) or "Z"
    if zone == "Z":
        tz = timezone.utc
    else:
        digits = zone[1:].replace(":", "")
        offset = timedelta(hours=int(digits[:2]), minutes=int(digits[2:]))
    try:
        if zone != "Z":
            tz = timezone(offset if zone[0] == "+" else -offset)
        moment = datetime(year, month, day, hour, minute, second, micro, tzinfo=tz)
    except ValueError as exc:
        raise ConversionError(f"zly czas zdarzenia: {value!r}") from exc
    return (moment - _EPOCH) // timedelta(milliseconds=1)


def cot_time(millis: int) -> str:
    try:
        moment = _EPOCH + timedelta(milliseconds=millis)
    except (OverflowError, ValueError) as exc:
        raise ConversionError(f"czas poza zakresem: {millis}") from exc
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def _now_ms() -> int:
    return int(time.time() * 1000)


def _number(element, name: str, default: float) -> float:
    value = element.get(name)
    if value is None:
        raise ConversionError(f"<{element.tag}> bez atrybutu {name}")
    try:
        number = float(value)
    except ValueError:
        return default
    # Jak przy blednej liczbie w ProtoBufHelper: NaN i inf daja wartosc domyslna.
    return number if math.isfinite(number) else default


def _integer(value: str | None) -> int:
    try:
        number = int(value or "")
    except ValueError:
        return 0
    # Java Integer.parseInt rzuca przy przepelnieniu, a ProtoBufHelper daje wtedy 0.
    return number if -(2**31) <= number < 2**31 else 0


def _required(root, name: str) -> str:
    value = root.get(name)
    if value is None:
        raise ConversionError(f"<event> bez atrybutu {name}")
    return value


def _format(number: float) -> str:
    if not math.isfinite(number):
        raise ConversionError("liczba nieskonczona albo NaN w zdarzeniu")
    return repr(float(number))


def _envelope(geo: fig_pb2.GeoEvent, group: str, env: str) -> fig_pb2.FederatedEvent:
    return fig_pb2.FederatedEvent(
        event=geo,
        federateGroups=[group],
        federateHops=fig_pb2.FederateHops(maxHops=MAX_HOPS, currentHops=0),
        federateProvenance=[fig_pb2.FederateProvenance(
            federationServerId=server_id(env), federationServerName=sidecar_common_name(env))],
    )


def cot_to_event(cot, *, group: str, env: str,
                 mission_names: Iterable[str] = ()) -> fig_pb2.FederatedEvent:
    root = cot if isinstance(cot, etree._Element) else parse_event(cot)
    geo = fig_pb2.GeoEvent(
        uid=_required(root, "uid"), type=_required(root, "type"),
        coordSource=_required(root, "how"),
        sendTime=cot_millis(root.get("time")), startTime=cot_millis(root.get("start")),
        staleTime=cot_millis(root.get("stale")))
    point = root.find("point")
    if point is None:
        raise ConversionError("<event> bez <point>")
    geo.lat = _number(point, "lat", 0.0)
    geo.lon = _number(point, "lon", 0.0)
    geo.hae = _number(point, "hae", 0.0)
    geo.ce = _number(point, "ce", DEFAULT_CE_LE)
    geo.le = _number(point, "le", DEFAULT_CE_LE)
    for attribute, field in (("access", "access"), ("caveat", "caveat"),
                             ("releasableTo", "releaseableTo")):
        value = root.get(attribute)
        if value:
            setattr(geo, field, value)
    detail = root.find("detail")
    if detail is not None:
        _detail_to_geo(copy.deepcopy(detail), geo)
    for name in mission_names:
        if name and name not in geo.missionNames:
            geo.missionNames.append(name)
    return _envelope(geo, group, env)


def _detail_to_geo(detail, geo: fig_pb2.GeoEvent) -> None:
    for origin in detail.findall(ORIGIN_TAG):
        detail.remove(origin)
    track = detail.find("track")
    if track is not None and track.get("speed") is not None and track.get("course") is not None:
        detail.remove(track)
        geo.speed = _number(track, "speed", 0.0)
        geo.course = _number(track, "course", 0.0)
    status = detail.find("status")
    if status is not None and status.get("battery") is not None and status.get("readiness") is None:
        detail.remove(status)
        geo.battery = _integer(status.get("battery"))
    ploc = detail.find("precisionlocation")
    if ploc is not None and ploc.get("geopointsrc") is not None and ploc.get("altsrc") is not None:
        detail.remove(ploc)
        geo.ploc = ploc.get("geopointsrc")
        geo.palt = ploc.get("altsrc")
    image = detail.find("image")
    if image is not None:
        try:
            data = base64.b64decode(image.text or "", validate=False)
        except (binascii.Error, ValueError) as exc:
            raise ConversionError(f"<image> nie jest base64: {exc}") from exc
        geo.binary.CopyFrom(fig_pb2.BinaryBlob(type=fig_pb2.IMAGE, data=data))
        image.text = ""
    for marti in detail.findall("marti"):
        for dest in marti.findall("dest"):
            if dest.get("mission") is not None:
                marti.remove(dest)
                continue
            if dest.get("callsign"):
                geo.ptpCallsigns.append(dest.get("callsign"))
            if dest.get("uid"):
                geo.ptpUids.append(dest.get("uid"))
    geo.other = etree.tostring(detail, encoding="unicode", with_tail=False)


def _local_name(name) -> str:
    return name.rsplit("}", 1)[-1] if isinstance(name, str) else ""


def _strip_mission_dests(detail) -> None:
    """Usuwa misje z <dest> w calym detail, tak jak je widzi OTS (find_all("dest"))."""
    for dest in [el for el in detail.iter() if _local_name(el.tag) == "dest"]:
        missions = [name for name in dest.attrib if _local_name(name) == "mission"]
        if not missions:
            continue
        for name in missions:
            del dest.attrib[name]
        if not any(_local_name(name) in ("callsign", "uid") for name in dest.attrib):
            dest.getparent().remove(dest)


def mission_dest_names(root) -> list[str]:
    """Nazwy misji z kazdego <dest mission> w zdarzeniu, jak widzi je OTS (find_all)."""
    names: list[str] = []
    detail = root.find("detail")
    if detail is None:
        return names
    for element in detail.iter():
        if _local_name(element.tag) != "dest":
            continue
        for attribute, value in element.attrib.items():
            if _local_name(attribute) == "mission" and value and value not in names:
                names.append(value)
    return names


def add_mission_dests(cot: bytes, names: Iterable[str]) -> bytes:
    """Doklada <marti><dest mission="X"/></marti> - OTS dopisze obiekt do misji (F6)."""
    wanted: list[str] = []
    for name in names:
        if name and name not in wanted:
            wanted.append(name)
    if not wanted:
        return cot
    root = parse_event(cot)
    present = set(mission_dest_names(root))
    detail = root.find("detail")
    if detail is None:
        detail = etree.SubElement(root, "detail")
    marti = detail.find("marti")
    if marti is None:
        marti = etree.SubElement(detail, "marti")
    try:
        for name in wanted:
            if name not in present:
                etree.SubElement(marti, "dest").set("mission", name)
        return etree.tostring(root)
    except (ValueError, TypeError) as exc:
        raise ConversionError(f"zla nazwa misji: {exc}") from exc


def event_to_cot(event: fig_pb2.FederatedEvent) -> bytes:
    try:
        return _event_to_cot(event)
    except ConversionError:
        raise
    except (ValueError, TypeError, OverflowError) as exc:
        # np. znaki sterujace w polach od partnera (lxml odmawia budowy elementu)
        raise ConversionError(f"zdarzenia nie da sie zapisac jako CoT: {exc}") from exc


def _event_to_cot(event: fig_pb2.FederatedEvent) -> bytes:
    if event.HasField("contact") and event.contact.operation == fig_pb2.DELETE:
        return delete_contact_cot(event.contact.uid, event.contact.callsign)
    if not event.HasField("event"):
        raise ConversionError("zdarzenie bez GeoEvent")
    geo = event.event
    if not geo.uid or not geo.type:
        raise ConversionError("GeoEvent bez uid albo typu")
    root = etree.Element("event")
    for name, value in (("version", "2.0"), ("uid", geo.uid), ("type", geo.type),
                        ("how", geo.coordSource), ("time", cot_time(geo.sendTime)),
                        ("start", cot_time(geo.startTime)), ("stale", cot_time(geo.staleTime))):
        root.set(name, value)
    for attribute, value in (("access", geo.access), ("caveat", geo.caveat),
                             ("releasableTo", geo.releaseableTo)):
        if value:
            root.set(attribute, value)
    point = etree.SubElement(root, "point")
    for name, value in (("lat", geo.lat), ("lon", geo.lon), ("hae", geo.hae),
                        ("ce", geo.ce), ("le", geo.le)):
        point.set(name, _format(value))
    detail = parse_xml(geo.other, root_tag="detail") if geo.other else etree.Element("detail")
    for origin in detail.findall(ORIGIN_TAG):
        detail.remove(origin)
    _strip_mission_dests(detail)
    # Adres nadawcy w JEGO sieci (np. 198.51.100.16:4242:tcp) - ATAK u nas bral go
    # za punkt kontaktu i odpowiadal na czat prywatny wprost tam, z pominieciem
    # serwera, wiec odpowiedz przepadala. Odstepstwo od TAK Server, ktory
    # element przepuszcza (proba z urzadzeniami 1 X 2026).
    for destination in detail.findall("__serverdestination"):
        detail.remove(destination)
    track = etree.SubElement(detail, "track")
    track.set("speed", _format(geo.speed))
    track.set("course", _format(geo.course))
    if detail.find("status") is None:
        etree.SubElement(detail, "status").set("battery", str(geo.battery))
    if detail.find("precisionlocation") is None and (geo.ploc or geo.palt):
        ploc = etree.SubElement(detail, "precisionlocation")
        if geo.ploc:
            ploc.set("geopointsrc", geo.ploc)
        if geo.palt:
            ploc.set("altsrc", geo.palt)
    if geo.HasField("binary") and geo.binary.type == fig_pb2.IMAGE:
        image = detail.find("image")
        if image is not None:
            image.text = base64.b64encode(geo.binary.data).decode()
    if (geo.ptpCallsigns or geo.ptpUids) and detail.find("marti/dest") is None:
        marti = detail.find("marti")
        if marti is None:
            marti = etree.SubElement(detail, "marti")
        for callsign in geo.ptpCallsigns:
            etree.SubElement(marti, "dest").set("callsign", callsign)
        for uid in geo.ptpUids:
            etree.SubElement(marti, "dest").set("uid", uid)
    root.append(detail)
    return etree.tostring(root)


def delete_contact_cot(uid: str, callsign: str, *, now_ms: int | None = None) -> bytes:
    try:
        return _delete_contact_cot(uid, callsign, now_ms=now_ms)
    except ConversionError:
        raise
    except (ValueError, TypeError, OverflowError) as exc:
        raise ConversionError(f"kontaktu nie da sie zapisac jako CoT: {exc}") from exc


def _delete_contact_cot(uid: str, callsign: str, *, now_ms: int | None = None) -> bytes:
    """ContactListEntry DELETE -> CoT t-x-d-d z <link uid> (jak protoBuf2delContact)."""
    now = _now_ms() if now_ms is None else now_ms
    root = etree.Element("event")
    for name, value in (("version", "2.0"), ("uid", str(uuid.uuid4())), ("type", "t-x-d-d"),
                        ("how", "h-g-i-g-o"), ("time", cot_time(now)), ("start", cot_time(now)),
                        ("stale", cot_time(now + DELETE_STALE_MS))):
        root.set(name, value)
    point = etree.SubElement(root, "point")
    for name, value in (("lat", "0.0"), ("lon", "0.0"), ("hae", "0.0"),
                        ("ce", "9999999.0"), ("le", "9999999.0")):
        point.set(name, value)
    detail = etree.SubElement(root, "detail")
    link = etree.SubElement(detail, "link")
    link.set("uid", uid)
    link.set("relation", "none")
    link.set("type", callsign or "none")
    etree.SubElement(detail, "__forcedelete")
    return etree.tostring(root)


def classify_kind(root) -> str:
    """Rodzaj zdarzenia dla metryk (spec, sekcja /metrics)."""
    kind = root.get("type", "")
    if kind.startswith("b-t-f"):
        return "chat"
    if root.find("detail/emergency") is not None or kind.startswith("b-a-"):
        return "alert"
    if kind.startswith("a-"):
        contact = root.find("detail/contact")
        if root.find("detail/takv") is not None or (
                contact is not None and contact.get("endpoint")):
            return "position"
        return "marker"
    if kind.startswith("b-m-p") or kind.startswith("u-d-"):
        return "marker"
    return "other"
