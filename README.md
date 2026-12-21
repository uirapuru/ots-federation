# ots-federation

Federation for OpenTAKServer (OTS) 1.8.3: an OTS plugin with an admin screen and a standalone
daemon, `ots_federation_daemon`, that talks to a TAK Federation Hub. Polish version: [README.pl.md](README.pl.md).

Installation: [docs/install.md](docs/install.md). Known limitations: [docs/known-limitations.md](docs/known-limitations.md).

## State: stage 2

Stage 1 connects OTS servers through an existing TAK Federation Hub (Federation v2 protocol).
Stage 2 adds direct connections without a hub.

What works. The end-to-end run on two clean OTS 1.8.3 and a TAK Server 5.7 hub checks positions,
markers, chat, direct messages, scope changes and a hub restart; unit tests cover the rest.

- The plugin screen, in English and Polish, for OTS administrators only.
- A new federation sends nothing until the administrator chooses a scope: everything
  (needs explicit confirmation), selected groups or Data Sync missions.
- Positions, markers, drawings, alerts, deletions, group chat and direct messages.
- Partner data lands in one local incoming group. The administrator picks who sees it.
- Scope and incoming group changes take effect within about 5 seconds, without restarting OTS or the daemon.
- Diagnostics (hub connection, counters, dropped messages, connection test), CA export and backup.
- The daemon runs inside the OTS container (default) or as a separate container.

Stage 2, direct connections without a hub:

- Outgoing: the daemon connects to a partner's address (a TAK Server 5.8 or an OTS). The administrator
  pastes the partner CA (one certificate or a bundle with intermediates); trust is pinned to that bundle.
- Incoming (server role): the plugin issues a server certificate, the daemon listens on a port you
  publish (default 9001), and a partner whose certificate chains to its pasted CA connects in.
- The "Details for the partner" section gives the partner our server name, address, port, CA and fingerprint.
- Partner group labels (`partner_groups`) let OTS 1.8.3 without the plugin accept our events.
- Same scope, filters and routing rules as for the hub; direct links and the hub work side by side.
- Instructions for the partner's administrator (TAK Server 5.8 REST, OTS 1.8.3) are in [docs/install.md](docs/install.md).

Not yet:

- Invitations (stage 3). Until then the second server enters the partner's `FED-XXXX` group by hand.
- Relay servers (stage 4).
- Files and photos (stage 5).
- Data Sync missions on clean OTS 1.8.3: measured, but they do not arrive yet (see known limitations).

## What you need

- For the hub path: a TAK Federation Hub (v2) that both servers connect to. The plugin has no hub of its own.
- For a direct path: the partner's address and CA, and for incoming links an open port (see install guide).
- Someone with access to the hub who registers our federation CA. Download the CA on the plugin
  screen ("Server and hub", "Download our CA") or from `GET /api/plugins/ots-federation/export-ca`.
- The hub CA, address and TLS name: on the plugin screen, or in deployment variables
  (`OTS_FEDERATION_HUB_*`, see the install guide).

After installation the plugin works without a visit to the screen: our server name comes from
`OTS_FQDN`, the federation CA is created on the first start, and the server role is on at port 9001.
Deployment variables and the screen override these defaults; "Restore default settings" drops
the values saved on the screen.

Trust: the plugin stores the partner CA you paste (`partner_ca_pem`) and shows its fingerprint.
On a hub link, the hub decides which servers may talk to each other; the daemon does not check
the partner CA then. On a direct link the daemon accepts only a partner whose certificate
chains to the pasted CA bundle; the host name in the partner certificate is not a basis of trust.

Do not enable the built-in OTS federation on the same server at the same time. Running both is not
tested, and the same data could be sent twice.

## Accounts the plugin creates

- `fed_daemon`: an OTS administrator account the daemon uses for the OTS API. Its password is
  random and is stored in `<OTS_DATA_FOLDER>/federation/daemon-admin.secret` with mode 0600.
- `fed_FED_XXXX`: one technical account per federation. It has a client certificate and writes
  partner data into the incoming group.

The plugin hides both from the viewer lists on its screen. Deleting a federation deletes its
technical account.

## Development

    uv venv -p 3.12 .venv
    uv pip install --python .venv/bin/python -e ".[daemon,dev]"
    .venv/bin/pytest tests -q
    .venv/bin/python -m ots_federation_daemon

Daemon dependencies live only in the `daemon` extra and belong in a separate virtualenv.
The plugin adds no dependencies to the OTS virtualenv.

`tests/e2e/run.sh` runs the end-to-end test: two OTS instances in Docker Compose and a TAK Federation
Hub in a local Kubernetes (k3d) cluster. The hub must register federations from ConfigMaps
(`tests/e2e/register_hub.py`). The hub is not part of this repository. Describe yours in
`tests/e2e/hub.env` (template: `tests/e2e/hub.env.example`).

The daemon started as the federation sidecar of an earlier private project. Its metric names
(`fed_sidecar_*`) and some identifiers on the wire come from there (see known limitations).

License: GPL-3.0-or-later.
