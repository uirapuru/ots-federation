"""TLS CoT client for the end-to-end run: sends events as one EUD and records everything it gets.

Adapted from an earlier test of the OTS built-in federation.
"""

import datetime as dt
import re
import socket
import ssl
import threading
import time
import uuid
from dataclasses import dataclass


def stamp(offset: float = 0) -> str:
    moment = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=offset)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-4] + "Z"


@dataclass
class Received:
    at: float
    uid: str
    type: str
    xml: str


EVENT_UID = re.compile(r'<event [^>]*?\buid="([^"]*)"')
EVENT_TYPE = re.compile(r'<event [^>]*?\btype="([^"]*)"')
POINT_LAT = re.compile(r'<point [^>]*?\blat="([^"]*)"')


class CotClient:
    def __init__(self, port: int, cert: str, key: str, callsign: str) -> None:
        self.callsign = callsign
        self.uid = f"TEST-{callsign}"
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        ctx.load_cert_chain(cert, key)
        self._sock = ctx.wrap_socket(socket.create_connection(("127.0.0.1", port), timeout=10))
        self._sock.settimeout(None)
        self._lock = threading.Lock()
        self.received: list[Received] = []
        self._closed = False
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self) -> None:
        buf = b""
        while not self._closed:
            try:
                data = self._sock.recv(65536)
            except OSError:
                return
            if not data:
                return
            buf += data
            while b"</event>" in buf:
                raw, buf = buf.split(b"</event>", 1)
                xml = raw.decode(errors="replace")
                start = xml.find("<event")
                if start < 0:
                    continue
                xml = xml[start:] + "</event>"
                uid = EVENT_UID.search(xml)
                kind = EVENT_TYPE.search(xml)
                with self._lock:
                    self.received.append(Received(time.time(), uid.group(1) if uid else "",
                                                  kind.group(1) if kind else "", xml))

    def send(self, xml: str) -> None:
        self._sock.sendall(xml.encode())

    def close(self) -> None:
        self._closed = True
        try:
            # shutdown() first: close() alone leaves the connection open while the reader thread
            # still sits in recv(), and OTS notices the disconnect only seconds later.
            self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self._sock.close()
        except OSError:
            pass

    # -- what arrived -------------------------------------------------------------

    def events(self, since: float = 0.0) -> list[Received]:
        with self._lock:
            return [r for r in self.received if r.at >= since]

    def positions_of(self, uid: str, since: float = 0.0) -> list[Received]:
        return [r for r in self.events(since) if r.uid == uid and r.type.startswith("a-f-G-U-C")]

    def with_text(self, text: str, since: float = 0.0) -> list[Received]:
        return [r for r in self.events(since) if text in r.xml]

    # -- what to send -----------------------------------------------------------------

    def position(self, lat: float, lon: float = 21.0) -> None:
        self.send(f'<event version="2.0" uid="{self.uid}" type="a-f-G-U-C" how="m-g" time="{stamp()}" '
                  f'start="{stamp()}" stale="{stamp(300)}"><point lat="{lat:.6f}" lon="{lon:.6f}" hae="100" '
                  f'ce="10" le="10"/><detail><contact callsign="{self.callsign}" endpoint="*:-1:stcp"/>'
                  f'<__group name="Cyan" role="Team Member"/>'
                  f'<takv device="test" platform="ATAK-CIV" os="34" version="5.8"/></detail></event>')

    def marker(self, uid: str, name: str, lat: float, lon: float = 21.0) -> None:
        self.send(f'<event version="2.0" uid="{uid}" type="a-h-G" how="h-g-i-g-o" time="{stamp()}" '
                  f'start="{stamp()}" stale="{stamp(3600)}"><point lat="{lat:.6f}" lon="{lon:.6f}" hae="100" '
                  f'ce="10" le="10"/><detail><contact callsign="{name}"/>'
                  f'<link uid="{self.uid}" relation="p-p" type="a-f-G-U-C"/><archive/></detail></event>')

    def chat(self, text: str, to_uid: str = "All Chat Rooms", to_callsign: str = "All Chat Rooms") -> None:
        mid = str(uuid.uuid4())
        dest = f'<marti><dest callsign="{to_callsign}"/></marti>' if to_uid != "All Chat Rooms" else ""
        room = to_callsign
        self.send(f'<event version="2.0" uid="GeoChat.{self.uid}.{to_uid}.{mid}" type="b-t-f" how="h-g-i-g-o" '
                  f'time="{stamp()}" start="{stamp()}" stale="{stamp(86400)}">'
                  f'<point lat="0" lon="0" hae="0" ce="9999999" le="9999999"/><detail>'
                  f'<__chat parent="RootContactGroup" groupOwner="false" messageId="{mid}" chatroom="{room}" '
                  f'id="{to_uid}" senderCallsign="{self.callsign}"><chatgrp uid0="{self.uid}" uid1="{to_uid}" '
                  f'id="{to_uid}"/></__chat><link uid="{self.uid}" type="a-f-G-U-C" relation="p-p"/>'
                  f'<remarks source="BAO.F.ATAK.{self.uid}" to="{to_uid}" time="{stamp()}">{text}</remarks>'
                  f'{dest}</detail></event>')


def lat_of(event: Received) -> str | None:
    match = POINT_LAT.search(event.xml)
    return match.group(1) if match else None
