#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"

if [[ $# != 0 ]]; then
    echo "usage: make-signing-key.sh" >&2
    exit 2
fi

source scripts/signing-identity.sh
fingerprints="$(signing_fingerprints)"
if [[ "$fingerprints" =~ ^[a-f0-9]{40}$ ]]; then
    echo "Keeping the existing $signing_name identity in the login keychain."
elif [[ -n "$fingerprints" ]]; then
    echo "Expected at most one $signing_name identity in the login keychain." >&2
    exit 1
else
    /usr/bin/swift -suppress-warnings scripts/SigningKey.swift "$signing_keychain"
    fingerprints="$(signing_fingerprints)"
    if [[ ! "$fingerprints" =~ ^[a-f0-9]{40}$ ]]; then
        echo "The login keychain did not return exactly one $signing_name identity." >&2
        exit 1
    fi
    echo "Created $signing_name in the login keychain."
fi
