#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
source scripts/signing-identity.sh

usage() { echo "usage: install.sh [--ad-hoc]" >&2; exit 2; }
[[ $# -le 1 ]] || usage
audit=(--release)
case "${1:-}" in
    --ad-hoc)
        audit=()
        signing=(--sign -)
        ;;
    "")
        identity="$(signing_fingerprints)"
        if [[ ! "$identity" =~ ^[a-f0-9]{40}$ ]]; then
            echo "Expected one $signing_name identity. Run ./make-signing-key.sh first." >&2
            exit 1
        fi
        signing=(--sign "$identity" --keychain "$signing_keychain"
                 --requirements "=designated => $(signing_requirement "$identity")")
        ;;
    *) usage ;;
esac

/usr/bin/swift build -c release --arch arm64
products="$(/usr/bin/swift build -c release --arch arm64 --show-bin-path)"
destination="$HOME/.local/bin"
/bin/mkdir -p "$destination"
target="$destination/macfiles-eventkit"
if [[ -d "$target" && ! -L "$target" ]]; then
    echo "Installation target is a directory: $target" >&2
    exit 1
fi
stage="$(/usr/bin/mktemp -d "$destination/.macfiles-eventkit.XXXXXXXX")"
trap '/bin/rm -rf "$stage"' EXIT
staged_binary="$stage/macfiles-eventkit"
/usr/bin/install -m 0755 "$products/macfiles-eventkit" "$staged_binary"
/usr/bin/codesign --force "${signing[@]}" --identifier "$signing_identifier" --options runtime \
    --entitlements helper.entitlements "$staged_binary"
./check.sh ${audit[@]+"${audit[@]}"} "$staged_binary"
/bin/mv -fh "$staged_binary" "$target"
echo "Installed $target."
if [[ "${1:-}" == --ad-hoc ]]; then
    echo "Ad-hoc signature: macOS will ask for access again after a rebuild."
fi
