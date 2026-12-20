import asyncio

from ots_federation_daemon.federations import Scope
from ots_federation_daemon.rabbit import OutgoingPipe, scope_routing_keys
from tests.daemon.test_sidecar import FakeChannel


def test_keys_for_empty_scope():
    assert scope_routing_keys(Scope()) == set()


def test_keys_for_all():
    assert scope_routing_keys(Scope(all=True)) == {"#.OUT"}


def test_keys_for_groups():
    assert scope_routing_keys(Scope(groups=("zwiad", "__ANON__"))) == {"zwiad.OUT", "__ANON__.OUT"}


def test_set_scope_rebinds_without_closing():
    async def scenario():
        channel = FakeChannel()
        groups = await channel.declare_exchange("groups", "topic", durable=True)
        pipe = OutgoingPipe(channel, "FED-AAAA", groups, None, None, scope=Scope(groups=("a", "b")))
        await pipe.open()
        queue = channel.queues["fed.FED-AAAA"]
        assert queue.bindings == {("groups", "a.OUT"), ("groups", "b.OUT")}
        await pipe.resume()
        await pipe.set_scope(Scope(groups=("b", "c")))
        assert queue.bindings == {("groups", "b.OUT"), ("groups", "c.OUT")}
        await pipe.set_scope(Scope())
        assert queue.bindings == set()
        assert pipe.consuming and channel.deleted == [] and not queue.deleted

    asyncio.run(scenario())


def _pipe(channel, groups, scope):
    return OutgoingPipe(channel, "FED-AAAA", groups, None, None, scope=scope)


def test_reopened_durable_queue_drops_stale_bindings():
    async def scenario():
        channel = FakeChannel()
        groups = await channel.declare_exchange("groups", "topic", durable=True)
        queue = await channel.declare_queue("fed.FED-AAAA", durable=True, arguments={})
        queue.bindings |= {("groups", "#.OUT"), ("groups", "FED-AAAA.OUT")}
        await _pipe(channel, groups, Scope(groups=("a",))).open()
        assert queue.bindings == {("groups", "a.OUT")}

    asyncio.run(scenario())


def test_failed_unbind_is_retried():
    async def scenario():
        channel = FakeChannel()
        groups = await channel.declare_exchange("groups", "topic", durable=True)
        pipe = _pipe(channel, groups, Scope(all=True))
        await pipe.open()
        queue = channel.queues["fed.FED-AAAA"]
        real, calls = queue.unbind, []

        async def flaky(exchange, routing_key=None):
            calls.append(routing_key)
            if len(calls) == 1:
                raise RuntimeError("rabbit down")
            await real(exchange, routing_key=routing_key)

        queue.unbind = flaky
        try:
            await pipe.set_scope(Scope(groups=("a",)))
        except RuntimeError:
            pass
        assert ("groups", "#.OUT") in queue.bindings
        await pipe.set_scope(Scope(groups=("a",)))
        assert queue.bindings == {("groups", "a.OUT")}

    asyncio.run(scenario())
