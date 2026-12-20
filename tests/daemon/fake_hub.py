"""Atrapa huba Federation v2 na grpc.aio z mTLS."""

import asyncio

import grpc

from ots_federation_daemon.proto import fig_pb2, fig_pb2_grpc


class FakeHub(fig_pb2_grpc.FederatedChannelServicer):
    def __init__(self) -> None:
        self.subscriptions: list = []
        self.announced: list[list[str]] = []
        self.received: list = []
        self.health_calls = 0
        self.to_client: asyncio.Queue = asyncio.Queue()
        self.received_rol: list = []
        self.to_client_rol: asyncio.Queue = asyncio.Queue()

    async def ClientEventStream(self, request, context):
        self.subscriptions.append(request)
        while True:
            yield await self.to_client.get()

    async def ServerEventStream(self, request_iterator, context):
        async for event in request_iterator:
            self.received.append(event)
        return fig_pb2.Subscription()

    async def ClientROLStream(self, request, context):
        while True:
            yield await self.to_client_rol.get()

    async def ServerROLStream(self, request_iterator, context):
        async for program in request_iterator:
            self.received_rol.append(program)
        return fig_pb2.Subscription()

    async def ServerFederateGroupsStream(self, request, context):
        while True:
            await asyncio.sleep(3600)
            yield fig_pb2.FederateGroups()

    async def ClientFederateGroupsStream(self, request_iterator, context):
        async for groups in request_iterator:
            self.announced.append(list(groups.federateGroups))
        return fig_pb2.Subscription()

    async def HealthCheck(self, request, context):
        self.health_calls += 1
        return fig_pb2.ServerHealth(status=fig_pb2.ServerHealth.SERVING)


async def start_fake_hub(material, *, port: int = 0, trusted_client_ca=None, compression=None):
    hub = FakeHub()
    server = grpc.aio.server(compression=compression)
    fig_pb2_grpc.add_FederatedChannelServicer_to_server(hub, server)
    root = (trusted_client_ca or material.client_ca).cert_pem.encode()
    creds = grpc.ssl_server_credentials(
        [(material.server.key_pem.encode(), material.server.cert_pem.encode())],
        root_certificates=root, require_client_auth=True)
    bound = server.add_secure_port(f"127.0.0.1:{port}", creds)
    assert bound, f"nie udalo sie zwiazac portu {port}"
    await server.start()
    return server, bound, hub


async def wait_until(predicate, timeout: float = 10.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("warunek nie spelnil sie w czasie")
        await asyncio.sleep(0.05)
