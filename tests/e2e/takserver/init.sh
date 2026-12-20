#!/bin/bash
# One-shot init inside the TAK Server image for run_direct.sh: TAK CA and certificates
# (server "takserver", admin, user1) on the first start, unencrypted keys for the test
# clients, database schema. /opt/tak/certs/files is a bind mount into the run's work dir.
set -euo pipefail
cd /opt/tak/certs
export STATE=X CITY=X ORGANIZATIONAL_UNIT=ofd-e2e CAPASS=atakatak
if [ ! -f files/ca.pem ]; then
  ./makeRootCa.sh --ca-name ofd-e2e-tak-root
  ./makeCert.sh server takserver
  ./makeCert.sh client admin
  ./makeCert.sh client user1
  for name in admin user1; do
    openssl rsa -in "files/${name}.key" -passin pass:atakatak -out "files/${name}.nopass.key"
  done
fi
# The federation truststore starts with the TAK CA only; partner CAs come later through REST.
[ -f files/fed-truststore.jks ] || keytool -importcert -noprompt -alias ofd-e2e-tak-root \
  -file files/ca.pem -keystore files/fed-truststore.jks -storepass atakatak
chmod -R a+rwX files
cd /opt/tak
for _ in $(seq 1 30); do
  java -jar db-utils/SchemaManager.jar upgrade && exit 0
  sleep 3
done
exit 1
