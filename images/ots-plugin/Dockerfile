# OTS z wtyczką ots-federation i demonem w osobnym venv.
# Kontekst: katalog główny repozytorium; koło musi leżeć w dist/ (scripts/build.sh).
ARG OTS_IMAGE=ghcr.io/brian7704/opentakserver:1.8.3
FROM ${OTS_IMAGE}

COPY --chown=ots:ots dist/ots_federation-*.whl /tmp/wheels/
# Wtyczka trafia do venv OTS z --no-deps: nie wolno ruszyć przypiętych zależności serwera.
# Demon dostaje własny venv na tym samym interpreterze (Python 3.13) wraz ze swoimi zależnościami.
RUN WHEEL="$(ls /tmp/wheels/ots_federation-*.whl)" \
 && /app/venv/bin/python -m pip install --no-cache-dir --no-deps "${WHEEL}" \
 && /app/venv/bin/python -m venv /app/federation-venv \
 && /app/federation-venv/bin/pip install --no-cache-dir "ots-federation[daemon] @ file://${WHEEL}" \
 && rm -rf /tmp/wheels

ENV OTS_FEDERATION_DAEMON_PYTHON=/app/federation-venv/bin/python
