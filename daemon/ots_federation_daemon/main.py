"""Daemon entry point: python -m ots_federation_daemon."""

import asyncio
import logging
import os
import signal
from contextlib import suppress
from typing import Mapping

from ots_federation_daemon.diagnostics import DiagServer, diag_host, diag_port
from ots_federation_daemon.metrics import METRICS_PORT, Metrics
from ots_federation_daemon.sidecar import Settings, SettingsError, Sidecar

logger = logging.getLogger("ots_federation_daemon")


async def run(environ: Mapping[str, str], stop: asyncio.Event | None = None, *,
              metrics_port: int = METRICS_PORT, sidecar_factory=Sidecar,
              settings_retry_seconds: float = 5.0) -> None:
    stop = stop or asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with suppress(NotImplementedError, RuntimeError, ValueError):
            loop.add_signal_handler(sig, stop.set)
    metrics = Metrics()
    host = diag_host(environ)
    if metrics_port:
        try:
            metrics.serve(metrics_port, host)
        except OSError as exc:
            logger.error("Cannot serve /metrics on %s:%s: %s", host, metrics_port, exc)
    settings = None
    last_reason = None
    while settings is None:
        try:
            settings = Settings.from_env(environ)
        except SettingsError as exc:
            # Wyjscie z procesu = restart kontenera = ryzyko utraty gotowosci poda OTS (R7).
            # Zostajemy bezczynni i ponawiamy odczyt (np. plik hasla tworzy wtyczka).
            if str(exc) != last_reason:
                logger.error("%s - sidecar czeka bezczynnie i ponawia odczyt ustawien", exc)
                last_reason = str(exc)
            try:
                await asyncio.wait_for(stop.wait(), timeout=settings_retry_seconds)
            except asyncio.TimeoutError:
                continue
            return
    sidecar = sidecar_factory(settings, metrics)
    diag = None
    port = diag_port(environ)
    if port:
        diag = DiagServer(status=sidecar.status, drops=metrics.drops, probe=sidecar.probe,
                          host=host, port=port)
        try:
            await diag.start()
        except OSError as exc:
            # bez diagnostyki ruch federacji dziala dalej (R7)
            logger.error("Cannot serve diagnostics on %s:%s: %s", host, port, exc)
            diag = None
    try:
        await sidecar.run(stop)
    finally:
        if diag is not None:
            with suppress(Exception):
                await diag.close()


def main() -> None:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(run(os.environ))


if __name__ == "__main__":
    main()
