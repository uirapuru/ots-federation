# Samodzielny demon federacji (tryb "external", np. Compose).
# Kontekst: katalog główny repozytorium; koło musi leżeć w dist/ (scripts/build.sh).
FROM python:3.13-slim AS build
RUN python -m venv /app/venv
COPY dist/ots_federation-*.whl /tmp/wheels/
# Zależności demona przypięte w extra "daemon" koła.
RUN WHEEL="$(ls /tmp/wheels/ots_federation-*.whl)" \
 && /app/venv/bin/pip install --no-cache-dir "ots-federation[daemon] @ file://${WHEEL}" \
 && rm -rf /tmp/wheels

FROM python:3.13-slim
# Ten sam uid/gid co użytkownik ots w obrazie OTS (1000:1024): wspólny wolumen /app/ots.
RUN addgroup --gid 1024 ots \
 && adduser --home /app --disabled-password --gecos "" --uid 1000 --gid 1024 ots
COPY --from=build --chown=ots:ots /app/venv /app/venv
USER ots
WORKDIR /app
ENV PATH="/app/venv/bin:$PATH" PYTHONUNBUFFERED=1 OTS_FEDERATION_DAEMON_MODE=external
EXPOSE 9109 9110
ENTRYPOINT ["python", "-m", "ots_federation_daemon"]
STOPSIGNAL SIGTERM
