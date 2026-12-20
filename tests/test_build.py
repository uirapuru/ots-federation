"""Packaging checks: need dist/ and images from `scripts/build.sh --images`."""

import subprocess
import zipfile
from pathlib import Path

import pytest

pytestmark = pytest.mark.docker

ROOT = Path(__file__).resolve().parent.parent
VERSION = next(line.split('"')[1] for line in (ROOT / "pyproject.toml").read_text().splitlines()
               if line.startswith("version = "))
DAEMON = f"ots-federation/daemon:{VERSION}"
OTS = f"ots-federation/ots:{VERSION}"
BASE = "ghcr.io/brian7704/opentakserver:1.8.3"


def run_in(image, *args):
    return subprocess.run(["docker", "run", "--rm", "--entrypoint", args[0], image, *args[1:]],
                          capture_output=True, text=True, timeout=180)


def test_wheel_has_both_packages_and_entry_point():
    wheels = sorted((ROOT / "dist").glob("ots_federation-*.whl"))
    assert wheels, "no wheel in dist/ - run scripts/build.sh"
    with zipfile.ZipFile(wheels[-1]) as z:
        names = z.namelist()
        entry = z.read(next(n for n in names if n.endswith("entry_points.txt"))).decode()
    assert "ots-federation = ots_federation.plugin:FederationPlugin" in entry
    assert any(n.startswith("ots_federation_daemon/") for n in names)


@pytest.mark.parametrize("arch", ["amd64", "arm64"])
def test_wheelhouse_has_pinned_deps(arch):
    files = [p.name for p in (ROOT / "dist" / f"wheelhouse-{arch}").glob("*.whl")]
    for needle in ("grpcio-1.84.0", "protobuf-7.36.2", "lxml-6.1.3", "ots_federation-"):
        assert any(f.startswith(needle) for f in files), needle


def test_daemon_image_imports_and_pip_check():
    r = run_in(DAEMON, "python", "-c", "import ots_federation_daemon.main, grpc, aio_pika, lxml")
    assert r.returncode == 0, r.stderr
    r = run_in(DAEMON, "python", "-m", "pip", "check")
    assert r.returncode == 0, r.stdout + r.stderr


def test_ots_image_plugin_and_daemon_venv():
    r = run_in(OTS, "/app/venv/bin/python", "-c",
               "from importlib.metadata import entry_points; "
               "print([e.value for e in entry_points(group='opentakserver.plugin') if e.name=='ots-federation'])")
    assert "ots_federation.plugin:FederationPlugin" in r.stdout, r.stderr
    r = run_in(OTS, "/app/federation-venv/bin/python", "-c", "import ots_federation_daemon.main, grpc")
    assert r.returncode == 0, r.stderr
    r = run_in(OTS, "sh", "-c", "echo $OTS_FEDERATION_DAEMON_PYTHON")
    assert r.stdout.strip() == "/app/federation-venv/bin/python"


def test_ots_image_pip_check_clean_in_both_venvs():
    for py in ("/app/venv/bin/python", "/app/federation-venv/bin/python"):
        r = run_in(OTS, py, "-m", "pip", "check")
        assert r.returncode == 0, f"{py}: {r.stdout}{r.stderr}"


def test_plugin_does_not_change_ots_dependencies():
    def freeze(image):
        out = run_in(image, "/app/venv/bin/python", "-m", "pip", "freeze").stdout.splitlines()
        return sorted(line for line in out if not line.lower().startswith("ots-federation"))

    assert freeze(OTS) == freeze(BASE)


def test_daemon_and_ots_images_share_uid_gid():
    ids = lambda image: run_in(image, "sh", "-c", "id -u; id -g").stdout.split()
    assert ids(DAEMON) == ids(OTS) == ["1000", "1024"]
