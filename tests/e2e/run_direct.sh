#!/usr/bin/env bash
# Próba całości etapu 2: federacje bezpośrednie, bez huba.
#
# Stawia projekty Compose:
#   ofd-a, ofd-b  OTS 1.8.3 z wtyczką ots-federation (plik compose.yaml z etapu 1),
#   ofd-c         czysty OTS 1.8.3 bez wtyczki (ten sam plik, obraz ghcr.io/brian7704/opentakserver:1.8.3),
#   ofd-tak       TAK Server 5.8 z PostGIS (takserver/compose.yaml), tylko gdy obraz jest lokalnie.
# Wszystkie kontenery ots i takserver są we wspólnej sieci ofd-net i łączą się po nazwach:
# zapora hosta nie wpuszcza ruchu z kontenerów na porty hosta.
# Uruchamia scenarios_direct.py, na końcu sprząta kontenery, wolumeny, sieć i katalog danych
# (KEEP=1 zostawia wszystko).
#
#   tests/e2e/run_direct.sh             # buduje obrazy (scripts/build.sh --images) i uruchamia próbę
#   SKIP_BUILD=1 tests/e2e/run_direct.sh
#   KEEP=1 tests/e2e/run_direct.sh
#   E2E_TAKSERVER_IMAGE=... tests/e2e/run_direct.sh   # obraz TAK Servera (domyślnie taklab/takserver:5.8-RELEASE-75)
#
# Obrazu TAK Servera nie budujemy (licencja). Gdy go nie ma, scenariusze 2 i 3 kończą się linią SKIP.
# Kończy się linią "E2E DIRECT OK" albo kodem 1.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "${HERE}/../.." && pwd)"
PY="${ROOT}/.venv/bin/python"
if [ -n "${E2E_WORK:-}" ]; then
    WORK="${E2E_WORK}"; OWN_WORK=0
else
    WORK="$(mktemp -d -t ofd.XXXXXX)"; OWN_WORK=1
fi
mkdir -p "${WORK}"
VERSION="$(sed -n 's/^version = "\(.*\)"/\1/p' "${ROOT}/pyproject.toml" | head -1)"
PLUGIN_IMAGE="${OTS_FEDERATION_OTS_IMAGE:-ots-federation/ots:${VERSION}}"
PLAIN_IMAGE="${E2E_PLAIN_OTS_IMAGE:-ghcr.io/brian7704/opentakserver:1.8.3}"
export E2E_TAKSERVER_IMAGE="${E2E_TAKSERVER_IMAGE:-taklab/takserver:5.8-RELEASE-75}"
export E2E_NETWORK="${E2E_NETWORK:-ofd-net}"
# Stałe podsieci (compose.subnet.yaml): pula adresów Dockera bywa wyczerpana. Inny prefiks: E2E_SUBNET_PREFIX.
NET="${E2E_SUBNET_PREFIX:-10.231}"
SIDES=(a b c)
TAK=0
OWN_NETWORK=0
docker image inspect "${E2E_TAKSERVER_IMAGE}" > /dev/null 2>&1 && TAK=1

compose() {  # compose <a|b|c> <args...>
    local side="$1"; shift
    local base net image="${PLUGIN_IMAGE}"
    case "${side}" in a) base=560; net=1 ;; b) base=570; net=2 ;; c) base=590; net=3; image="${PLAIN_IMAGE}" ;; esac
    COMPOSE_PROJECT_NAME="ofd-${side}" PORT_BASE="${base}" E2E_DATA="${WORK}/${side}/data" \
        OTS_FEDERATION_OTS_IMAGE="${image}" E2E_K3D_NETWORK="${E2E_NETWORK}" E2E_SUBNET="${NET}.${net}.0/24" \
        docker compose -f "${HERE}/compose.yaml" -f "${HERE}/compose.subnet.yaml" "$@"
}

compose_tak() {
    COMPOSE_PROJECT_NAME=ofd-tak E2E_TAK_DATA="${WORK}/tak" E2E_SUBNET="${NET}.4.0/24" \
        docker compose -f "${HERE}/takserver/compose.yaml" -f "${HERE}/compose.subnet.yaml" "$@"
}

cleanup() {
    local code=$?
    if [ "${KEEP:-0}" = "1" ]; then
        echo "KEEP=1: stos zostaje, dane w ${WORK}"
        echo "  sprzątanie: docker compose -p ofd-a|ofd-b|ofd-c|ofd-tak down -v; docker network rm ${E2E_NETWORK}; rm -rf ${WORK}"
        exit "${code}"
    fi
    for side in "${SIDES[@]}"; do
        if [ "${code}" != "0" ] && [ -f "${WORK}/${side}/data/federation/daemon.log" ]; then
            echo "--- ${side}: koniec daemon.log"; tail -n 40 "${WORK}/${side}/data/federation/daemon.log" || true
        fi
        compose "${side}" down -v --remove-orphans > /dev/null 2>&1 || true
    done
    if [ "${TAK}" = "1" ]; then
        if [ "${code}" != "0" ]; then
            echo "--- tak: koniec logu federacji"
            docker exec ofd-tak-takserver-1 bash -c 'tail -n 40 /opt/tak/logs/takserver-messaging.log' 2>/dev/null \
                | grep -i fed || true
        fi
        compose_tak down -v --remove-orphans > /dev/null 2>&1 || true
    fi
    # Sieć usuwamy tylko wtedy, gdy założył ją ten skrypt.
    [ "${OWN_NETWORK}" = "1" ] && { docker network rm "${E2E_NETWORK}" > /dev/null 2>&1 || true; }
    if [ "${OWN_WORK}" = "1" ]; then
        # Pliki OTS należą do uid 1000 z obrazu, pliki TAK do uid TAK Servera; sprzątamy je kontenerem.
        rm -rf "${WORK}" 2> /dev/null || docker run --rm -v "${WORK}:/w" --user 0 --entrypoint sh \
            "${PLUGIN_IMAGE}" -c 'rm -rf /w/*' > /dev/null 2>&1 || true
        rm -rf "${WORK}" 2> /dev/null || true
    else
        echo "E2E_WORK podany z zewnątrz: ${WORK} zostaje"
    fi
    exit "${code}"
}
trap cleanup EXIT

if [ "${SKIP_BUILD:-0}" != "1" ]; then
    "${ROOT}/scripts/build.sh" --images > "${WORK}/build.log" 2>&1 || { tail -n 30 "${WORK}/build.log"; exit 1; }
fi
if ! docker network inspect "${E2E_NETWORK}" > /dev/null 2>&1; then
    docker network create --subnet "${NET}.0.0/24" "${E2E_NETWORK}" > /dev/null
    OWN_NETWORK=1
fi

pids=()
for side in "${SIDES[@]}"; do
    mkdir -p "${WORK}/${side}/data"
    compose "${side}" up -d --wait --wait-timeout 400 > "${WORK}/up-${side}.log" 2>&1 & pids+=($!)
done
if [ "${TAK}" = "1" ]; then
    mkdir -p "${WORK}/tak/files"
    cp "${HERE}/takserver/CoreConfig.xml" "${WORK}/tak/CoreConfig.xml"
    chmod 666 "${WORK}/tak/CoreConfig.xml"
    chmod 777 "${WORK}/tak/files"
    # Bez --wait: kontrola zdrowia z obrazu TAK nie pasuje do tej konfiguracji. Gotowość sprawdza scenarios_direct.py.
    compose_tak up -d > "${WORK}/up-tak.log" 2>&1 & pids+=($!)
else
    echo "SKIP TAK Server: brak obrazu ${E2E_TAKSERVER_IMAGE}"
fi
for pid in "${pids[@]}"; do
    wait "${pid}" || { cat "${WORK}"/up-*.log; exit 1; }
done

args=(--work "${WORK}")
[ "${TAK}" = "1" ] || args+=(--no-tak)
"${PY}" "${HERE}/scenarios_direct.py" "${args[@]}"
