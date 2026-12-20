#!/usr/bin/env bash
# Buduje wydanie w dist/: koło ots-federation (wtyczka i demon w jednym kole),
# wheelhouse-amd64/ i wheelhouse-arm64/ z zależnościami demona oraz opcjonalnie obrazy.
# Użycie: scripts/build.sh [--images] [--ots-image <obraz>]
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
VERSION="$(sed -n 's/^version = "\(.*\)"/\1/p' "${ROOT}/pyproject.toml" | head -1)"
OTS_IMAGE="ghcr.io/brian7704/opentakserver:1.8.3"
IMAGES=0
PYTHONS=(312 313)   # requires-python >= 3.12, więc cp311 pomijamy

while [ $# -gt 0 ]; do
    case "$1" in
        --images) IMAGES=1; shift ;;
        --ots-image) OTS_IMAGE="${2:?brak wartości --ots-image}"; IMAGES=1; shift 2 ;;
        *) echo "Nieznany argument: $1" >&2; exit 2 ;;
    esac
done

DIST="${ROOT}/dist"
mkdir -p "${DIST}"
rm -f "${DIST}"/ots_federation-*.whl
uv build --wheel --out-dir "${DIST}" "${ROOT}"
WHEEL="$(ls "${DIST}"/ots_federation-*.whl | head -1)"

# Zależności demona z przypiętych wersji w extra "daemon".
REQS="$(mktemp)"
trap 'rm -f "${REQS}"' EXIT
python3 - "${ROOT}/pyproject.toml" > "${REQS}" <<'PY'
import sys, tomllib
with open(sys.argv[1], "rb") as f:
    print("\n".join(tomllib.load(f)["project"]["optional-dependencies"]["daemon"]))
PY

PIP=(uvx --from pip pip)
command -v pip > /dev/null 2>&1 && PIP=(pip)

for pair in amd64:x86_64 arm64:aarch64; do
    arch="${pair%%:*}"; plat="${pair##*:}"
    dir="${DIST}/wheelhouse-${arch}"
    rm -rf "${dir}"; mkdir -p "${dir}"
    for py in "${PYTHONS[@]}"; do
        "${PIP[@]}" download --quiet --only-binary=:all: --dest "${dir}" \
            --platform "manylinux2014_${plat}" --platform "manylinux_2_28_${plat}" \
            --platform "manylinux_2_17_${plat}" \
            --python-version "${py}" --implementation cp -r "${REQS}"
    done
    cp "${WHEEL}" "${dir}/"
    echo "wheelhouse-${arch}: $(ls "${dir}" | wc -l) plików"
done

if [ "${IMAGES}" = "1" ]; then
    docker build -f "${ROOT}/images/daemon/Dockerfile" -t "ots-federation/daemon:${VERSION}" "${ROOT}"
    docker build -f "${ROOT}/images/ots-plugin/Dockerfile" --build-arg "OTS_IMAGE=${OTS_IMAGE}" \
        -t "ots-federation/ots:${VERSION}" "${ROOT}"
fi
echo "Gotowe: ${DIST}"
