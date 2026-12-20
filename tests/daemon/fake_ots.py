"""Atrapa nasluchu eud-ssl OTS: TLS z wymaganym certyfikatem klienta."""

import asyncio
import socket
import ssl
import tempfile
from pathlib import Path

from ots_federation_daemon.convert import parse_event


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class FakeOts:
    def __init__(self, material) -> None:
        directory = Path(tempfile.mkdtemp())
        (directory / "server.pem").write_text(material.server.cert_pem)
        (directory / "server.key").write_text(material.server.key_pem)
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.load_cert_chain(str(directory / "server.pem"), str(directory / "server.key"))
        self.context.verify_mode = ssl.CERT_REQUIRED
        self.context.load_verify_locations(cadata=material.ca.cert_pem)
        self.connections: list[bytearray] = []
        self.writers = []
        self.server = None
        self.stalled = False

    async def start(self, port: int) -> None:
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", port, ssl=self.context)

    async def _handle(self, reader, writer) -> None:
        data = bytearray()
        self.connections.append(data)
        self.writers.append(writer)
        while self.stalled:
            await asyncio.sleep(0.05)
        while chunk := await reader.read(65536):
            data.extend(chunk)

    def events(self, index: int = -1):
        raw = bytes(self.connections[index])
        return [parse_event(part + b"</event>") for part in raw.split(b"</event>") if part.strip()]

    async def stop(self) -> None:
        for writer in self.writers:
            writer.close()
        self.server.close()
        await self.server.wait_closed()
