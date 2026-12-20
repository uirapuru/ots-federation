"""Register a federation of two plugin servers in a TAK Federation Hub running in Kubernetes.

The test hub runs a reconciler that reads ConfigMaps federation-<id> labelled
<E2E_HUB_LABEL>=true: two members of kind external with the federation CA each plugin exports
(GET export-ca). The reconciler picks such a ConfigMap up within a minute. Another hub needs
another way to register the two CAs; only this file knows the format.

The hub location comes from the environment (see run.sh and hub.env.example).

    register_hub.py put <id> <group> <name-a> <ca-a.pem> <name-b> <ca-b.pem>
    register_hub.py delete <id>
"""

import json
import os
import subprocess
import sys

CONTEXT = os.environ.get("E2E_KUBE_CONTEXT", "k3d-fedhub")
NAMESPACE = os.environ.get("E2E_HUB_NAMESPACE", "fedhub")
LABEL = os.environ.get("E2E_HUB_LABEL", "federation.example.org/federation")


def kubectl(*args: str, stdin: str | None = None) -> str:
    result = subprocess.run(["kubectl", "--context", CONTEXT, "-n", NAMESPACE, *args],
                            input=stdin, capture_output=True, text=True, check=True)
    return result.stdout


def configmap(fed_id: str, group: str, members: list[tuple[str, str]]) -> dict:
    data = {"id": fed_id, "group": group,
            "members": [{"name": name, "kind": "external", "ca_pem": pem} for name, pem in members]}
    return {
        "apiVersion": "v1", "kind": "ConfigMap",
        "metadata": {"name": f"federation-{fed_id}", "labels": {LABEL: "true"}},
        "data": {"federation.json": json.dumps(data, sort_keys=True)},
    }


def put(fed_id: str, group: str, members: list[tuple[str, str]]) -> None:
    kubectl("apply", "-f", "-", stdin=json.dumps(configmap(fed_id, group, members)))


def delete(fed_id: str) -> None:
    kubectl("delete", "configmap", f"federation-{fed_id}", "--ignore-not-found")


def main(argv: list[str]) -> int:
    if len(argv) == 7 and argv[0] == "put":
        _, fed_id, group, name_a, ca_a, name_b, ca_b = argv
        with open(ca_a) as a, open(ca_b) as b:
            put(fed_id, group, [(name_a, a.read()), (name_b, b.read())])
        return 0
    if len(argv) == 2 and argv[0] == "delete":
        delete(argv[1])
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
