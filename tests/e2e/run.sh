#!/usr/bin/env bash
# Próba całości: dwa czyste OTS 1.8.3 z wtyczką ots-federation i hub Javy w lokalnym k3d.
# Stawia projekty Compose ofe2e-a i ofe2e-b, uruchamia scenarios.py, na końcu sprząta
# kontenery, wolumeny, katalog danych i ConfigMapę federacji w hubie (KEEP=1 zostawia wszystko).
#
#   tests/e2e/run.sh            # buduje obrazy (scripts/build.sh --images) i uruchamia próbę
#   SKIP_BUILD=1 tests/e2e/run.sh
#   KEEP=1 tests/e2e/run.sh     # po próbie zostawia stos do oglądania
#
# UWAGA: scenariusz s7 usuwa pod huba, żeby sprawdzić powrót ruchu. Hub jest wspólny, więc
# na chwilę przerywa też inne federacje, które przez niego idą.
#
# Wymaga: docker compose, .venv w katalogu repozytorium i huba federacji TAK (v2) w lokalnym
# klastrze k3d, do którego kubectl ma dostęp. Hub musi przyjmować federacje z ConfigMap
# (register_hub.py). Położenie huba podają zmienne E2E_* (wzór: hub.env.example); run.sh
# wczytuje je z pliku tests/e2e/hub.env albo z pliku w E2E_HUB_ENV.
# Kończy się linią "E2E OK" albo kodem 1.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "${HERE}/../.." && pwd)"
HUB_ENV="${E2E_HUB_ENV:-${HERE}/hub.env}"
if [ -f "${HUB_ENV}" ]; then
    set -a; . "${HUB_ENV}"; set +a
fi
PY="${ROOT}/.venv/bin/python"
# Katalog roboczy usuwamy na końcu tylko wtedy, gdy założył go ten skrypt.
if [ -n "${E2E_WORK:-}" ]; then
    WORK="${E2E_WORK}"; OWN_WORK=0
else
    WORK="$(mktemp -d -t ofe2e.XXXXXX)"; OWN_WORK=1
fi
mkdir -p "${WORK}"
KUBE=(kubectl --context "${E2E_KUBE_CONTEXT:-k3d-fedhub}" -n "${E2E_HUB_NAMESPACE:-fedhub}")
VERSION="$(sed -n 's/^version = "\(.*\)"/\1/p' "${ROOT}/pyproject.toml" | head -1)"
export OTS_FEDERATION_OTS_IMAGE="${OTS_FEDERATION_OTS_IMAGE:-ots-federation/ots:${VERSION}}"

compose() {  # compose <a|b> <args...>
    local side="$1"; shift
    local base=380; [ "${side}" = "b" ] && base=480
    COMPOSE_PROJECT_NAME="ofe2e-${side}" PORT_BASE="${base}" E2E_DATA="${WORK}/${side}/data" \
        docker compose -f "${HERE}/compose.yaml" "$@"
}

cleanup() {
    local code=$?
    if [ "${KEEP:-0}" = "1" ]; then
        echo "KEEP=1: stos zostaje, dane w ${WORK}"
        echo "  sprzątanie: COMPOSE_PROJECT_NAME=ofe2e-a PORT_BASE=380 E2E_DATA=${WORK}/a/data docker compose -f ${HERE}/compose.yaml down -v (i to samo dla b/480)"
        [ -f "${WORK}/hub-id" ] && echo "  ${KUBE[*]} delete configmap federation-$(cat "${WORK}/hub-id")"
        exit "${code}"
    fi
    for side in a b; do
        if [ "${code}" != "0" ] && [ -f "${WORK}/${side}/data/federation/daemon.log" ]; then
            echo "--- ${side}: koniec daemon.log"; tail -n 30 "${WORK}/${side}/data/federation/daemon.log" || true
        fi
        compose "${side}" down -v --remove-orphans > /dev/null 2>&1 || true
    done
    if [ -f "${WORK}/hub-id" ]; then
        "${PY}" "${HERE}/register_hub.py" delete "$(cat "${WORK}/hub-id")" > /dev/null 2>&1 || true
    fi
    if [ "${OWN_WORK}" = "1" ]; then
        # Pliki w katalogu danych należą do uid 1000 z obrazu; sprzątamy je kontenerem, gdy host to inny uid.
        rm -rf "${WORK}" 2> /dev/null || docker run --rm -v "${WORK}:/w" --entrypoint sh \
            "${OTS_FEDERATION_OTS_IMAGE}" -c 'rm -rf /w/*' > /dev/null 2>&1 || true
        rm -rf "${WORK}" 2> /dev/null || true
    else
        echo "E2E_WORK podany z zewnątrz: ${WORK} zostaje"
    fi
    exit "${code}"
}
trap cleanup EXIT

"${KUBE[@]}" get deployment "${E2E_HUB_DEPLOYMENT:-fedhub}" > /dev/null
if [ "${SKIP_BUILD:-0}" != "1" ]; then
    "${ROOT}/scripts/build.sh" --images > "${WORK}/build.log" 2>&1 || { tail -n 30 "${WORK}/build.log"; exit 1; }
fi

pids=()
for side in a b; do
    mkdir -p "${WORK}/${side}/data"
    compose "${side}" up -d --wait --wait-timeout 400 > "${WORK}/up-${side}.log" 2>&1 & pids+=($!)
done
for i in 0 1; do
    wait "${pids[$i]}" || { cat "${WORK}/up-a.log" "${WORK}/up-b.log"; exit 1; }
done

"${PY}" "${HERE}/scenarios.py" --work "${WORK}"
