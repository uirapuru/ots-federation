"""Kolejki wychodzace sidecara w RabbitMQ OTS (spec, D3 i D4).

Kolejka fed.<grupa> jest buforem: trwala, najwyzej 1000 wiadomosci
(najstarsze wypadaja), wiadomosc zyje 10 minut. Gdy hub nie odpowiada,
sidecar przestaje pobierac (pause), a wiadomosci czekaja w kolejce.
"""

import asyncio
from typing import Awaitable, Callable

from aio_pika import ExchangeType

from ots_federation_daemon.federations import Scope
from ots_federation_daemon.names import missions_queue, outgoing_queue

QUEUE_ARGUMENTS = {"x-max-length": 1000, "x-overflow": "drop-head", "x-message-ttl": 600_000}
PREFETCH = 100
GROUPS_EXCHANGE = "groups"
DMS_EXCHANGE = "dms"
MISSIONS_EXCHANGE = "missions"
# klucze wymiany missions w OTS: "missions.<nazwa>" dla subskrybentow, "missions" dla t-x-m-d
MISSIONS_TOPIC_KEY = "missions.#"
MISSIONS_GLOBAL_KEY = "missions"


ALL_GROUPS_KEY = "#.OUT"


def scope_routing_keys(scope: Scope) -> set[str]:
    """Klucze wiazan wymiany groups dla zakresu wysylki; pusty zakres to brak kluczy."""
    if scope.all:
        return {ALL_GROUPS_KEY}
    return {f"{group}.OUT" for group in scope.groups}


async def declare_exchanges(channel):
    """Te same parametry, co w OTS (app.py, F1) - deklaracja jest idempotentna."""
    groups = await channel.declare_exchange(GROUPS_EXCHANGE, ExchangeType.TOPIC, durable=True)
    dms = await channel.declare_exchange(DMS_EXCHANGE, ExchangeType.DIRECT, durable=True)
    missions = await channel.declare_exchange(MISSIONS_EXCHANGE, ExchangeType.TOPIC, durable=True)
    return groups, dms, missions


class OutgoingPipe:
    def __init__(self, channel, group: str, groups_exchange, dms_exchange,
                 handler: Callable[[str, object], Awaitable[None]],
                 scope: Scope | None = None) -> None:
        self._channel = channel
        self._group = group
        self._scope_keys: set[str] = set()
        self._wanted_keys = scope_routing_keys(scope or Scope())
        self._groups_exchange = groups_exchange
        self._dms_exchange = dms_exchange
        self._handler = handler
        self._queue = None
        self._consumer_tag: str | None = None
        self._dms_keys: set[str] = set()
        # resume/pause/close po kolei: pause w trakcie resume dziala po nim, nie przepada
        self._lock = asyncio.Lock()
        # po close() rura nigdy nie wznawia pobierania (sync_consumers moze trzymac
        # jeszcze jej stara kopie); kolejka zachowana albo usunieta zostaje bez konsumenta
        self._closed = False

    @property
    def consuming(self) -> bool:
        return self._consumer_tag is not None

    async def open(self) -> None:
        self._queue = await self._channel.declare_queue(
            outgoing_queue(self._group), durable=True, arguments=QUEUE_ARGUMENTS)
        # kolejka jest trwala: wiazania z poprzedniego uruchomienia (szerszy zakres,
        # dawny klucz <grupa>.OUT) przetrwaly, wiec niechciane znane klucze odwiazujemy
        for key in sorted({ALL_GROUPS_KEY, f"{self._group}.OUT"} - self._wanted_keys):
            await self._queue.unbind(self._groups_exchange, routing_key=key)
        self._scope_keys = set()
        await self._bind_scope()

    async def _bind_scope(self) -> None:
        # najpierw odwiazania: zawezenie zakresu nie moze zostac blokowane bledem wiazania
        for key in sorted(self._scope_keys - self._wanted_keys):
            await self._queue.unbind(self._groups_exchange, routing_key=key)
            self._scope_keys.discard(key)
        for key in sorted(self._wanted_keys - self._scope_keys):
            await self._queue.bind(self._groups_exchange, routing_key=key)
            self._scope_keys.add(key)

    async def set_scope(self, scope: Scope) -> None:
        """Wiaze nowe klucze i odwiazuje zbedne; kolejka i konsument zostaja."""
        self._wanted_keys = scope_routing_keys(scope)
        if self._queue is not None:
            await self._bind_scope()

    async def bind_dms(self, keys) -> None:
        for key in keys:
            if key not in self._dms_keys:
                await self._queue.bind(self._dms_exchange, routing_key=key)
                self._dms_keys.add(key)

    async def unbind_dms(self, keys) -> None:
        for key in keys:
            if key in self._dms_keys:
                await self._queue.unbind(self._dms_exchange, routing_key=key)
                self._dms_keys.discard(key)

    async def resume(self) -> None:
        async with self._lock:
            if self._closed:
                return
            if self._consumer_tag is None:
                self._consumer_tag = await self._queue.consume(self._on_message)

    async def pause(self) -> None:
        async with self._lock:
            await self._pause()

    async def _pause(self) -> None:
        tag, self._consumer_tag = self._consumer_tag, None
        if tag is not None:
            await self._queue.cancel(tag)

    async def depth(self) -> int:
        result = await self._queue.declare()
        return int(result.message_count or 0)

    async def close(self, *, delete: bool) -> None:
        """Konczy pobieranie; delete=True usuwa tez kolejke z RabbitMQ.

        Usuwamy przez kanal, nie przez Queue.delete: tylko
        RobustChannel.queue_delete zapomina kolejke, inaczej po ponownym
        polaczeniu z RabbitMQ kanal zalozylby ja od nowa razem z wiazaniem.
        """
        async with self._lock:
            self._closed = True
            await self._pause()
            if delete:
                await self._channel.queue_delete(
                    outgoing_queue(self._group), if_unused=False, if_empty=False)

    async def _on_message(self, message) -> None:
        await self._handler(self._group, message)


class MissionPipe:
    """Kolejka fed.<grupa>.missions: surowe obiekty misji i t-x-m-c z missions.<nazwa>,
    t-x-m-d z klucza missions (spec podprojektu 6, D4). Te same granice co OutgoingPipe."""

    def __init__(self, channel, group: str, missions_exchange,
                 handler: Callable[[str, object], Awaitable[None]]) -> None:
        self._channel = channel
        self._group = group
        self._exchange = missions_exchange
        self._handler = handler
        self._queue = None
        self._consumer_tag: str | None = None
        # resume/pause/close po kolei, jak w OutgoingPipe
        self._lock = asyncio.Lock()
        # po close() rura nigdy nie wznawia pobierania
        self._closed = False

    @property
    def consuming(self) -> bool:
        return self._consumer_tag is not None

    async def open(self) -> None:
        self._queue = await self._channel.declare_queue(
            missions_queue(self._group), durable=True, arguments=QUEUE_ARGUMENTS)
        await self._queue.bind(self._exchange, routing_key=MISSIONS_TOPIC_KEY)
        await self._queue.bind(self._exchange, routing_key=MISSIONS_GLOBAL_KEY)

    async def resume(self) -> None:
        async with self._lock:
            if self._closed:
                return
            if self._consumer_tag is None:
                self._consumer_tag = await self._queue.consume(self._on_message)

    async def pause(self) -> None:
        async with self._lock:
            await self._pause()

    async def _pause(self) -> None:
        tag, self._consumer_tag = self._consumer_tag, None
        if tag is not None:
            await self._queue.cancel(tag)

    async def depth(self) -> int:
        result = await self._queue.declare()
        return int(result.message_count or 0)

    async def close(self, *, delete: bool) -> None:
        """Jak OutgoingPipe.close: usuwanie przez kanal (queue_delete), nie Queue.delete."""
        async with self._lock:
            self._closed = True
            await self._pause()
            if delete:
                await self._channel.queue_delete(
                    missions_queue(self._group), if_unused=False, if_empty=False)

    async def _on_message(self, message) -> None:
        await self._handler(self._group, message)
