#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."

# The planted selectors are inert Mach-O strings in synthetic binaries.
mkdir -p .build
work="$(mktemp -d .build/check-fixtures.XXXXXXXX)"
trap 'rm -rf "$work"' EXIT

compile() {
    local architecture="$1" selector="$2" plist="$3" output="$4"
    cat > "$work/fixture.c" <<C
__attribute__((used, section("__TEXT,__objc_methname,cstring_literals")))
static const char selector[] = "$selector";
int main(void) { return 0; }
C
    /usr/bin/xcrun clang -arch "$architecture" -mmacosx-version-min=14.0 "$work/fixture.c" \
        -Wl,-sectcreate,__TEXT,__info_plist,"$plist" -o "$output"
}

assemble() {
    local name="$1" arm="$2" intel="$3" entitlements="${4:-helper.entitlements}"
    /usr/bin/lipo -create "$arm" "$intel" -output "$work/$name"
    /usr/bin/codesign --force --sign - --identifier org.macfiles.eventkit \
        --options runtime --entitlements "$entitlements" "$work/$name" >/dev/null 2>&1
}

reject() {
    local label="$1" expected="$2" output
    shift 2
    if output="$(./check.sh "$@" 2>&1)"; then
        echo "$label unexpectedly passed" >&2
        exit 1
    fi
    if [[ "$output" != *"$expected"* ]]; then
        echo "$label failed for the wrong reason: $output" >&2
        exit 1
    fi
    printf '%s → %s\n' "$label" "$output"
}

sign() {
    /usr/bin/codesign --force --sign - --identifier org.macfiles.eventkit \
        --options runtime --entitlements "${2:-helper.entitlements}" "$1" >/dev/null 2>&1
}
compile arm64 calendarsForEntityType: Info.plist "$work/baseline"
sign "$work/baseline"
./check.sh "$work/baseline"
compile x86_64 calendarsForEntityType: Info.plist "$work/intel"
sign "$work/intel"
reject 'Intel slice' 'expected exactly one arm64 slice' "$work/intel"
assemble universal "$work/baseline" "$work/intel"
reject 'universal binary' 'expected exactly one arm64 slice' "$work/universal"
compile arm64 'saveEvent:span:commit:error:' Info.plist "$work/bad-selector"
sign "$work/bad-selector"
reject 'forbidden selector' 'arm64: forbidden selector saveEvent:span:commit:error:' "$work/bad-selector"
cp Info.plist "$work/incomplete.plist"
plutil -remove NSCalendarsFullAccessUsageDescription "$work/incomplete.plist"
compile arm64 calendarsForEntityType: "$work/incomplete.plist" "$work/missing-usage"
sign "$work/missing-usage"
reject 'missing usage string' 'arm64: missing or invalid NSCalendarsFullAccessUsageDescription' "$work/missing-usage"
cp Info.plist "$work/incorrect.plist"
plutil -replace NSRemindersUsageDescription -string 'incorrect explanation' "$work/incorrect.plist"
compile arm64 calendarsForEntityType: "$work/incorrect.plist" "$work/incorrect-usage"
sign "$work/incorrect-usage"
reject 'incorrect usage string' 'unexpected NSRemindersUsageDescription' "$work/incorrect-usage"
cp helper.entitlements "$work/extra.entitlements"
plutil -insert 'com\.apple\.security\.cs\.allow-jit' -bool YES "$work/extra.entitlements"
cp "$work/baseline" "$work/extra-entitlement"
sign "$work/extra-entitlement" "$work/extra.entitlements"
reject 'extra entitlement' 'expected exactly the calendars entitlement' "$work/extra-entitlement"
reject 'missing release requirement' 'release requires a committed designated requirement' --release --requirement "$work/absent-requirement.txt" "$work/baseline"
printf '%s\n' 'TODO placeholder' > "$work/requirement.txt"
reject 'placeholder release requirement' 'invalid committed designated requirement' --release --requirement "$work/requirement.txt" "$work/baseline"
printf 'identifier "org.macfiles.eventkit" and certificate leaf = H"%040d"\n' 0 > "$work/requirement.txt"
reject 'ad-hoc signature' 'ad-hoc signature cannot be released' --release --requirement "$work/requirement.txt" "$work/baseline"

mkdir "$work/Source"
printf '%s\n' 'func fixture() { store.refreshSourcesIfNecessary() }' > "$work/Source/Fixture.swift"
reject 'forbidden source call' 'forbidden EventKit call in Swift source' --source-only "$work/Source"
