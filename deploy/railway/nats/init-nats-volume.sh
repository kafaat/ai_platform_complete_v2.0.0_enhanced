#!/bin/sh
# Explicit operator PKI issuance + ownership handoff for a NEW EMPTY NATS volume.
# NOT development auto-generation: the production gate (scripts/tls/ensure_service_tls.sh with
# SAHOOL_ENV=production) validates the result, and it is the same gate the broker re-runs at every start.
#
# Required environment (no defaults — every scope guard is explicit):
#   NATS_INIT_MODE               issue-fresh-pki | validate        (validate never writes anything)
#   NATS_INIT_EXPECT_PROJECT_ID  must equal RAILWAY_PROJECT_ID
#   NATS_INIT_EXPECT_ENV_ID      must equal RAILWAY_ENVIRONMENT_ID
#   NATS_INIT_EXPECT_SERVICE     must equal RAILWAY_SERVICE_NAME of THIS init job (pins which service runs it)
#   NATS_INIT_EXPECT_FQDN        the BROKER's private FQDN, <broker service>.railway.internal — the certificate
#                                SAN. It is operator-stated (this job has its own RAILWAY_PRIVATE_DOMAIN); the
#                                broker re-checks the SAN against its real RAILWAY_PRIVATE_DOMAIN at every start.
#   SAHOOL_ENV=production
# Optional: NATS_DATA_DIR (default /data), NATS_INIT_REQUIRE_MOUNT (default 1; 0 only for local tests).
#
# issue-fresh-pki: /data must hold nothing but lost+found (Railway's own directory). Generates a fresh CA
# and a CA-issued server leaf (SAN = DNS:<private FQDN> only, EKU serverAuth, EC P-256). The CA private key
# exists only in a temporary directory and is destroyed on exit — renewal means a deliberate CA rotation.
# Persisted: server/server.pem, server/server-key.pem (0600), ca/ca.pem, ca/<hash>.0. Never printed or
# committed: private keys. Printed: PUBLIC CA PEM + fingerprint + hash (clients pin these).
# A complete, valid, same-FQDN volume => validation only. Partial / unexpected content / mismatch => fail
# and replace nothing.
#
# Root-write containment: this job runs as root, so before ANY gate run or write it proves the volume
# structurally: no symlink anywhere on the volume, only the expected names, real directories / regular
# files with link count 1, every expected node owned 10001:10001 with the expected mode, and the single
# public hash entry named exactly the OpenSSL subject hash of ca.pem with identical bytes. Only then is the
# UNCHANGED source verifier (scripts/tls/ensure_service_tls.sh) run, and it runs on a private COPY of the
# TLS files in a temporary tree, never on the volume: the verifier may rewrite the public CA hash index
# (rm/cp/chmod), and that must never happen as root on volume-controlled paths. Existing volumes are
# therefore validated strictly read-only. The broker (uid 10001) later runs the same verifier on the real
# volume, where it may refresh only the public ca/<hash>.0 index.
set -eu

DATA_DIR="${NATS_DATA_DIR:-/data}"
TLS_DIR="$DATA_DIR/nats/tls"
SRV_DIR="$TLS_DIR/server"
CA_DIR="$TLS_DIR/ca"
OWNER=10001:10001
MODE="${NATS_INIT_MODE:-}"
FQDN="${NATS_INIT_EXPECT_FQDN:-}"
GATE=${NATS_INIT_GATE_SCRIPT:-/opt/init/ensure_service_tls.sh}
CA_DAYS=1095
LEAF_DAYS=730
WORK=""

die() {
    printf 'FATAL[nats-init] %s: %s\n' "$1" "$2" >&2
    exit 1
}
cleanup() {
    [ -n "$WORK" ] && [ -d "$WORK" ] && rm -rf "$WORK"
    return 0
}
trap cleanup EXIT INT TERM

case "$MODE" in
    issue-fresh-pki | validate) ;;
    *) die INIT_MODE_REQUIRED "NATS_INIT_MODE must be issue-fresh-pki or validate (got '$MODE')" ;;
esac
[ "${SAHOOL_ENV:-}" = production ] || die INIT_ENV_NOT_PRODUCTION "SAHOOL_ENV must be exactly 'production'"

guard() { # name actual expected
    [ -n "$3" ] || die INIT_GUARD_UNSET "NATS_INIT_EXPECT_* for $1 is not set"
    [ "$2" = "$3" ] || die INIT_SCOPE_MISMATCH "$1 does not match the expected scope — refusing"
}
guard project "${RAILWAY_PROJECT_ID:-}" "${NATS_INIT_EXPECT_PROJECT_ID:-}"
guard environment "${RAILWAY_ENVIRONMENT_ID:-}" "${NATS_INIT_EXPECT_ENV_ID:-}"
guard service "${RAILWAY_SERVICE_NAME:-}" "${NATS_INIT_EXPECT_SERVICE:-}"
[ -n "$FQDN" ] || die INIT_GUARD_UNSET "NATS_INIT_EXPECT_FQDN (the broker private FQDN) is not set"
case "$FQDN" in
    '' | *[!a-z0-9.-]* | .* | *..*) die INIT_FQDN_INVALID "private FQDN is not a lowercase DNS name" ;;
    ?*.railway.internal) ;;
    *) die INIT_FQDN_INVALID "private FQDN must end in .railway.internal" ;;
esac
[ "$(id -u)" = 0 ] || die INIT_NOT_ROOT "ownership handoff needs root; this job is root-only by design"
command -v openssl >/dev/null 2>&1 || die INIT_TOOLING "openssl missing"
[ -d "$DATA_DIR" ] || die INIT_VOLUME_MISSING "$DATA_DIR is not a directory"
if [ "${NATS_INIT_REQUIRE_MOUNT:-1}" = 1 ]; then
    awk -v m="$DATA_DIR" '$2 == m { found = 1 } END { exit !found }' /proc/mounts ||
        die INIT_NOT_A_MOUNT "$DATA_DIR is not a mount point — the volume is not attached; refusing to write to the container filesystem"
fi

mk_work() {
    [ -n "$WORK" ] && return 0
    for base in /dev/shm /tmp; do
        [ -d "$base" ] && [ -w "$base" ] && WORK=$(mktemp -d "$base/nats-pki.XXXXXX") && break
    done
    [ -n "$WORK" ] || die INIT_NO_TMP "no writable temporary directory"
    chmod 700 "$WORK"
}

# Run the unchanged production verifier on the TLS tree $1 (server/ and ca/ beneath it).
run_gate_on() {
    env SAHOOL_ENV=production TLS_CODE=NATS TLS_SERVICE_HOST="$FQDN" TLS_DIR="$1" \
        /bin/sh "$GATE" >/dev/null || die INIT_TLS_GATE_FAILED "production TLS gate rejected the TLS material (its FATAL line is above)"
}
# Validate the volume's TLS files by verifying a private copy (volume stays strictly read-only).
run_gate_on_copy() {
    mk_work
    rm -rf "$WORK/gate"
    mkdir -p "$WORK/gate/server" "$WORK/gate/ca"
    cp "$SRV_DIR/server.pem" "$SRV_DIR/server-key.pem" "$WORK/gate/server/"
    cp "$CA_DIR/ca.pem" "$CA_DIR/$1.0" "$WORK/gate/ca/"
    run_gate_on "$WORK/gate"
}

unsafe() { die INIT_UNSAFE_VOLUME "$1 — nothing written, verifier not run"; }

# Exactly what a complete initialised volume may contain (besides lost+found and the JetStream store).
expected_entry() {
    case "$1" in
        jetstream | nats | nats/tls | nats/tls/server | nats/tls/ca | nats/tls/server/server.pem | nats/tls/server/server-key.pem | nats/tls/ca/ca.pem) return 0 ;;
        nats/tls/ca/????????.0) return 0 ;;
    esac
    return 1
}
list_entries() {
    (cd "$DATA_DIR" && find . -mindepth 1 -not -path './lost+found' -not -path './lost+found/*' | sed 's|^\./||')
}

# $1 relative path, $2 d|f, $3 mode. Real node (never a link), owner 10001:10001, exact mode, files nlink 1.
check_node() {
    cn_p="$DATA_DIR/$1"
    [ ! -L "$cn_p" ] || unsafe "$1 is a symlink"
    cn_t=$(stat -c '%F' "$cn_p" 2>/dev/null) || unsafe "$1 cannot be inspected"
    case "$2:$cn_t" in
        d:directory | f:"regular file") ;;
        *) unsafe "$1 has type '$cn_t', expected $2" ;;
    esac
    [ "$(stat -c '%u:%g' "$cn_p")" = "$OWNER" ] || unsafe "$1 is not owned by $OWNER"
    [ "$(stat -c '%a' "$cn_p")" = "$3" ] || unsafe "$1 mode is $(stat -c '%a' "$cn_p"), expected $3"
    if [ "$2" = f ]; then [ "$(stat -c '%h' "$cn_p")" = 1 ] || unsafe "$1 has extra hard links"; fi
}

# Full structural proof on a NON-EMPTY volume. Order: links, unexpected names, completeness, types/owners/modes.
verify_structure() {
    [ ! -L "$DATA_DIR" ] || unsafe "$DATA_DIR itself is a symlink"
    [ ! -L "$DATA_DIR/lost+found" ] || unsafe "lost+found is a symlink"
    links=$(find "$DATA_DIR" -mindepth 1 -not -path "$DATA_DIR/lost+found/*" -type l | head -3 | tr '\n' ' ')
    [ -z "$links" ] || unsafe "symlink(s) on the volume: $links"
    bad=$(list_entries | while IFS= read -r entry; do
        case "$entry" in jetstream/*) continue ;; esac
        expected_entry "$entry" || printf '%s\n' "$entry"
    done)
    [ -z "$bad" ] || die INIT_VOLUME_NOT_CLEAN "unexpected content on the volume (first entries: $(printf '%s' "$bad" | head -3 | tr '\n' ' ')) — nothing replaced"
    nhash=$(ls "$CA_DIR" 2>/dev/null | grep -c '^........\.0$' || true)
    # presence only (type, owner and mode are proven by check_node below, so a wrong-type node is UNSAFE, not "partial")
    present() { [ -e "$1" ] || [ -L "$1" ]; }
    present "$SRV_DIR/server.pem" && present "$SRV_DIR/server-key.pem" && present "$CA_DIR/ca.pem" && [ "$nhash" = 1 ] && present "$DATA_DIR/jetstream" ||
        die INIT_PARTIAL "volume is non-empty but TLS material is incomplete — nothing replaced; reconcile manually"
    [ "$(stat -c '%F' "$DATA_DIR")" = directory ] && [ "$(stat -c '%u:%g' "$DATA_DIR")" = "$OWNER" ] && [ "$(stat -c '%a' "$DATA_DIR")" = 750 ] ||
        unsafe "$DATA_DIR is not a directory owned by $OWNER with mode 750"
    for d in jetstream nats nats/tls nats/tls/server nats/tls/ca; do check_node "$d" d 750; done
    check_node nats/tls/server/server-key.pem f 600
    check_node nats/tls/server/server.pem f 644
    check_node nats/tls/ca/ca.pem f 644
    ca_hash=$(openssl x509 -in "$CA_DIR/ca.pem" -noout -hash 2>/dev/null) || unsafe "ca.pem is not a readable certificate"
    case "$ca_hash" in ????????) ;; *) unsafe "ca.pem hash is malformed" ;; esac
    [ -f "$CA_DIR/$ca_hash.0" ] || unsafe "the CA hash entry is not named $ca_hash.0"
    check_node "nats/tls/ca/$ca_hash.0" f 644
    cmp -s "$CA_DIR/ca.pem" "$CA_DIR/$ca_hash.0" || unsafe "ca/$ca_hash.0 differs from ca.pem"
    VERIFIED_HASH="$ca_hash"
}

public_report() {
    ca="$CA_DIR/ca.pem"
    fp=$(openssl x509 -in "$ca" -noout -fingerprint -sha256 | sed 's/^.*=//')
    hash=$(openssl x509 -in "$ca" -noout -hash)
    subj=$(openssl x509 -in "$ca" -noout -subject -nameopt RFC2253 | sed 's/^subject=//')
    nb=$(openssl x509 -in "$SRV_DIR/server.pem" -noout -enddate | sed 's/^notAfter=//')
    printf '{"event":"nats-init","mode":"%s","result":"ok","private_fqdn":"%s","ca_sha256":"%s","ca_subject_hash":"%s","ca_subject":"%s","leaf_not_after":"%s","owner":"%s"}\n' \
        "$1" "$FQDN" "$fp" "$hash" "$subj" "$nb" "$OWNER"
    echo "-----PUBLIC CA PEM (not a secret; clients pin this)-----"
    cat "$ca"
    echo "-----END PUBLIC CA PEM-----"
}

[ ! -L "$DATA_DIR" ] || unsafe "$DATA_DIR itself is a symlink"
entries=$(cd "$DATA_DIR" && find . -mindepth 1 -maxdepth 1 -not -name lost+found | wc -l | tr -d ' ')

if [ "$entries" != 0 ]; then
    verify_structure
    run_gate_on_copy "$VERIFIED_HASH"
    public_report validated-existing
    exit 0
fi

[ "$MODE" = issue-fresh-pki ] || die INIT_VOLUME_EMPTY "mode validate on an empty volume: nothing to validate (use issue-fresh-pki once)"

# ── fresh issuance on a proven-empty volume ──
mk_work
umask 077
SHORT=${FQDN%%.*}
cat >"$WORK/ca.cnf" <<CNF
[req]
distinguished_name = dn
prompt = no
x509_extensions = v3
[dn]
O = SAHOOL-RAILWAY-NATS
CN = SAHOOL Railway NATS CA $SHORT
[v3]
basicConstraints = critical,CA:TRUE,pathlen:0
keyUsage = critical,keyCertSign,cRLSign
subjectKeyIdentifier = hash
CNF
cat >"$WORK/leaf.cnf" <<CNF
[req]
distinguished_name = dn
prompt = no
[dn]
O = SAHOOL-RAILWAY-NATS
CN = $FQDN
[v3]
subjectAltName = DNS:$FQDN
basicConstraints = critical,CA:FALSE
keyUsage = critical,digitalSignature
extendedKeyUsage = serverAuth
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid
CNF
{
    openssl req -x509 -config "$WORK/ca.cnf" -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes \
        -days "$CA_DAYS" -keyout "$WORK/ca-key.pem" -out "$WORK/ca.pem" &&
        openssl req -new -config "$WORK/leaf.cnf" -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes \
            -keyout "$WORK/server-key.pem" -out "$WORK/server.csr" &&
        openssl x509 -req -in "$WORK/server.csr" -CA "$WORK/ca.pem" -CAkey "$WORK/ca-key.pem" \
            -set_serial "0x$(openssl rand -hex 16)" -days "$LEAF_DAYS" -extfile "$WORK/leaf.cnf" \
            -extensions v3 -out "$WORK/server.pem"
} >"$WORK/openssl.log" 2>&1 || die INIT_ISSUANCE_FAILED "openssl failed (details withheld: log lives in the discarded temp dir)"
# The CA key is gone before anything touches the volume.
rm -f "$WORK/ca-key.pem" "$WORK/server.csr"
HASH=$(openssl x509 -in "$WORK/ca.pem" -noout -hash)
# Verify the new material with the unchanged verifier BEFORE anything is written to the volume.
mkdir -p "$WORK/fresh/server" "$WORK/fresh/ca"
cp "$WORK/server-key.pem" "$WORK/server.pem" "$WORK/fresh/server/"
cp "$WORK/ca.pem" "$WORK/fresh/ca/ca.pem"
cp "$WORK/ca.pem" "$WORK/fresh/ca/$HASH.0"
run_gate_on "$WORK/fresh"

mkdir -p "$DATA_DIR/jetstream" "$SRV_DIR" "$CA_DIR"
cp "$WORK/server-key.pem" "$SRV_DIR/server-key.pem"
cp "$WORK/server.pem" "$SRV_DIR/server.pem"
cp "$WORK/ca.pem" "$CA_DIR/ca.pem"
cp "$WORK/ca.pem" "$CA_DIR/$HASH.0"
chmod 0600 "$SRV_DIR/server-key.pem"
chmod 0644 "$SRV_DIR/server.pem" "$CA_DIR/ca.pem" "$CA_DIR/$HASH.0"
chmod 0750 "$DATA_DIR" "$DATA_DIR/jetstream" "$DATA_DIR/nats" "$TLS_DIR" "$SRV_DIR" "$CA_DIR"
chown "$OWNER" "$DATA_DIR" "$DATA_DIR/jetstream" "$DATA_DIR/nats" "$TLS_DIR" "$SRV_DIR" "$CA_DIR" \
    "$SRV_DIR/server-key.pem" "$SRV_DIR/server.pem" "$CA_DIR/ca.pem" "$CA_DIR/$HASH.0"
# The written volume must pass the same structural proof and verification as any later validate run.
verify_structure
[ "$VERIFIED_HASH" = "$HASH" ] || unsafe "written CA hash entry does not match"
run_gate_on_copy "$HASH"
public_report issued-fresh
