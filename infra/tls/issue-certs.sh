#!/bin/sh
# Issues the local TLS certificates for the edge (run by the one-shot `certs` Compose service):
#
#   - a local CA, restricted by a name constraint to *.localhost: even if its key leaked, it could
#     not issue a certificate any browser accepts for a real site;
#   - a server certificate for remitops.localhost and auth.remitops.localhost, signed by that CA.
#
# Keys stay in the Docker volume mounted at /certs and never reach the repository or the host
# disk. Only the CA certificate (public) is copied to /export, for the tests and for anyone who
# wants their browser to trust it. Re-running keeps whatever is still valid.
set -eu
umask 077

CERTS=/certs
EXPORT=/export
HOSTS="remitops.localhost auth.remitops.localhost"
CA_DAYS=825
SERVER_DAYS=397                  # browsers reject server certificates valid for over 398 days
RENEW_BEFORE=$((30 * 24 * 3600))  # reissue the server certificate 30 days before it expires
TRAEFIK_UID=65532                 # Traefik's user (compose.yaml) reads the server key; nobody else

cd "$CERTS"

if [ ! -s ca.key ] || [ ! -s ca.crt ]; then
    echo "certs: issuing a new local CA"
    openssl req -x509 -new -nodes -sha256 -days "$CA_DAYS" \
        -newkey ec -pkeyopt ec_paramgen_curve:P-256 -keyout ca.key -out ca.crt \
        -subj "/CN=RemitOps local development CA" \
        -addext "basicConstraints=critical,CA:TRUE,pathlen:0" \
        -addext "keyUsage=critical,keyCertSign,cRLSign" \
        -addext "nameConstraints=critical,permitted;DNS:localhost"
    rm -f server.crt   # certificates from an earlier CA are no longer valid
fi

if [ -s server.crt ] && [ -s server.key ] \
    && openssl verify -CAfile ca.crt server.crt >/dev/null 2>&1 \
    && openssl x509 -in server.crt -noout -checkend "$RENEW_BEFORE" >/dev/null; then
    echo "certs: server certificate is still valid"
else
    echo "certs: issuing a server certificate for: $HOSTS"
    san=""
    for host in $HOSTS; do san="${san:+$san,}DNS:$host"; done
    openssl req -new -nodes -sha256 \
        -newkey ec -pkeyopt ec_paramgen_curve:P-256 -keyout server.key -out server.csr \
        -subj "/CN=remitops.localhost"
    printf '%s\n' \
        "basicConstraints=critical,CA:FALSE" \
        "keyUsage=critical,digitalSignature" \
        "extendedKeyUsage=serverAuth" \
        "subjectAltName=$san" > server.ext
    openssl x509 -req -sha256 -days "$SERVER_DAYS" -in server.csr -extfile server.ext \
        -CA ca.crt -CAkey ca.key -set_serial "0x$(openssl rand -hex 16)" -out server.crt
    rm -f server.csr server.ext
fi

# The CA key: root only. The server key: Traefik only. Certificates are public.
chown 0:0 ca.key && chmod 0400 ca.key
chown "$TRAEFIK_UID:$TRAEFIK_UID" server.key && chmod 0400 server.key
chmod 0444 ca.crt server.crt

cp ca.crt "$EXPORT/remitops-local-ca.crt"
chmod 0644 "$EXPORT/remitops-local-ca.crt"
echo "certs: CA certificate exported to infra/tls/export/remitops-local-ca.crt"
