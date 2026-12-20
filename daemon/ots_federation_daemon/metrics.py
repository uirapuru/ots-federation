"""Metryki sidecara na porcie 9109 (spec, tabela "/metrics").

Etykieta `group` przyjmuje tylko nazwy z konfiguracji albo stale `-`;
nazw podanych przez partnera nigdy nie wolno przenosic do etykiet.
Metrics.message() i Metrics.drop() same zamieniaja kazda grupe spoza
zbioru z set_groups() na `-` (obrona w glab: wywolujacy tez nie powinien
podawac obcych nazw). Przed pierwszym set_groups() zbior jest pusty.

Kazde drop() dopisuje tez wpis do bufora odrzucen (diagnostics.DropLog),
ktory czyta trasa GET /drops; pole group dostaje te sama etykiete.
"""

from contextlib import suppress
from typing import Iterable

from prometheus_client import CollectorRegistry, Counter, Gauge, start_http_server

from ots_federation_daemon.diagnostics import DropLog

METRICS_PORT = 9109
UNKNOWN_GROUP = "-"


class Metrics:
    def __init__(self, registry: CollectorRegistry | None = None,
                 drops: DropLog | None = None) -> None:
        self.registry = registry or CollectorRegistry()
        self.drops = drops or DropLog()
        self._known: frozenset[str] = frozenset()
        self.messages = Counter(
            "fed_sidecar_messages", "Wiadomosci przekazane przez sidecar",
            ["group", "direction", "kind"], registry=self.registry)
        self.last_message = Gauge(
            "fed_sidecar_last_message_timestamp_seconds", "Czas ostatniej wiadomosci",
            ["group", "direction"], registry=self.registry)
        self.dropped = Counter(
            "fed_sidecar_dropped", "Wiadomosci odrzucone", ["group", "reason"],
            registry=self.registry)
        self.hub_connected = Gauge(
            "fed_sidecar_hub_connected", "1, gdy polaczenie z hubem jest gotowe",
            registry=self.registry)
        self.link_connected = Gauge(
            "fed_sidecar_link_connected", "1 when the federation link of the group is connected",
            ["group"], registry=self.registry)
        self.group_ready = Gauge(
            "fed_sidecar_group_ready", "1, gdy grupa ma tozsamosc i dziala", ["group"],
            registry=self.registry)
        self.queue_depth = Gauge(
            "fed_sidecar_outgoing_queue_depth", "Wiadomosci czekajace w kolejce fed.<grupa>",
            ["group"], registry=self.registry)

    def set_groups(self, known: Iterable[str]) -> None:
        """Grupy z konfiguracji, ktore wolno pokazac w etykiecie `group`."""
        self._known = frozenset(known)

    @property
    def known_groups(self) -> frozenset[str]:
        return self._known

    def _label(self, group: str) -> str:
        return group if group in self._known else UNKNOWN_GROUP

    def message(self, group: str, direction: str, kind: str) -> None:
        group = self._label(group)
        self.messages.labels(group, direction, kind).inc()
        self.last_message.labels(group, direction).set_to_current_time()

    def drop(self, group: str, reason: str, *, direction: str | None = None, **details) -> None:
        """direction i details uzupelniaja kontekst z diagnostics.drop_context()."""
        label = self._label(group)
        self.dropped.labels(label, reason).inc()
        try:
            self.drops.record(label, reason, direction=direction, **details)
        except Exception:
            # bufor diagnostyki nie moze zatrzymac ruchu (R7)
            pass

    def forget_group(self, group: str) -> None:
        for gauge in (self.group_ready, self.queue_depth, self.link_connected):
            with suppress(KeyError):
                gauge.remove(group)

    def serve(self, port: int = METRICS_PORT, host: str = "127.0.0.1") -> None:
        start_http_server(port, addr=host, registry=self.registry)
