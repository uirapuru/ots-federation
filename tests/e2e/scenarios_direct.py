"""Stage-2 end-to-end scenarios: direct federation links, no hub.

run_direct.sh starts the Compose projects ofd-a and ofd-b (OTS 1.8.3 with the plugin, API 56081/57081,
CoT 56089/57089), ofd-c (clean OTS 1.8.3, API 59081, CoT 59089) and ofd-tak (TAK Server 5.8, REST
55443, CoT 55089). Every ots and takserver container is on one shared network and partners address
each other by container name. The plugins are configured through their routes, OTS C through
/api/federation and TAK Server through its REST API, each as its administrator would.

Scenarios:
  1. OTS <-> OTS: A server role with an inbound federation, B outbound to A.
  4. OTS 1.8.3 without the plugin (C) -> A's server role.
  2. TAK Server as server: A outbound to TAK.
  3. TAK Server as client: TAK outgoing connection to A's server role.
Prints "E2E DIRECT OK" (exit 0) or the failures (exit 1). Without the TAK image (--no-tak)
scenarios 2 and 3 print SKIP.
"""

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "takserver"))

from cot_client import CotClient  # noqa: E402
from ots_api import Ots  # noqa: E402
from scenarios import POLL, Run, log, wait_for  # noqa: E402
from tak_api import Tak  # noqa: E402

SIDES = {"a": {"api": 56081, "cot": 56089, "name": "ofd-a"},
         "b": {"api": 57081, "cot": 57089, "name": "ofd-b"},
         "c": {"api": 59081, "cot": 59089, "name": "ofd-c"}}
SERVER_PORT = 9001                         # A's server role inside the shared network
A_HOST = "ofd-a-ots-1"                     # container name = address on the shared network
TAK_HOST, TAK_FED_PORT, TAK_API, TAK_COT = "takserver", 9001, 55443, 55089
TAK_CONTAINER = "ofd-tak-takserver-1"
DAEMON_PATTERN = "bin/python -m ots_federation_daemon"
C_GROUP = "CFED"                           # OUT group of OTS C = partner_groups label in A


class DirectRun(Run):
    POSITIONS_NEEDED = 10
    PROJECTS = ("ofd-a", "ofd-b")

    def __init__(self, work: Path, tak: bool) -> None:  # noqa: D107 - no super(): other sides
        self.work = work
        self.ots = {side: Ots(conf["api"]) for side, conf in SIDES.items()}
        self.tak = Tak(work / "tak" / "files", TAK_API, TAK_CONTAINER) if tak else None
        self.group = ""
        self.groups: dict[str, str] = {}
        self.clients: dict[str, CotClient] = {}
        self.results: list[tuple[str, bool, str]] = []
        self.measurements: list[tuple[str, str]] = []
        self.skipped: list[tuple[str, str]] = []

    # -- setup -------------------------------------------------------------------------

    def setup_accounts(self) -> None:
        a, b, c = self.ots["a"], self.ots["b"], self.ots["c"]
        for group in ("zwiad", "inni"):
            a.add_group(group)
        for user, group in (("alfa", "zwiad"), ("charlie", "inni")):
            a.add_user(user)
            a.add_member(user, group)
            a.issue_certificate(user)
        for user in ("bravo", "delta"):
            b.add_user(user)
            b.issue_certificate(user)
        c.add_group(C_GROUP)
        c.add_user("echo")
        c.add_member("echo", C_GROUP)
        c.issue_certificate("echo")
        log(f"accounts: A alfa(zwiad) charlie(inni), B bravo delta, C echo({C_GROUP})")

    def plugin_servers(self) -> None:
        for side in ("a", "b"):
            self.ots[side].plugin("PUT", "/server", {"name": SIDES[side]["name"]})
        role = self.ots["a"].plugin("PUT", "/server-role", {"enabled": True, "port": SERVER_PORT})
        log(f"plugins: names ofd-a, ofd-b; A server role {role['server_role']}")

    def create(self, side: str, **body) -> str:
        federation = self.ots[side].plugin("POST", "/federations", {"link": "direct", **body})["federation"]
        assert federation["scope"] == {"all": False, "groups": [], "missions": []}, federation
        return federation["group"]

    def status(self, side: str) -> dict:
        try:
            return self.ots[side].plugin("GET", "/diag")["status"] or {}
        except Exception:  # noqa: BLE001 - daemon still starting
            return {}

    def link_up(self, side: str, group: str) -> bool:
        links = self.status(side).get("links") or {}
        return bool((links.get(group) or {}).get("connected"))

    def wait_links(self, name: str, pairs: list[tuple[str, str]], timeout: float) -> bool:
        start = time.time()
        ok = bool(wait_for(lambda: all(self.link_up(side, group) for side, group in pairs), timeout, 3))
        took = time.time() - start
        self.check(f"{name}: link up", ok, f"after {took:.0f} s" if ok else f"not up after {took:.0f} s")
        return ok

    def scope_of(self, side: str, group: str, **scope) -> None:
        self.ots[side].plugin("PUT", f"/federations/{group}/scope", scope)
        log(f"scope {side.upper()} {group} = {scope or 'empty'}")

    def add_client(self, name: str, port: int, cert: str, key: str) -> CotClient:
        client = CotClient(port, cert, key, name)
        self.clients[name] = client
        client.position(50.0)
        return client

    def reconnect_alfa(self) -> None:
        """OTS 1.8.3 binds an EUD's groups once, on its first event: a viewer added to a new
        incoming group sees partner data only after reconnecting (docs/known-limitations.md)."""
        self.clients.pop("alfa").close()
        # OTS drops a connection whose UID it then sees disconnecting: let it log the old one first.
        time.sleep(5)
        self.add_client("alfa", SIDES["a"]["cot"], *self.cert_paths("a", "alfa"))
        time.sleep(3)
        log("alfa reconnected (new incoming group)")

    def dump(self) -> None:
        for side in ("a", "b"):
            o = self.ots[side]
            try:
                diag = o.plugin("GET", "/diag")
                drops = o.plugin("GET", "/drops?limit=20")
            except Exception as error:  # noqa: BLE001
                print(f"--- {side}: diag unavailable: {error}")
                continue
            print(f"--- {side}: diag {json.dumps(diag)[:3000]}")
            print(f"--- {side}: drops {json.dumps(drops)[:3000]}")

    def two_way(self, name: str, remote: str, base_lat: float) -> None:
        """remote's positions reach alfa, alfa's positions reach remote (each at least 4 of 5)."""
        start, sent = self.send_positions(remote, 5, 2.0, base_lat)
        time.sleep(6)
        got = self.got_lats("alfa", remote, start) & sent
        self.check(f"{name}: {remote} positions reach alfa (A)", len(got) >= 4, f"{len(got)} of 5")
        start, sent = self.send_positions("alfa", 5, 2.0, base_lat + 0.5)
        time.sleep(6)
        got = self.got_lats(remote, "alfa", start) & sent
        self.check(f"{name}: alfa positions reach {remote}", len(got) >= 4, f"{len(got)} of 5")

    # -- scenario 1: OTS <-> OTS without a hub ----------------------------------------------

    def scenario_ots_ots(self) -> None:
        log("== scenario 1: OTS <-> OTS, A server role (inbound), B outbound")
        ca = {side: self.ots[side].export_ca() for side in ("a", "b")}
        group = self.create("a", partner="ofd-b", direction="inbound", partner_ca_pem=ca["b"],
                            incoming_group="partner-b", viewers=["alfa"])
        joined = self.create("b", partner="ofd-a", direction="outbound", partner_address=f"{A_HOST}:{SERVER_PORT}",
                             partner_ca_pem=ca["a"], group=group, incoming_group="partner-a",
                             viewers=["bravo", "delta"])
        assert joined == group
        self.group = self.groups["b"] = group
        log(f"federation {group}: A inbound, B outbound to {A_HOST}:{SERVER_PORT}, scope empty on both sides")
        if not self.wait_links("scenario 1", [("a", group), ("b", group)], 240):
            return
        for side, users in (("a", ("alfa", "charlie")), ("b", ("bravo", "delta"))):
            for user in users:
                self.add_client(user, SIDES[side]["cot"], *self.cert_paths(side, user))
        time.sleep(3)
        log("EUDs connected: alfa, charlie (A), bravo, delta (B)")
        # Same order as stage 1: the reverse direction runs before the direct message.
        for step in (self.s1_nothing_before_scope, self.s2_scope_groups, self.s3_marker_and_chat,
                     self.s5_reverse, self.s4_direct_message, self.s6_scope_off, self.daemon_restart):
            self.guarded(step)

    def daemon_restart(self) -> None:
        self.scope("a", groups=["zwiad"])
        time.sleep(POLL + 2)
        start, _ = self.send_positions("alfa", 3, 2.0, 57.0)
        flowing = bool(wait_for(lambda: self.got_lats("bravo", "alfa", start), 10))
        before = self.daemon_pids("a")
        t0 = time.time()
        subprocess.run(["docker", "exec", A_HOST, "pkill", "-f", DAEMON_PATTERN], capture_output=True)
        log(f"daemon A (pid {' '.join(before) or '?'}) killed")
        recovered_at = None
        i = 0
        while time.time() - t0 < 150:
            lat = 58.0 + i * 0.0001
            i += 1
            sent_at = time.time()
            self.clients["alfa"].position(lat)
            if wait_for(lambda: round(lat, 4) in self.got_lats("bravo", "alfa", sent_at), 3, 0.5):
                recovered_at = time.time()
                break
        after = self.daemon_pids("a")
        took = (recovered_at - t0) if recovered_at else None
        restarted = bool(before) and bool(after) and not set(before) & set(after)
        self.check("daemon A restart: B reconnects, traffic back within 120 s",
                   flowing and restarted and took is not None and took <= 120,
                   f"flowing before: {flowing}, daemon pid {' '.join(before)} -> {' '.join(after)}, "
                   + (f"back after {took:.0f} s" if took else f"not back after {time.time() - t0:.0f} s"))

    @staticmethod
    def daemon_pids(side: str) -> list[str]:
        found = subprocess.run(["docker", "exec", f"ofd-{side}-ots-1", "pgrep", "-f", DAEMON_PATTERN],
                               capture_output=True, text=True)
        return found.stdout.split()

    # -- scenario 4: OTS 1.8.3 without the plugin -> A -------------------------------------

    def configure_plain_ots(self, ca_pem: str) -> None:
        """OTS C's built-in federation to A's server role, as docs/install.md tells its administrator."""
        c = self.ots["c"]
        meta = c.call("POST", "/api/federation/certificate",
                      files={"cert_file": ("ofd-a-ca.pem", ca_pem.encode(), "application/x-pem-file")})
        federate = {k: v for k, v in meta.items() if k != "success"}
        federate.update(name="ofd-a", enabled=True, automatic_group_mapping=True, common_name=SIDES["a"]["name"])
        c.call("POST", "/api/federation/federate", json=federate)
        listed = c.call("GET", "/api/federation/federate/all")
        items = listed.get("results", listed) if isinstance(listed, dict) else listed
        federate_id = [x for x in items if x["serial_number"] == federate["serial_number"]][0]["id"]
        c.call("POST", "/api/federation", json={
            "display_name": "ofd-a", "address": A_HOST, "port": SERVER_PORT, "enabled": False,
            "protocol_version": "2", "unlimited_retries": True, "reconnect_interval": 10,
            "federate_id": federate_id, "description": "e2e", "auth_token_type": "automatic",
            "use_token_auth": False})
        connection = c.call("GET", "/api/federation/all")["results"][-1]
        groups = {g["name"]: g["id"] for g in c.call("GET", "/api/groups/all")}
        for direction in ("IN", "OUT"):
            c.call("PUT", "/api/federation/groups", json={
                "groups": [groups[C_GROUP]], "federation_id": connection["id"], "direction": direction})
        body = {k: v for k, v in connection.items()
                if v is not None and k not in ("federate", "connected", "last_error")}
        body.update(federate_id=federate_id, enabled=True)
        c.call("PATCH", "/api/federation", json=body)
        log(f"OTS C: federation to {A_HOST}:{SERVER_PORT}, common_name ofd-a, group {C_GROUP} IN+OUT, enabled")

    def scenario_plain_ots(self) -> None:
        log("== scenario 4: OTS 1.8.3 without the plugin (C) -> A server role")
        c_ca = (self.work / "c" / "data" / "ca" / "ca.pem").read_text()
        group = self.create("a", partner="ofd-c", direction="inbound", partner_ca_pem=c_ca,
                            partner_groups=[C_GROUP], incoming_group="partner-c", viewers=["alfa"])
        self.groups["c"] = group
        log(f"federation {group}: A inbound from ofd-c, partner_groups [{C_GROUP}]")
        self.scope_of("a", group, groups=["zwiad"])
        # OTS 1.8.3 gives up after one failed handshake (fed_daemon exits): enable its connection
        # only once A's daemon has read the new partner (it re-reads federations every 5 s).
        if not wait_for(lambda: group in (self.status("a").get("links") or {}), 30, 1):
            self.check("scenario 4: A daemon knows partner ofd-c", False, "not in /diag links after 30 s")
            return
        self.configure_plain_ots(self.ots["a"].export_ca())
        if not self.wait_links("scenario 4", [("a", group)], 120):
            print(f"--- c: federation {json.dumps(self.ots['c'].call('GET', '/api/federation/all'))[:2000]}")
            return
        self.add_client("echo", SIDES["c"]["cot"], *self.cert_paths("c", "echo"))
        self.reconnect_alfa()
        self.two_way("scenario 4 OTS C", "echo", 60.0)

    # -- scenarios 2 and 3: TAK Server 5.8 ------------------------------------------------

    def tak_setup(self) -> bool:
        took = self.tak.wait_ready()
        log(f"TAK Server REST ready (admin certificate) after {took:.0f} s")
        fingerprint = self.tak.trust_ca(self.ots["a"].export_ca())
        log(f"TAK: A's CA {fingerprint[:23]}... uploaded, CA groups {self.tak.ca_groups(fingerprint)}")
        files = self.work / "tak" / "files"
        self.add_client("user1", TAK_COT, str(files / "user1.pem"), str(files / "user1.nopass.key"))
        time.sleep(10)  # the CA upload restarts TAK's v2 server
        return True

    def scenario_tak_server(self) -> None:
        log("== scenario 2: TAK Server as server, A outbound")
        tak_ca = (self.work / "tak" / "files" / "ca.pem").read_text()
        group = self.create("a", partner="takserver", direction="outbound",
                            partner_address=f"{TAK_HOST}:{TAK_FED_PORT}", partner_ca_pem=tak_ca,
                            incoming_group="partner-tak", viewers=["alfa"])
        log(f"federation {group}: A outbound to {TAK_HOST}:{TAK_FED_PORT}")
        self.scope_of("a", group, groups=["zwiad"])
        try:
            if self.wait_links("scenario 2", [("a", group)], 120):
                self.reconnect_alfa()
                self.two_way("scenario 2 TAK server", "user1", 61.0)
        finally:
            # The same TAK CA serves scenario 3; one CA belongs to one direct federation.
            self.ots["a"].plugin("DELETE", f"/federations/{group}")
            log(f"federation {group} removed")

    def scenario_tak_client(self) -> None:
        log("== scenario 3: TAK Server as client, outgoing connection to A server role")
        tak_ca = (self.work / "tak" / "files" / "ca.pem").read_text()
        group = self.create("a", partner="takserver", direction="inbound", partner_ca_pem=tak_ca,
                            incoming_group="partner-tak-in", viewers=["alfa"])
        log(f"federation {group}: A inbound from takserver")
        self.scope_of("a", group, groups=["zwiad"])
        time.sleep(POLL + 1)
        self.tak.add_outgoing("ofd_a", A_HOST, SERVER_PORT)
        if not self.wait_links("scenario 3", [("a", group)], 120):
            print(f"--- tak: outgoing {json.dumps(self.tak.outgoing())[:2000]}")
            return
        self.reconnect_alfa()
        self.two_way("scenario 3 TAK client", "user1", 62.0)

    # -- run -------------------------------------------------------------------------

    def guarded(self, step) -> None:
        try:
            step()
        except Exception as error:  # noqa: BLE001 - one broken scenario must not hide the others
            self.check(step.__name__, False, f"{type(error).__name__}: {error}")

    def measure_links(self) -> None:
        """Inbound sessions on A (one per partner across all of its RPCs) and A's drop reasons."""
        try:
            diag = self.ots["a"].plugin("GET", "/diag")
        except Exception as error:  # noqa: BLE001 - measurement only
            self.measurements.append(("A links", f"diag unavailable: {error}"))
            return
        links = diag["status"].get("links") or {}
        for group, link in sorted(links.items()):
            self.measurements.append((f"A link {group}", f"{link.get('kind')}, connected {link.get('connected')}, "
                                                         f"peer {link.get('peer') or link.get('address')}"))
        drops = {g: v.get("dropped") for g, v in diag["counters"]["groups"].items() if v.get("dropped")}
        self.measurements.append(("A drops by reason", json.dumps(drops) if drops else "none"))

    def skip(self, name: str, reason: str) -> None:
        log(f"SKIP {name}: {reason}")
        self.skipped.append((name, reason))

    def run(self) -> int:
        for o in self.ots.values():
            o.wait_ready()
        self.setup_accounts()
        self.plugin_servers()
        self.guarded(self.scenario_ots_ots)
        self.guarded(self.scenario_plain_ots)
        if self.tak is None:
            self.skip("scenario 2 TAK Server as server", "no TAK Server image")
            self.skip("scenario 3 TAK Server as client", "no TAK Server image")
        else:
            self.guarded(self.tak_setup)
            self.guarded(self.scenario_tak_server)
            self.guarded(self.scenario_tak_client)
        self.measure_links()
        for client in self.clients.values():
            client.close()
        failed = [r for r in self.results if not r[1]]
        print()
        for name, ok, detail in self.results:
            print(f"{'PASS' if ok else 'FAIL'}  {name}: {detail}")
        for name, detail in self.measurements:
            print(f"MEASURE  {name}: {detail}")
        for name, reason in self.skipped:
            print(f"SKIP  {name}: {reason}")
        print(f"{len(self.results) - len(failed)} of {len(self.results)} checks passed")
        if failed:
            print("E2E DIRECT FAILED")
            return 1
        print("E2E DIRECT OK")
        return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--work", required=True, type=Path)
    parser.add_argument("--no-tak", action="store_true", help="TAK Server image absent: skip scenarios 2 and 3")
    args = parser.parse_args()
    return DirectRun(args.work, tak=not args.no_tak).run()


if __name__ == "__main__":
    sys.exit(main())
