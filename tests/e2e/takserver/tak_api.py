"""TAK Server 5.8 REST for run_direct.sh, called with the admin certificate (as an administrator would).

Calls and pitfalls measured in the stage-2 spike (docs/install.md, "Administrator TAK Server 5.8"):
uploading a CA restarts TAK's v2 federation server, groups are set per CA so every federate of
that CA gets them, an outgoing connection's displayName must not contain "-".
"""

import subprocess
import time
from pathlib import Path

import requests
import urllib3
from cryptography import x509
from cryptography.hazmat.primitives import hashes

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


class TakError(RuntimeError):
    pass


def ca_fingerprint(pem: str) -> str:
    """SHA-256 of the first certificate, as TAK writes it into CoreConfig (AA:BB:...)."""
    cert = x509.load_pem_x509_certificate(pem.encode())
    return ":".join(f"{b:02X}" for b in cert.fingerprint(hashes.SHA256()))


class Tak:
    def __init__(self, files: Path, port: int, container: str) -> None:
        self.files = Path(files)
        self.base = f"https://127.0.0.1:{port}"
        self.container = container
        self.s = requests.Session()
        self.s.verify = False
        self.s.cert = (str(self.files / "admin.pem"), str(self.files / "admin.nopass.key"))

    def call(self, method: str, path: str, *, ok=(200, 201), **kw):
        r = self.s.request(method, self.base + path, timeout=60, **kw)
        if ok and r.status_code not in ok:
            raise TakError(f"{method} {path}: {r.status_code} {r.text[:300]}")
        try:
            return r.json()
        except ValueError:
            return r.text

    def start_race(self) -> bool:
        """TAK 5.8 processes sometimes race on creating TAKIgniteConfig.xml at the first start;
        messaging then never joins the cluster. A container restart gets past it."""
        found = subprocess.run(["docker", "exec", self.container, "grep", "-q", "FileAlreadyExistsException",
                                "/opt/tak/logs/takserver.log"], capture_output=True)
        return found.returncode == 0

    def wait_ready(self, timeout: float = 600) -> float:
        """Until REST answers the admin certificate (UserManager certmod -A needs a running server)."""
        start = time.time()
        admin = False
        restarted = False
        while time.time() - start < timeout:
            if not restarted and not admin and self.start_race():
                print("TAK Server: TAKIgniteConfig.xml start race, restarting the container", flush=True)
                subprocess.run(["docker", "restart", self.container], capture_output=True, check=True)
                restarted = True
                time.sleep(30)
                continue
            if not admin:
                try:
                    done = subprocess.run(
                        ["docker", "exec", self.container, "bash", "-c",
                         "cd /opt/tak && timeout 90 java -jar utils/UserManager.jar certmod -A certs/files/admin.pem"],
                        capture_output=True, text=True, timeout=120)
                    admin = done.returncode == 0
                except subprocess.TimeoutExpired:
                    admin = False
            if admin:
                try:
                    if self.s.get(self.base + "/Marti/api/federatecertificates", timeout=10).status_code == 200:
                        return time.time() - start
                except requests.RequestException:
                    pass
            time.sleep(5)
        raise TakError(f"TAK Server REST not ready after {timeout:.0f} s")

    def trust_ca(self, pem: str, group: str = "__ANON__") -> str:
        """Upload a partner CA into the federation truststore and give every federate of it the group."""
        fingerprint = ca_fingerprint(pem)
        self.call("POST", "/Marti/api/federatecertificates", files={"file": ("ca.pem", pem, "application/x-pem-file")})
        self.call("POST", "/Marti/api/federatecagroups",
                  json={"caId": fingerprint, "group": group, "direction": "BOTH"})
        return fingerprint

    def ca_groups(self, fingerprint: str):
        return self.call("GET", f"/Marti/api/federatecagroups/{fingerprint}", ok=None)

    def add_outgoing(self, name: str, address: str, port: int) -> None:
        self.call("POST", "/Marti/api/outgoingconnections", json={
            "displayName": name, "address": address, "port": port, "enabled": True, "protocolVersion": 2,
            "reconnectInterval": 15, "unlimitedRetries": True, "maxRetries": 0, "tls": True})

    def outgoing(self) -> list:
        data = self.call("GET", "/Marti/api/outgoingconnections", ok=None)
        return data.get("data", data) if isinstance(data, dict) else data
