#!/bin/bash
set -euo pipefail

root="$(cd "$(dirname "$0")" && pwd)"
source "$root/scripts/signing-identity.sh"

fail() { echo "check.sh: $*" >&2; exit 1; }
usage() { echo "usage: check.sh [--release] [--requirement file] [binary] | --source-only [directory]" >&2; exit 2; }

check_source() {
    [[ -d "$1" ]] || fail "Swift source directory missing"
    local match
    if ! match="$(/usr/bin/find "$1" -type f -name '*.swift' -exec /usr/bin/perl -0777 -ne '
        if (/\.\s*(?:save|remove|commit|reset|refreshSourcesIfNecessary)\b/ ||
            /\b(?:save|remove|commit|reset|refreshSourcesIfNecessary)\s*\(/ ||
            /\brequestWriteOnlyAccess\w*\b/) { print "$ARGV\n"; }
    ' {} +)"; then
        fail "Swift source scan failed"
    fi
    [[ -z "$match" ]] || fail "forbidden EventKit call in Swift source: $match"
}

if [[ "${1:-}" == --source-only ]]; then
    [[ $# -le 2 ]] || usage
    check_source "${2:-$root/Sources}"
    echo "Swift source audit passed."
    exit 0
fi

release=0
if [[ "${1:-}" == --release ]]; then
    release=1
    shift
fi
requirement_file="$root/designated-requirement.txt"
if [[ "${1:-}" == --requirement ]]; then
    [[ $# -ge 2 ]] || usage
    requirement_file="$2"
    shift 2
fi
[[ $# -le 1 && "${1:-}" != -* ]] || usage
binary="${1:-$root/.build/release/macfiles-eventkit}"
[[ "$binary" == /* ]] || binary="$PWD/$binary"
[[ -f "$binary" ]] || fail "binary missing"
check_source "$root/Sources"

architectures="$(/usr/bin/lipo -archs "$binary")" || fail "cannot read Mach-O architectures"
[[ "$architectures" == "arm64" ]] || fail "expected exactly one arm64 slice"

work="$(/usr/bin/mktemp -d)"
trap '/bin/rm -rf "$work"' EXIT

architecture=arm64
slice="$binary"

/usr/bin/otool -v -s __TEXT __objc_methname "$slice" > "$work/selectors" ||
    fail "$architecture: cannot read Objective-C selectors"
/usr/bin/grep -Fq 'Contents of (__TEXT,__objc_methname) section' "$work/selectors" ||
    fail "$architecture: Objective-C selector section missing"
forbidden="$(/usr/bin/awk '
    $2 ~ /^(save(Reminder|Event|Calendar):|remove(Reminder|Event|Calendar):|commit:|reset$|refreshSourcesIfNecessary$|requestWriteOnlyAccess)/ {
        print $2
    }
' "$work/selectors")"
[[ -z "$forbidden" ]] || fail "$architecture: forbidden selector $forbidden"

/usr/bin/otool -P "$slice" | /usr/bin/sed '1,2d' > "$work/Info.plist" ||
    fail "$architecture: cannot read Info.plist"
for key in CFBundleIdentifier CFBundleName NSRemindersFullAccessUsageDescription \
    NSCalendarsFullAccessUsageDescription NSRemindersUsageDescription; do
    value="$(/usr/bin/plutil -extract "$key" raw -expect string -o - "$work/Info.plist" 2>/dev/null)" ||
        fail "$architecture: missing or invalid $key"
    [[ "$value" =~ [^[:space:]] ]] || fail "$architecture: empty $key"
    if [[ "$key" == CFBundleIdentifier && "$value" != "$signing_identifier" ]]; then
        fail "$architecture: unexpected bundle identifier"
    fi
done

[[ "$(/usr/bin/plutil -extract CFBundleName raw -o - "$work/Info.plist")" == "macfiles-eventkit" ]] || fail "$architecture: unexpected bundle name"
reminders_usage="macfiles reads your reminders to make copies you and your AI agents can search. It has no command that changes them."
calendar_usage="macfiles reads your calendar to make copies you and your AI agents can search. It has no command that changes it."
for key in NSRemindersFullAccessUsageDescription NSRemindersUsageDescription; do
    [[ "$(/usr/bin/plutil -extract "$key" raw -o - "$work/Info.plist")" == "$reminders_usage" ]] || fail "$architecture: unexpected $key"
done
[[ "$(/usr/bin/plutil -extract NSCalendarsFullAccessUsageDescription raw -o - "$work/Info.plist")" == "$calendar_usage" ]] || fail "$architecture: unexpected NSCalendarsFullAccessUsageDescription"

signature="$(/usr/bin/codesign -d --verbose=4 "$slice" 2>&1)" || fail "$architecture: cannot read signature"
flags="$(/usr/bin/sed -nE 's/^CodeDirectory .* flags=0x[[:xdigit:]]+\(([^)]*)\) .*/\1/p' <<< "$signature")"
[[ ",$flags," == *,runtime,* ]] || fail "$architecture: hardened runtime missing"

/usr/bin/codesign -d --xml --entitlements - "$slice" > "$work/entitlements" 2>/dev/null ||
    fail "$architecture: cannot read entitlements"
entitlements="$(/usr/bin/plutil -convert json -o - "$work/entitlements" 2>/dev/null)" ||
    fail "$architecture: missing or invalid entitlements"
[[ "$entitlements" == '{"com.apple.security.personal-information.calendars":true}' ]] ||
    fail "$architecture: expected exactly the calendars entitlement with value true"

/usr/bin/codesign --verify --strict --all-architectures "$binary" || fail "signature verification failed"

if (( release )); then
    [[ -s "$requirement_file" ]] || fail "release requires a committed designated requirement or --requirement file"
    /usr/bin/grep -Eq '^identifier "org\.macfiles\.eventkit" and certificate leaf = H"[a-fA-F0-9]{40}"$' "$requirement_file" || fail "invalid committed designated requirement"
    requirement="$(cat "$requirement_file")"
    [[ ",$flags," != *,adhoc,* ]] || fail "$architecture: ad-hoc signature cannot be released"
    designated="$(/usr/bin/codesign -d -r- "$slice" 2>&1)" ||
        fail "$architecture: cannot read designated requirement"
    actual="$(/usr/bin/sed -n 's/^designated => //p' <<< "$designated")"
    [[ "$actual" == "$requirement" ]] || fail "$architecture: incorrect designated requirement"
    /usr/bin/codesign --verify --strict -R="$requirement" "$slice" ||
        fail "$architecture: signature does not meet the release requirement"
fi

echo "Audit passed ($architectures)."
