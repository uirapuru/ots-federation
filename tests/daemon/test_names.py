import re

import pytest

from ots_federation_daemon import names


def test_technical_user_uses_only_characters_allowed_by_ots():
    # F10: OTS dopuszcza litery, cyfry, '_' i '.'.
    username = names.tech_username("FED-7K2Q")
    assert username == "fed_FED_7K2Q"
    assert re.fullmatch(r"[A-Za-z0-9_.]+", username)


@pytest.mark.parametrize("group", ["FED-7K2", "FED-7K2Q\n"])
def test_rejects_invalid_group(group):
    with pytest.raises(ValueError):
        names.tech_username(group)


def test_resource_names():
    assert names.outgoing_queue("FED-7K2Q") == "fed.FED-7K2Q"
    assert names.sidecar_configmap("alfa") == "alfa-fed-sidecar"
    assert names.fed_ca_secret("alfa") == "alfa-fed-ca"
    assert names.sidecar_tls_secret("alfa") == "alfa-fed-sidecar-tls"
    assert names.users_secret("alfa") == "alfa-fed-users"
    assert names.sidecar_common_name("alfa") == "fed-alfa"
    assert names.server_id("alfa") == "taklab-alfa"


def test_missions_queue_name():
    from ots_federation_daemon.names import missions_queue
    assert missions_queue("FED-AAAA") == "fed.FED-AAAA.missions"
    with pytest.raises(ValueError):
        missions_queue("zla")
