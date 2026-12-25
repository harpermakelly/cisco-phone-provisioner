#!/bin/bash
# Builds and signs a package that the versions page can install: dist/phoneprov-VERSION.zip
#
# The first run makes your own signing key. Every install trusts the key it was first unpacked with,
# so keep that file, keep it private, and use the same one for later versions.
# RELEASE_KEY picks another place for it.
set -euo pipefail
ROOT=$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)
KEY=${RELEASE_KEY:-$HOME/.config/phoneprov/release-key.pem}
VERSION=$(sed -n 's/^VERSION = "\(.*\)"/\1/p' "$ROOT/app/__init__.py")
OUT=$(readlink -m "${1:-$ROOT/dist/phoneprov-$VERSION.zip}")
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT

if [ ! -e "$KEY" ]; then
    mkdir -p "$(dirname "$KEY")"
    (umask 077; openssl genpkey -algorithm ed25519 -out "$KEY")
    echo "Made a new signing key: $KEY. Keep it safe and private."
fi

mkdir -p "$T/phoneprov" "$(dirname "$OUT")"
cd "$ROOT"
for f in app tests tools older Dockerfile .dockerignore compose.yaml phoneprov.service README.md LICENSE CHANGES; do
    [ ! -e "$f" ] || cp -r "$f" "$T/phoneprov/"
done
cd "$T/phoneprov"
find . -name __pycache__ -prune -exec rm -r {} +
openssl pkey -in "$KEY" -pubout -outform DER | tail -c 32 | od -An -v -tx1 | tr -d ' \n' > release-key.pub
find . -type f -printf '%P\n' | LC_ALL=C sort | while read -r f; do
    echo "$(sha256sum "$f" | cut -d' ' -f1)  $f"
done > "$T/MANIFEST"
mv "$T/MANIFEST" MANIFEST
chmod 644 MANIFEST release-key.pub
openssl pkeyutl -sign -inkey "$KEY" -rawin -in MANIFEST -out MANIFEST.sig
rm -f "$OUT"
cd "$T"
python3 -m zipfile -c "$OUT" phoneprov
echo "$OUT"
