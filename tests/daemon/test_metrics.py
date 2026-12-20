from ots_federation_daemon.metrics import Metrics


def value(metrics, name, **labels):
    return metrics.registry.get_sample_value(name, labels)


def test_metric_names_and_labels_match_spec():
    metrics = Metrics()
    metrics.set_groups(["FED-AAAA"])
    metrics.message("FED-AAAA", "out", "chat")
    metrics.drop("FED-AAAA", "loop")
    metrics.hub_connected.set(1)
    metrics.group_ready.labels("FED-AAAA").set(1)
    metrics.queue_depth.labels("FED-AAAA").set(3)
    assert value(metrics, "fed_sidecar_messages_total",
                 group="FED-AAAA", direction="out", kind="chat") == 1
    assert value(metrics, "fed_sidecar_dropped_total", group="FED-AAAA", reason="loop") == 1
    assert value(metrics, "fed_sidecar_hub_connected") == 1
    assert value(metrics, "fed_sidecar_group_ready", group="FED-AAAA") == 1
    assert value(metrics, "fed_sidecar_outgoing_queue_depth", group="FED-AAAA") == 3
    assert value(metrics, "fed_sidecar_last_message_timestamp_seconds",
                 group="FED-AAAA", direction="out") > 1_700_000_000


def test_forget_group_removes_its_gauges():
    metrics = Metrics()
    metrics.group_ready.labels("FED-AAAA").set(1)
    metrics.queue_depth.labels("FED-AAAA").set(1)
    metrics.forget_group("FED-AAAA")
    metrics.forget_group("FED-ZZZZ")
    assert value(metrics, "fed_sidecar_group_ready", group="FED-AAAA") is None
    assert value(metrics, "fed_sidecar_outgoing_queue_depth", group="FED-AAAA") is None
