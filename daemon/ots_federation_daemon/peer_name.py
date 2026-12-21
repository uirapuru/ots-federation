"""Discover the name a partner's server certificate presents.

A TAK Server presents CN=takserver / SAN takserver whatever address we dial, so
the configured host cannot be used for gRPC name verification. Trust comes from
the pinned CA bundle only: we handshake with CERT_REQUIRED against it, skip the
hostname check and read the name out of the verified certificate.
"""

import asyncio
import ipaddress
import os
import ssl
import tempfile
from typing import Callable


# Under TLS 1.3 the server checks our client certificate after our side of the
# handshake has finished, so a completed handshake does not mean we were accepted.
ACCEPT_WAIT_S = 1.5
REJECTED_CLIENT_CERT = "the server rejected our client certificate"


class PeerNameError(Exception):
    """The partner could not be reached or its certificate is not trusted."""


class ClientCertRejected(PeerNameError):
    """The partner dropped the connection right after the handshake (our certificate)."""


async def check_accepted(reader: asyncio.StreamReader, wait: float = ACCEPT_WAIT_S) -> str | None:
    """None when the server kept the connection open (an HTTP/2 server waits for our
    preface) or sent data; otherwise the reason it dropped us right after the handshake."""
    try:
        await asyncio.wait_for(reader.read(1), wait)
    except TimeoutError:
        return None
    except ssl.SSLError as exc:
        return f"{REJECTED_CLIENT_CERT} ({exc.reason or exc})"
    except (ConnectionError, OSError) as exc:
        return f"{REJECTED_CLIENT_CERT} ({type(exc).__name__})"
    else:
        if reader.at_eof():
            return f"{REJECTED_CLIENT_CERT} (connection closed after the handshake)"
    return None


def _name_from(cert: dict) -> str:
    sans = cert.get("subjectAltName", ())
    for kind, value in sans:
        if kind == "DNS":
            return value
    for kind, value in sans:
        if kind == "IP Address":
            return value
    for rdn in cert.get("subject", ()):
        for key, value in rdn:
            if key == "commonName":
                return value
    raise PeerNameError("partner certificate carries no usable name")


def _context(root_ca: bytes, cert_chain: bytes, key: bytes) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    # gRPC servers drop a TLS connection that did not negotiate h2.
    ctx.set_alpn_protocols(["h2"])
    try:
        ctx.load_verify_locations(cadata=root_ca.decode())
    except (ssl.SSLError, UnicodeDecodeError) as exc:
        raise PeerNameError(f"invalid partner CA bundle: {exc}") from exc
    # load_cert_chain only takes paths; keep the key on disk for an instant.
    with tempfile.TemporaryDirectory() as directory:
        cert_path, key_path = os.path.join(directory, "c.pem"), os.path.join(directory, "k.pem")
        for path, data in ((cert_path, cert_chain), (key_path, key)):
            fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
        try:
            ctx.load_cert_chain(cert_path, key_path)
        except ssl.SSLError as exc:
            raise PeerNameError(f"invalid client certificate: {exc}") from exc
    return ctx


async def discover_server_name(host: str, port: int, root_ca: bytes, cert_chain: bytes,
                               key: bytes, *, timeout: float = 10.0,
                               confirm_accepted: bool = False,
                               on_handshake: Callable[[], None] | None = None) -> str:
    """confirm_accepted: also wait briefly to see whether the server keeps the connection
    (connection test); the outbound link skips it, gRPC reports a rejection itself.
    on_handshake: called right after the TLS handshake, before that wait."""
    ctx = _context(root_ca, cert_chain, key)
    try:
        ipaddress.ip_address(host)
        sni = None
    except ValueError:
        sni = host
    writer = None
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port, ssl=ctx, server_hostname=sni or ""), timeout)
        cert = writer.get_extra_info("ssl_object").getpeercert()
        if on_handshake is not None:
            on_handshake()
        if confirm_accepted:
            rejected = await check_accepted(reader)
            if rejected:
                raise ClientCertRejected(rejected)
    except ssl.SSLCertVerificationError as exc:
        raise PeerNameError(f"untrusted partner certificate: {exc.verify_message}") from exc
    except ssl.SSLError as exc:
        raise PeerNameError(f"TLS handshake with partner failed: {exc}") from exc
    except (OSError, TimeoutError) as exc:
        raise PeerNameError(f"cannot reach partner {host}:{port}: {exc}") from exc
    finally:
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
    return _name_from(cert)
