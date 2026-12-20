"""End-to-end scenarios: two clean OTS 1.8.3 with the ots-federation plugin and the Java hub in k3d.

run.sh starts the Compose projects ofe2e-a (API 38081, CoT 38089) and ofe2e-b (48081, 48089).
This script configures both plugins through their routes, registers the federation in the hub,
runs the scenarios and prints "E2E OK" (exit 0) or the failures (exit 1). The mission scenario
only measures (designer ruling 4): its result is printed, never fails the run.
"""

import argparse
import base64
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from cot_client import CotClient, lat_of  # noqa: E402
from ots_api import Ots  # noqa: E402
import register_hub  # noqa: E402

SIDES = {"a": {"api": 38081, "cot": 38089, "name": "ofe2e-a"},
         "b": {"api": 48081, "cot": 48089, "name": "ofe2e-b"}}
# Hub location from the environment (run.sh, hub.env.example).
HUB_ADDRESS = os.environ.get("E2E_HUB_ADDRESS", "k3d-fedhub-server-0:31102")  # reachable from the k3d network
HUB_SERVER_NAME = os.environ.get("E2E_HUB_SERVER_NAME", "fedhub.example.org")  # CN/SAN of the hub certificate
HUB_CA_SECRET = os.environ.get("E2E_HUB_CA_SECRET", "fedhub-ca")               # secret with ca.pem
HUB_POD_SELECTOR = os.environ.get("E2E_HUB_POD_SELECTOR", "app.kubernetes.io/name=fedhub")
KUBE = ["kubectl", "--context", register_hub.CONTEXT, "-n", register_hub.NAMESPACE]
POLL = 5.0                                       # daemon re-reads federations.json every 5 s


def log(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def kube(*args: str) -> str:
    return subprocess.run([*KUBE, *args], capture_output=True, text=True, check=True).stdout


def wait_for(check, timeout: float, step: float = 1.0):
    end = time.time() + timeout
    while True:
        value = check()
        if value or time.time() >= end:
            return value
        time.sleep(step)


class Run:
    POSITIONS_NEEDED = 9                         # of 10 alfa positions in s2_scope_groups
    PROJECTS = ("ofe2e-a", "ofe2e-b")            # Compose projects whose restart s6 rules out

    def __init__(self, work: Path) -> None:
        self.work = work
        self.ots = {side: Ots(conf["api"]) for side, conf in SIDES.items()}
        self.group = ""
        self.clients: dict[str, CotClient] = {}
        self.results: list[tuple[str, bool, str]] = []
        self.measurements: list[tuple[str, str]] = []

    # -- setup -------------------------------------------------------------------------

    def cert_paths(self, side: str, user: str) -> tuple[str, str]:
        folder = self.work / side / "data" / "ca" / "certs" / user
        return str(folder / f"{user}.pem"), str(folder / f"{user}.nopass.key")

    def setup_accounts(self) -> None:
        a, b = self.ots["a"], self.ots["b"]
        for group in ("zwiad", "inni"):
            a.add_group(group)
        for user, group in (("alfa", "zwiad"), ("charlie", "inni")):
            a.add_user(user)
            a.add_member(user, group)
            a.issue_certificate(user)
        for user in ("bravo", "delta"):
            b.add_user(user)
            b.issue_certificate(user)
        log("accounts: A alfa(zwiad) charlie(inni), B bravo delta")

    def setup_plugins(self) -> None:
        hub_ca = base64.b64decode(json.loads(kube("get", "secret", HUB_CA_SECRET, "-o", "json"))["data"]["ca.pem"]).decode()
        for side, conf in SIDES.items():
            o = self.ots[side]
            o.plugin("PUT", "/server", {"name": conf["name"]})
            o.plugin("PUT", "/hub", {"address": HUB_ADDRESS, "server_name": HUB_SERVER_NAME, "ca_pem": hub_ca})
        ca = {side: self.ots[side].export_ca() for side in SIDES}
        for side in SIDES:
            (self.work / f"ca-{side}.pem").write_text(ca[side])
        created = self.ots["a"].plugin("POST", "/federations", {
            "partner": SIDES["b"]["name"], "partner_ca_pem": ca["b"], "incoming_group": "partner-b",
            "viewers": ["alfa"]})["federation"]
        self.group = created["group"]
        joined = self.ots["b"].plugin("POST", "/federations", {
            "partner": SIDES["a"]["name"], "partner_ca_pem": ca["a"], "group": self.group,
            "incoming_group": "partner-a", "viewers": ["bravo", "delta"]})["federation"]
        assert joined["group"] == self.group
        for side, fed in (("a", created), ("b", joined)):
            assert fed["scope"] == {"all": False, "groups": [], "missions": []}, fed
        log(f"plugins: federation {self.group}, scope empty on both sides")
        fed_id = "ofe2e-" + self.group.lower()
        (self.work / "hub-id").write_text(fed_id)
        register_hub.put(fed_id, self.group, [(SIDES["a"]["name"], ca["a"]), (SIDES["b"]["name"], ca["b"])])
        log(f"hub: ConfigMap federation-{fed_id} written")

    def counters(self, side: str) -> dict:
        try:
            return self.ots[side].plugin("GET", "/diag")["counters"]
        except Exception:  # noqa: BLE001 - daemon still starting
            return {}

    def federation_up(self) -> bool:
        for side in SIDES:
            counters = self.counters(side)
            if not counters.get("hubConnected"):
                return False
            if not (counters.get("groups", {}).get(self.group) or {}).get("ready"):
                return False
        return True

    def wait_federation(self, timeout: float) -> None:
        start = time.time()
        if not wait_for(self.federation_up, timeout, 3):
            self.dump()
            raise SystemExit(f"federation {self.group} not up after {timeout:.0f} s")
        log(f"federation up on both sides after {time.time() - start:.0f} s")

    def connect(self) -> None:
        for side, users in (("a", ("alfa", "charlie")), ("b", ("bravo", "delta"))):
            for user in users:
                cert, key = self.cert_paths(side, user)
                self.clients[user] = CotClient(SIDES[side]["cot"], cert, key, user)
        for client in self.clients.values():
            client.position(50.0)
        time.sleep(3)
        log("EUDs connected: alfa, charlie (A), bravo, delta (B)")

    def scope(self, side: str, **scope) -> None:
        self.ots[side].plugin("PUT", f"/federations/{self.group}/scope", scope)
        log(f"scope {side.upper()} = {scope or 'empty'}")

    def dump(self) -> None:
        for side in SIDES:
            o = self.ots[side]
            try:
                diag = o.plugin("GET", "/diag")
                drops = o.plugin("GET", "/drops?limit=20")
            except Exception as error:  # noqa: BLE001
                print(f"--- {side}: diag unavailable: {error}")
                continue
            print(f"--- {side}: diag {json.dumps(diag)[:3000]}")
            print(f"--- {side}: drops {json.dumps(drops)[:3000]}")

    def check(self, name: str, ok: bool, detail: str) -> bool:
        self.results.append((name, ok, detail))
        log(f"{'PASS' if ok else 'FAIL'} {name}: {detail}")
        if not ok:
            self.dump()
        return ok

    # -- helpers ---------------------------------------------------------------------

    def send_positions(self, sender: str, count: int, interval: float, base_lat: float,
                       others: tuple[str, ...] = ()) -> tuple[float, set[float]]:
        """count positions with distinct latitudes; returns (start, sent latitudes)."""
        start, sent = time.time(), set()
        for i in range(count):
            lat = base_lat + i * 0.0001
            self.clients[sender].position(lat)
            sent.add(round(lat, 4))
            for other in others:
                self.clients[other].position(base_lat + 1 + i * 0.0001)
            time.sleep(interval)
        return start, sent

    def got_lats(self, receiver: str, sender: str, since: float) -> set[float]:
        """Latitudes (rounded to 4 places: OTS rewrites 52.000100 as 52.0001) that arrived."""
        uid = self.clients[sender].uid
        return {round(float(lat), 4) for e in self.clients[receiver].positions_of(uid, since)
                if (lat := lat_of(e)) is not None}

    def anything_from(self, receiver: str, sender: str, since: float) -> list:
        uid = self.clients[sender].uid
        return [e for e in self.clients[receiver].events(since) if uid in e.xml]

    # -- scenarios ---------------------------------------------------------------------

    def s1_nothing_before_scope(self) -> None:
        start, _ = self.send_positions("alfa", 10, 3.0, 51.0)
        time.sleep(2)
        got = self.anything_from("bravo", "alfa", start)
        self.check("no scope: bravo gets nothing from alfa for 30 s", not got,
                   f"{len(got)} events from alfa at bravo")

    def s2_scope_groups(self) -> None:
        self.scope("a", groups=["zwiad"])
        time.sleep(POLL + 2)
        start, sent = self.send_positions("alfa", 10, 2.0, 52.0, others=("charlie",))
        time.sleep(6)
        got = self.got_lats("bravo", "alfa", start) & sent
        self.check("scope zwiad: alfa positions reach bravo", len(got) >= self.POSITIONS_NEEDED, f"{len(got)} of 10")
        leaked = self.anything_from("bravo", "charlie", 0)
        leaked += self.anything_from("delta", "charlie", 0)
        self.check("scope zwiad: nothing from charlie", not leaked, f"{len(leaked)} events from charlie at B")

    def s3_marker_and_chat(self) -> None:
        tag = uuid.uuid4().hex[:8]
        start = time.time()
        marker_uid = f"MARK-alfa-{tag}"
        self.clients["alfa"].marker(marker_uid, f"znacznik-{tag}", 52.5)
        self.clients["alfa"].chat(f"czat-ogolny-{tag}")

        def arrived():
            return all(any(e.uid == marker_uid for e in self.clients[r].events(start))
                       and self.clients[r].with_text(f"czat-ogolny-{tag}", start) for r in ("bravo", "delta"))

        ok = wait_for(arrived, 20)
        detail = ", ".join(
            f"{r}: marker {'yes' if any(e.uid == marker_uid for e in self.clients[r].events(start)) else 'no'}, "
            f"chat {'yes' if self.clients[r].with_text(f'czat-ogolny-{tag}', start) else 'no'}"
            for r in ("bravo", "delta"))
        self.check("marker and All Chat alfa -> bravo and delta", bool(ok), detail)

    def s4_direct_message(self) -> None:
        tag = uuid.uuid4().hex[:8]
        start = time.time()
        bravo = self.clients["bravo"]
        self.clients["alfa"].chat(f"prywatna-{tag}", to_uid=bravo.uid, to_callsign="bravo")
        got = wait_for(lambda: bravo.with_text(f"prywatna-{tag}", start), 20)
        time.sleep(5)
        delta = self.clients["delta"].with_text(f"prywatna-{tag}", start)
        self.check("direct message alfa -> bravo only", bool(got) and not delta,
                   f"bravo: {'yes' if got else 'no'}, delta: {len(delta)}")

    def s5_reverse(self) -> None:
        self.scope("b", groups=["__ANON__"])
        time.sleep(POLL + 2)
        start, sent = self.send_positions("bravo", 5, 2.0, 53.0)
        time.sleep(6)
        got = self.got_lats("alfa", "bravo", start) & sent
        self.check("scope B __ANON__: bravo positions reach alfa", len(got) >= 4, f"{len(got)} of 5")

    def started_at(self) -> dict[str, str]:
        ids = []
        for project in self.PROJECTS:
            ids += subprocess.run(["docker", "ps", "-q", "--filter", f"label=com.docker.compose.project={project}"],
                                  capture_output=True, text=True, check=True).stdout.split()
        out = subprocess.run(["docker", "inspect", "--format", "{{.Name}} {{.State.StartedAt}}", *ids],
                             capture_output=True, text=True, check=True).stdout
        return dict(line.split(" ", 1) for line in out.strip().splitlines())

    def s6_scope_off(self) -> None:
        before = self.started_at()
        start, _ = self.send_positions("alfa", 3, 1.0, 54.0)
        if not self.got_lats("bravo", "alfa", start):
            time.sleep(3)
        flowing = bool(self.got_lats("bravo", "alfa", start))
        self.scope("a")
        t0 = time.time()
        self.send_positions("alfa", 25, 1.0, 54.1)
        time.sleep(3)
        arrivals = [e.at for e in self.clients["bravo"].positions_of(self.clients["alfa"].uid, t0)]
        last = max(arrivals) - t0 if arrivals else 0.0
        late = [a for a in arrivals if a - t0 > 10.0]
        same = self.started_at() == before
        self.check("scope A empty: alfa stops within 10 s, no restart",
                   flowing and not late and same,
                   f"flowing before: {flowing}, last arrival {last:.1f} s after change, "
                   f"{len(late)} after 10 s, containers not restarted: {same}")

    def s7_hub_restart(self) -> None:
        self.scope("a", groups=["zwiad"])
        time.sleep(POLL + 2)
        start, _ = self.send_positions("alfa", 3, 2.0, 55.0)
        flowing = bool(wait_for(lambda: self.got_lats("bravo", "alfa", start), 10))
        old = kube("get", "pod", "-l", HUB_POD_SELECTOR, "-o",
                   "jsonpath={.items[*].metadata.name}").split()
        t0 = time.time()
        kube("delete", "pod", *old, "--wait=false")
        log(f"hub pod {' '.join(old)} deleted")

        def old_gone():
            names = kube("get", "pod", "-l", HUB_POD_SELECTOR, "-o",
                         "jsonpath={.items[*].metadata.name}").split()
            return not set(old) & set(names)

        # Positions every 3 s; recovery = a position sent after the old pod is gone arrives.
        sent_after_gone: dict[float, float] = {}
        gone_at = None
        recovered_at = None
        i = 0
        while time.time() - t0 < 150:
            lat = 56.0 + i * 0.0001
            i += 1
            self.clients["alfa"].position(lat)
            if gone_at is None and old_gone():
                gone_at = time.time()
                log(f"old hub pod gone after {gone_at - t0:.0f} s")
            if gone_at is not None:
                sent_after_gone[round(lat, 4)] = time.time()
            got = self.got_lats("bravo", "alfa", gone_at or t0 + 1e9) & set(sent_after_gone)
            if got:
                recovered_at = time.time()
                break
            time.sleep(3)
        took = (recovered_at - t0) if recovered_at else None
        self.check("hub pod restart: traffic returns within 2 min",
                   flowing and took is not None and took <= 120,
                   f"flowing before: {flowing}, back after {took:.0f} s" if took else
                   f"flowing before: {flowing}, not back after {time.time() - t0:.0f} s")

    def s8_mission(self) -> None:
        self.scope("a", groups=["zwiad"], missions=["cw1"])
        time.sleep(POLL + 2)
        cert, _ = self.cert_paths("a", "alfa")
        try:
            created = self.ots["a"].create_mission("cw1", self.clients["alfa"].uid, Path(cert).read_text())
            created_ok = True
        except Exception as error:  # noqa: BLE001 - measurement only
            created, created_ok = str(error), False
        on_a = "cw1" in self.ots["a"].missions()
        seen = wait_for(lambda: "cw1" in self.ots["b"].missions(), 90, 5)
        self.measurements.append((
            "mission cw1 (scope A) on B",
            f"created on A: {created_ok and on_a}, visible on B within 90 s: {bool(seen)}"
            + ("" if created_ok else f" ({str(created)[:200]})")))
        log(f"MEASURE mission cw1: {self.measurements[-1][1]}")
        if not seen:
            self.dump()
            for side in SIDES:
                daemon_log = self.work / side / "data" / "federation" / "daemon.log"
                lines = [line for line in daemon_log.read_text(errors="replace").splitlines()
                         if "misj" in line.lower() or "marti" in line.lower()]
                for line in lines[-5:]:
                    print(f"--- {side}: daemon.log {line[:400]}")

    # -- run -------------------------------------------------------------------------

    def run(self) -> int:
        for o in self.ots.values():
            o.wait_ready()
        self.setup_accounts()
        self.setup_plugins()
        self.wait_federation(240)
        self.connect()
        # The reverse direction runs before the direct message: alfa can only write to bravo once
        # B shares bravo (the daemon binds DM keys of partner accounts it has seen, as ATAK only
        # offers contacts it sees on the map).
        for scenario in (self.s1_nothing_before_scope, self.s2_scope_groups, self.s3_marker_and_chat,
                         self.s5_reverse, self.s4_direct_message, self.s6_scope_off,
                         self.s7_hub_restart, self.s8_mission):
            try:
                scenario()
            except Exception as error:  # noqa: BLE001 - one broken scenario must not hide the others
                self.check(scenario.__name__, False, f"{type(error).__name__}: {error}")
        for client in self.clients.values():
            client.close()
        failed = [r for r in self.results if not r[1]]
        print()
        for name, ok, detail in self.results:
            print(f"{'PASS' if ok else 'FAIL'}  {name}: {detail}")
        for name, detail in self.measurements:
            print(f"MEASURE  {name}: {detail}")
        print(f"{len(self.results) - len(failed)} of {len(self.results)} checks passed")
        if failed:
            print("E2E FAILED")
            return 1
        print("E2E OK")
        return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--work", required=True, type=Path)
    return Run(parser.parse_args().work).run()


if __name__ == "__main__":
    sys.exit(main())
