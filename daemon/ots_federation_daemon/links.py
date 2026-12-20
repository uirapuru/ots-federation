"""Federation links: one transport per federation group (FED-XXXX).

The hub link serves every hub federation; a direct link (outbound client or
inbound server session) serves exactly one group. The router and the mission
bridge only know groups: LinkTable picks the link of a group. A group without
a registered link raises LinkUnavailable, so the message goes back to its queue
and only that group's queue is held.
"""

from typing import Protocol

from ots_federation_daemon.proto import fig_pb2


class LinkUnavailable(Exception):
    """The group's link is missing or not connected - the message must be requeued."""


class RolUnsupported(Exception):
    """The link cannot carry ROL at all (an inbound OTS 1.8.3 partner never opens
    ClientROLStream). Not a LinkUnavailable: requeueing would hold the group forever,
    the caller counts the program as dropped instead. Nothing was queued."""


class FederationLink(Protocol):
    # "hub" | "outbound" | "inbound" (shown in GET /status)
    kind: str

    @property
    def connected(self) -> bool: ...

    async def send(self, event: fig_pb2.FederatedEvent) -> None: ...

    async def send_rol(self, program: fig_pb2.ROL) -> None: ...

    def status(self) -> dict: ...


class LinkTable:
    def __init__(self) -> None:
        self._links: dict[str, FederationLink] = {}

    def set(self, group: str, link: FederationLink | None) -> None:
        if link is None:
            self._links.pop(group, None)
        else:
            self._links[group] = link

    def get(self, group: str) -> FederationLink | None:
        return self._links.get(group)

    def groups(self) -> list[str]:
        return list(self._links)

    def _require(self, group: str) -> FederationLink:
        link = self._links.get(group)
        if link is None:
            raise LinkUnavailable(f"no link for group {group}")
        return link

    async def send(self, group: str, event: fig_pb2.FederatedEvent) -> None:
        await self._require(group).send(event)

    async def send_rol(self, group: str, program: fig_pb2.ROL) -> None:
        await self._require(group).send_rol(program)

    def status(self) -> dict[str, dict]:
        result: dict[str, dict] = {}
        for group, link in self._links.items():
            state = getattr(link, "status", None)
            details = state() if callable(state) else {}
            result[group] = {**details, "kind": getattr(link, "kind", ""),
                             "connected": bool(link.connected)}
        return result
