#!/bin/sh
# Print the SHA-1 fingerprint of a stable, self-signed macOS code-signing
# identity for local DecisionsAI.app and decisionsai-sidecar builds, creating
# it on first use in its own dedicated keychain.
#
# Why: ad-hoc signing (`codesign --sign -`) changes CDHash on every rebuild,
# causing macOS TCC to quietly drop Screen Recording, Accessibility, Input
# Monitoring, and Microphone grants even while System Settings still shows the
# switches turned on. Signing with a fixed local certificate anchors the
# designated requirement to `identifier + certificate` so grants survive rebuilds.
#
# Adapted from Freefall's local-identity.sh (MIT). Lives in its own keychain
# (never login.keychain) with a 0600 password file under Application Support.
# Remove with:
#   security delete-keychain ~/Library/Keychains/decisionsai-signing.keychain-db
#   rm "$HOME/Library/Application Support/DecisionsAI/signing-keychain.pass"
set -eu

NAME="${DECISIONSAI_LOCAL_SIGN_NAME:-DecisionsAI Local Signing}"
KC="${DECISIONSAI_LOCAL_SIGN_KEYCHAIN:-$HOME/Library/Keychains/decisionsai-signing.keychain-db}"
SUPPORT="${DECISIONSAI_STATE_DIR:-$HOME/Library/Application Support/DecisionsAI}"
PASSFILE="$SUPPORT/signing-keychain.pass"

identity() {
  security find-certificate -c "$NAME" -Z "$KC" 2>/dev/null | awk '/SHA-1/{print $3; exit}'
}

if [ -f "$KC" ] && [ -f "$PASSFILE" ]; then
  security unlock-keychain -p "$(cat "$PASSFILE")" "$KC"
  id="$(identity)"
  if [ -n "$id" ]; then
    echo "$id"
    exit 0
  fi
fi

if [ -f "$KC" ]; then
  echo "error: $KC exists without its password file or certificate; delete it to recreate" >&2
  exit 1
fi

command -v openssl >/dev/null 2>&1 || {
  echo "error: openssl is required to generate the local signing certificate" >&2
  exit 1
}

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

cat > "$WORK/cs.cnf" <<EOF
[req]
distinguished_name=dn
x509_extensions=ext
prompt=no
[dn]
CN=$NAME
[ext]
basicConstraints=critical,CA:false
keyUsage=critical,digitalSignature
extendedKeyUsage=critical,codeSigning
EOF

openssl req -x509 -newkey rsa:2048 -nodes -days 3650 -config "$WORK/cs.cnf" \
  -keyout "$WORK/key.pem" -out "$WORK/cert.pem" 2>/dev/null

P12PASS="$(openssl rand -hex 16)"
openssl pkcs12 -export -legacy -inkey "$WORK/key.pem" -in "$WORK/cert.pem" -name "$NAME" \
    -out "$WORK/id.p12" -passout "pass:$P12PASS" 2>/dev/null \
  || openssl pkcs12 -export -inkey "$WORK/key.pem" -in "$WORK/cert.pem" -name "$NAME" \
    -out "$WORK/id.p12" -passout "pass:$P12PASS"

mkdir -p "$SUPPORT"
( umask 077; openssl rand -hex 24 > "$PASSFILE" )
KCPASS="$(cat "$PASSFILE")"

security create-keychain -p "$KCPASS" "$KC"
security set-keychain-settings "$KC"
security unlock-keychain -p "$KCPASS" "$KC"
security import "$WORK/id.p12" -k "$KC" -P "$P12PASS" -T /usr/bin/codesign >/dev/null
security set-key-partition-list -S apple-tool:,apple: -s -k "$KCPASS" "$KC" >/dev/null

echo "    created local signing identity \"$NAME\" in $KC" >&2
identity
