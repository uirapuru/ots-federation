import os

import pytest


def pytest_configure(config):
    config.addinivalue_line("markers", "docker: image build checks (run only with RUN_DOCKER=1)")


def pytest_collection_modifyitems(config, items):
    skip = pytest.mark.skip(reason="Docker image tests: set RUN_DOCKER=1")
    for item in items:
        if "docker" in item.keywords and os.environ.get("RUN_DOCKER") != "1":
            item.add_marker(skip)
