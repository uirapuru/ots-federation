#!/usr/bin/env bash
# Jednorazowo sklada zlote pliki zamiany CoT <-> GeoEvent z ProtoBufHelper.java
# (TAK Server 5.7-RELEASE-14): tests/daemon/data/golden/<probka>.pb.txt
# i <probka>.back.xml.
#
# ProtoBufHelper lezy w takserver-core, ktorego nie ma w obrazie huba. Zrodlo
# bierzemy z GitHuba, wycinamy dwie metody zalezne od takserver-core
# (protoBuf2delContact, fixupMissionChat) i kompilujemy z bibliotekami
# z federation-hub-broker.jar obrazu huba federacji (FEDHUB_IMAGE).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
TAG="5.7-RELEASE-14"
IMAGE="${FEDHUB_IMAGE:?set FEDHUB_IMAGE to a federation hub image with federation-hub-broker.jar}"
JDK_IMAGE="eclipse-temurin:17-jdk"
SOURCE_URL="https://raw.githubusercontent.com/TAK-Product-Center/Server/$TAG/src/takserver-core/src/main/java/tak/server/federation/ProtoBufHelper.java"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

if ! docker image inspect "$IMAGE" >/dev/null 2>&1; then
    echo "Missing image $IMAGE" >&2
    exit 1
fi

container="$(docker create "$IMAGE")"
docker cp "$container:/opt/tak/federation-hub/jars/federation-hub-broker.jar" "$WORK/broker.jar" >/dev/null
docker rm "$container" >/dev/null

curl -fsSL "$SOURCE_URL" -o "$WORK/ProtoBufHelper.orig.java"

python3 - "$WORK" <<'PY'
import sys
import zipfile
from pathlib import Path

work = Path(sys.argv[1])
(work / "lib").mkdir()
with zipfile.ZipFile(work / "broker.jar") as jar:
    for name in jar.namelist():
        if name.startswith("BOOT-INF/lib/") and name.endswith(".jar"):
            (work / "lib" / name.rsplit("/", 1)[1]).write_bytes(jar.read(name))
dropped_imports = {
    "import com.bbn.marti.service.DistributedSubscriptionManager;",
    "import com.bbn.marti.util.CommonUtil;",
    "import com.bbn.marti.remote.config.CoreConfigFacade;",
}
lines = [line for line in (work / "ProtoBufHelper.orig.java").read_text().split("\n")
         if line.strip() not in dropped_imports
         and "fixupMissionChat" not in line and "getTakServerHost" not in line]
text = "\n".join(lines)
cut = text.index("\tpublic CotEventContainer protoBuf2delContact")
(work / "ProtoBufHelper.java").write_text(text[:cut] + "}\n")
PY

mkdir -p "$WORK/in" "$WORK/out"
cp "$ROOT"/tests/daemon/data/cot/*.xml "$WORK/in/"
cp "$ROOT/scripts/fed-golden/Golden.java" "$WORK/"
docker run --rm -u "$(id -u):$(id -g)" -v "$WORK:/w" -w /w "$JDK_IMAGE" sh -c \
    'mkdir -p cls && javac -nowarn -cp "lib/*" -d cls ProtoBufHelper.java Golden.java && java -cp "cls:lib/*" Golden in out'

mkdir -p "$ROOT/tests/daemon/data/golden"
cp "$WORK"/out/* "$ROOT/tests/daemon/data/golden/"
echo "Zlote pliki w tests/daemon/data/golden: $(ls "$ROOT/tests/daemon/data/golden" | wc -l)"
