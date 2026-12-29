#!/usr/bin/env bash
# =============================================================================
# sign-release.sh — sign a packaged release zip and write its .sha256
# =============================================================================
# Usage:
#   scripts/sign-release.sh X.Y.Z
#   scripts/sign-release.sh --help
#
# Run it after scripts/package-release.sh. minisign asks for the signing key's
# password, so it needs a terminal, unless AERODROME_SIGNING_PASSWORD_CMD is
# set: a command that prints the password (a password manager's, say). It is
# handed to minisign on stdin, never shown or put on a command line. It signs the zip's RELEASE-MANIFEST (the
# version and the sha256 of every file), adds RELEASE-MANIFEST.minisig beside
# it, checks the result the way an install does, and only then replaces the
# zip and writes its .sha256. Any failure leaves the unsigned zip as it was,
# with no .sha256, so it can't be staged or published.
#
# The key: ~/.minisign/aerodrome.key, or the file named by
# AERODROME_SIGNING_KEY (the spare). Its public half must be in PUBLIC_KEYS in
# release_signature.py.
#
# First time only, one for each key:
#   minisign -G -p aerodrome.pub -s ~/.minisign/aerodrome.key
# Keep a copy of both secret keys away from this machine: an install that only
# accepts signed releases can't be updated without one of them.
# =============================================================================
set -euo pipefail

SCRIPT_FILE="$(readlink -f "$0" 2>/dev/null || echo "$0")"
SCRIPT_DIR="$(cd "$(dirname "$SCRIPT_FILE")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
PACKAGES_DIR="$(cd "$PROJECT_DIR/.." && pwd)/aerodrome-packages"

GREEN='\033[32m\033[1m'; RED='\033[31m\033[1m'; RESET='\033[0m'
ok()   { echo -e "  ${GREEN}✓${RESET} $1"; }
fail() { echo -e "  ${RED}✗${RESET} $1"; exit 1; }

case "${1:-}" in
    -h|--help)
        awk 'NR > 4 && /^# =====/ {exit}
             NR > 4 {sub(/^# ?/, ""); print}' "$SCRIPT_FILE"
        exit 0
        ;;
esac
[ $# -eq 1 ] || fail "Usage: scripts/sign-release.sh X.Y.Z"
VER="$1"
[[ "$VER" =~ ^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]] \
    || fail "First arg must be X.Y.Z (got '${VER}')"

NAME="aerodrome-v${VER}"
ZIP="${PACKAGES_DIR}/${NAME}.zip"
KEY="${AERODROME_SIGNING_KEY:-$HOME/.minisign/aerodrome.key}"

command -v minisign >/dev/null 2>&1 || fail "minisign isn't installed (sudo apt install minisign)"
[ -f "$ZIP" ] || fail "No $ZIP — run bash scripts/package-release.sh first"
[ ! -e "$ZIP.sha256" ] || fail "$NAME.zip.sha256 exists: this zip was already signed. If the box hasn't applied it, rm both and re-package; if it has, leave it."
[ -f "$KEY" ] || fail "No signing key at $KEY (--help says how to make one)"

# Beside the zip, so the final mv is a rename.
TMPD="$(mktemp -d "${PACKAGES_DIR}/.sign.XXXXXX")"
trap 'rm -rf "$TMPD"' EXIT

unzip -q "$ZIP" -d "$TMPD/tree" || fail "cannot unpack $ZIP"
TREE="$TMPD/tree/$NAME"
[ -f "$TREE/RELEASE-MANIFEST" ] || fail "$NAME.zip has no RELEASE-MANIFEST — rm it and re-package"
[ ! -e "$TREE/RELEASE-MANIFEST.minisig" ] || fail "$NAME.zip already holds a signature — rm it and re-package"

echo "Signing $NAME.zip..."
sign=(minisign -S -s "$KEY" -m "$TREE/RELEASE-MANIFEST" -x "$TREE/RELEASE-MANIFEST.minisig"
      -c "Aerodrome release signature" -t "Aerodrome v${VER}")
if [ -n "${AERODROME_SIGNING_PASSWORD_CMD:-}" ]; then
    PASSWORD="$(bash -c "$AERODROME_SIGNING_PASSWORD_CMD")" && [ -n "$PASSWORD" ] \
        || fail "AERODROME_SIGNING_PASSWORD_CMD gave no password — nothing changed"
    printf '%s\n' "$PASSWORD" | "${sign[@]}" \
        || fail "minisign did not sign it (is the password right?) — nothing changed"
    unset PASSWORD
else
    "${sign[@]}" || fail "minisign did not sign it — nothing changed"
fi

cp "$ZIP" "$TMPD/$NAME.zip"
( cd "$TMPD/tree" && zip -q "$TMPD/$NAME.zip" "$NAME/RELEASE-MANIFEST.minisig" ) \
    || fail "could not add the signature to the zip — nothing changed"

# What an install will do: unpack it and check every file.
mkdir "$TMPD/check"
unzip -q "$TMPD/$NAME.zip" -d "$TMPD/check" || fail "the signed zip doesn't unpack — nothing changed"
python3 -I "$PROJECT_DIR/release_signature.py" verify "$TMPD/check/$NAME" \
    || fail "an install wouldn't accept this signature (above) — is this key's public half in PUBLIC_KEYS (release_signature.py)? Nothing changed"
ok "Checked the way an install checks it"

chmod --reference="$ZIP" "$TMPD/$NAME.zip"
mv "$TMPD/$NAME.zip" "$ZIP"
( cd "$PACKAGES_DIR" && sha256sum "$NAME.zip" > "$NAME.zip.sha256" )
ok "$NAME.zip is signed"
ok "$NAME.zip.sha256 written"
echo ""
echo "Next: bash scripts/package-release.sh --verify, then stage."
