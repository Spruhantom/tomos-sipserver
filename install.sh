#!/usr/bin/env bash
set -Eeuo pipefail

# Supports a normal checkout and the documented curl | sudo bash bootstrap.
if [[ -f "${BASH_SOURCE[0]}" ]]; then
  ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
  exec "$ROOT/installer/install.sh" "$@"
fi

REPO_ARCHIVE="https://github.com/Spruhantom/tomos-sipserver/archive/refs/heads/main.tar.gz"
TMP_DIR="$(mktemp -d)"
cleanup() { rm -rf -- "$TMP_DIR"; }
trap cleanup EXIT

command -v curl >/dev/null 2>&1 || { printf "[TomOS SIP] ERROR: curl is required.\n" >&2; exit 1; }
command -v tar >/dev/null 2>&1 || { printf "[TomOS SIP] ERROR: tar is required.\n" >&2; exit 1; }

printf "[TomOS SIP] Downloading TomOS SIP Server source...\n"
curl --fail --show-error --location --retry 3 "$REPO_ARCHIVE" | tar -xz -C "$TMP_DIR" --strip-components=1

[[ -x "$TMP_DIR/installer/install.sh" ]] || { printf "[TomOS SIP] ERROR: Repository archive is incomplete or invalid.\n" >&2; exit 1; }
"$TMP_DIR/install.sh" "$@"
