"""Zgodnosc zamiany z TAK Server: zlote pliki z ProtoBufHelper.java.

Pliki sklada scripts/fed-golden/generate.sh. Po dodaniu probki w
tests/daemon/data/cot uruchom skrypt ponownie.
"""

from pathlib import Path

import pytest
from google.protobuf import text_format
from lxml import etree

from ots_federation_daemon.proto import fig_pb2
from ots_federation_daemon.convert import cot_to_event, event_to_cot
from tests.daemon.cot_compare import canonical_detail, event_shape

DATA = Path(__file__).parent / "data"
SAMPLES = sorted((DATA / "cot").glob("*.xml"))


def _golden(sample: Path) -> fig_pb2.GeoEvent:
    path = DATA / "golden" / f"{sample.stem}.pb.txt"
    assert path.is_file(), f"brak {path.name} - uruchom scripts/fed-golden/generate.sh"
    return text_format.Parse(path.read_text(), fig_pb2.GeoEvent())


@pytest.mark.parametrize("sample", SAMPLES, ids=lambda p: p.stem)
def test_outgoing_matches_tak_server(sample):
    expected = _golden(sample)
    ours = cot_to_event(sample.read_bytes(), group="FED-TEST", env="alfa").event
    assert canonical_detail(ours.other) == canonical_detail(expected.other)
    ours.ClearField("other")
    expected.ClearField("other")
    assert ours == expected


def _without_server_destination(cot: bytes) -> bytes:
    """Swiadome odstepstwo od TAK Server: <__serverdestination> nie wchodzi do OTS.

    Element niesie adres nadawcy w JEGO sieci (np. 198.51.100.16:4242:tcp). ATAK
    po drugiej stronie federacji bral go za punkt kontaktu i odpowiadal na
    czat prywatny wprost pod ten adres, z pominieciem serwera - odpowiedz
    nigdy nie dochodzila (proba z urzadzeniami, 1 X 2026).
    """
    root = etree.fromstring(cot)
    for element in root.iter("__serverdestination"):
        element.getparent().remove(element)
    return etree.tostring(root)


@pytest.mark.parametrize("sample", SAMPLES, ids=lambda p: p.stem)
def test_incoming_matches_tak_server(sample):
    expected = _without_server_destination((DATA / "golden" / f"{sample.stem}.back.xml").read_bytes())
    ours = event_to_cot(fig_pb2.FederatedEvent(event=_golden(sample)))
    assert event_shape(ours) == event_shape(expected)


@pytest.mark.parametrize("sample", ["chat_all"])
def test_incoming_drops_server_destination(sample):
    assert b"__serverdestination" in (DATA / "golden" / f"{sample}.back.xml").read_bytes()
    ours = event_to_cot(fig_pb2.FederatedEvent(event=_golden(DATA / "cot" / f"{sample}.xml")))
    assert b"__serverdestination" not in ours
