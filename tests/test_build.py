"""Packaging checks. Docker-marked ones need dist/ and images from `scripts/build.sh --images`."""

import subprocess
import zipfile
from pathlib import Path

import pytest

docker = pytest.mark.docker

ROOT = Path(__file__).resolve().parent.parent
VERSION = next(line.split('"')[1] for line in (ROOT / "pyproject.toml").read_text().splitlines()
               if line.startswith("version = "))
DAEMON = f"ots-federation/daemon:{VERSION}"
OTS = f"ots-federation/ots:{VERSION}"
BASE = "ghcr.io/brian7704/opentakserver:1.8.3"


def run_in(image, *args):
    return subprocess.run(["docker", "run", "--rm", "--entrypoint", args[0], image, *args[1:]],
                          capture_output=True, text=True, timeout=180)


@docker
def test_wheel_has_both_packages_and_entry_point():
    wheels = sorted((ROOT / "dist").glob("ots_federation-*.whl"))
    assert wheels, "no wheel in dist/ - run scripts/build.sh"
    with zipfile.ZipFile(wheels[-1]) as z:
        names = z.namelist()
        entry = z.read(next(n for n in names if n.endswith("entry_points.txt"))).decode()
    assert "ots-federation = ots_federation.plugin:FederationPlugin" in entry
    assert any(n.startswith("ots_federation_daemon/") for n in names)


@docker
@pytest.mark.parametrize("arch", ["amd64", "arm64"])
def test_wheelhouse_has_pinned_deps(arch):
    files = [p.name for p in (ROOT / "dist" / f"wheelhouse-{arch}").glob("*.whl")]
    for needle in ("grpcio-1.84.0", "protobuf-7.36.2", "lxml-6.1.3", "cryptography-50.0.1", "cffi-2.1.1", "pycparser-", "ots_federation-"):
        assert any(f.startswith(needle) for f in files), needle
    for tag in ("cp312", "cp313"):
        assert any(f.startswith("cffi-2.1.1") and tag in f for f in files), f"cffi {tag}"


@docker
def test_daemon_image_imports_and_pip_check():
    r = run_in(DAEMON, "python", "-c", "import ots_federation_daemon.main, grpc, aio_pika, lxml")
    assert r.returncode == 0, r.stderr
    r = run_in(DAEMON, "python", "-m", "pip", "check")
    assert r.returncode == 0, r.stdout + r.stderr


@docker
def test_ots_image_plugin_and_daemon_venv():
    r = run_in(OTS, "/app/venv/bin/python", "-c",
               "from importlib.metadata import entry_points; "
               "print([e.value for e in entry_points(group='opentakserver.plugin') if e.name=='ots-federation'])")
    assert "ots_federation.plugin:FederationPlugin" in r.stdout, r.stderr
    r = run_in(OTS, "/app/federation-venv/bin/python", "-c", "import ots_federation_daemon.main, grpc")
    assert r.returncode == 0, r.stderr
    r = run_in(OTS, "sh", "-c", "echo $OTS_FEDERATION_DAEMON_PYTHON")
    assert r.stdout.strip() == "/app/federation-venv/bin/python"


@docker
def test_ots_image_pip_check_clean_in_both_venvs():
    for py in ("/app/venv/bin/python", "/app/federation-venv/bin/python"):
        r = run_in(OTS, py, "-m", "pip", "check")
        assert r.returncode == 0, f"{py}: {r.stdout}{r.stderr}"


@docker
def test_plugin_does_not_change_ots_dependencies():
    def freeze(image):
        out = run_in(image, "/app/venv/bin/python", "-m", "pip", "freeze").stdout.splitlines()
        return sorted(line for line in out if not line.lower().startswith("ots-federation"))

    assert freeze(OTS) == freeze(BASE)


@docker
def test_daemon_and_ots_images_share_uid_gid():
    ids = lambda image: run_in(image, "sh", "-c", "id -u; id -g").stdout.split()
    assert ids(DAEMON) == ids(OTS) == ["1000", "1024"]


def test_version_consistent_across_package_and_deploy_files():
    assert VERSION == "0.3.0"
    daemon_init = (ROOT / "daemon/ots_federation_daemon/__init__.py").read_text()
    assert f'__version__ = "{VERSION}"' in daemon_init
    plugin = (ROOT / "plugin/ots_federation/plugin.py").read_text()
    assert f'VERSION = "{VERSION}"' in plugin
    for rel in ("deploy/compose/compose.federation.yaml", "tests/e2e/compose.yaml", "docs/install.md"):
        text = (ROOT / rel).read_text()
        assert f":{VERSION}" in text, rel
        assert ":0.1.0" not in text, rel


def test_compose_publishes_server_port_on_daemon_container():
    import yaml

    compose = yaml.safe_load((ROOT / "deploy/compose/compose.federation.yaml").read_text())
    daemon = compose["services"]["federation-daemon"]
    assert "${OTS_FEDERATION_SERVER_PORT:-9001}:9001" in daemon["ports"]
    env = daemon["environment"]
    assert str(env["FED_SERVER_PORT"]) == "9001"
    assert "OTS_FEDERATION_SERVER_BIND" in env["FED_SERVER_BIND"]
    # Diagnostics and metrics stay inside the Compose network.
    assert not any("9109" in p or "9110" in p for p in daemon["ports"])


def test_compose_server_port_published_by_its_own_fragment():
    """Subprocess mode: the ots container publishes the role port only through the optional
    fragment, with the same variable the plugin reads for the role port."""
    import yaml

    main = yaml.safe_load((ROOT / "deploy/compose/compose.federation.yaml").read_text())
    assert "ports" not in main["services"]["ots"]
    server = yaml.safe_load((ROOT / "deploy/compose/compose.federation.server.yaml").read_text())
    assert server["services"]["ots"]["ports"] == [
        "${OTS_FEDERATION_SERVER_PORT:-9001}:${OTS_FEDERATION_SERVER_PORT:-9001}"]


def test_compose_passes_deployment_settings_to_the_plugin():
    import yaml

    from ots_federation import settings

    compose = yaml.safe_load((ROOT / "deploy/compose/compose.federation.yaml").read_text())
    env = compose["services"]["ots"]["environment"]
    for name in (settings.ENV_SERVER_NAME, settings.ENV_SERVER_ROLE, settings.ENV_SERVER_PORT,
                 settings.ENV_HUB_ADDRESS, settings.ENV_HUB_SERVER_NAME, settings.ENV_HUB_CA_FILE):
        # Empty when unset: the plugin then works the value out itself.
        assert env[name] == "${" + name + ":-}", name
    daemon = compose["services"]["federation-daemon"]["environment"]
    assert "OTS_FEDERATION_SERVER_NAME" in daemon["FED_ENV_NAME"] and "OTS_FEDERATION_ENV_NAME" in daemon["FED_ENV_NAME"]


def test_compose_external_daemon_runs_without_hub():
    """External mode with direct links only: the hub variables are optional (empty = no hub)."""
    import yaml

    compose = yaml.safe_load((ROOT / "deploy/compose/compose.federation.yaml").read_text())
    env = compose["services"]["federation-daemon"]["environment"]
    assert env["FED_HUB_ADDRESS"] == "${OTS_FEDERATION_HUB_ADDRESS:-}"
    assert env["FED_HUB_SERVER_NAME"] == "${OTS_FEDERATION_HUB_SERVER_NAME:-}"
