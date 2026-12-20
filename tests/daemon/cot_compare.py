"""Porownywanie zdarzen CoT niezaleznie od zapisu.

Normalizacja ze specu (Testy, punkt 1): kolejnosc atrybutow i elementow
<detail>, zapis liczb i czasu, biale znaki, oraz <track> i <status>
dokladane przy zamianie proto -> CoT.
"""

import copy

from lxml import etree

from ots_federation_daemon.convert import cot_millis, parse_event

TIME_ATTRS = ("time", "start", "stale")


def _number_or_text(value: str) -> str:
    try:
        return repr(float(value))
    except ValueError:
        return value


def canonical_element(element) -> bytes:
    clone = copy.deepcopy(element)
    for node in clone.iter():
        if node.text is not None and not node.text.strip():
            node.text = None
        if node.tail is not None and not node.tail.strip():
            node.tail = None
        for name, value in list(node.attrib.items()):
            node.set(name, _number_or_text(value))
    clone.tail = None
    return etree.tostring(clone, method="c14n")


def canonical_detail(xml: str) -> list[bytes]:
    detail = etree.fromstring(xml.encode())
    return sorted(canonical_element(child) for child in detail)


def event_shape(xml: bytes, *, drop_added=frozenset()) -> dict:
    root = parse_event(xml)
    attrs = {name: value for name, value in root.attrib.items() if name != "version"}
    for name in TIME_ATTRS:
        attrs[name] = cot_millis(attrs[name])
    point = {name: float(value) for name, value in root.find("point").attrib.items()}
    detail = root.find("detail")
    children = [] if detail is None else [c for c in detail if c.tag not in drop_added]
    return {"attrs": attrs, "point": point,
            "detail": sorted(canonical_element(c) for c in children)}


def assert_round_trip(original: bytes, back: bytes) -> None:
    detail = parse_event(original).find("detail")
    present = set() if detail is None else {child.tag for child in detail}
    added = {"track", "status"} - present
    assert event_shape(back, drop_added=added) == event_shape(original)
