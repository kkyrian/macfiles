# Shared by the installer and the release audit.
signing_name="MacFiles Release"
signing_keychain="$HOME/Library/Keychains/login.keychain-db"
signing_identifier="org.macfiles.eventkit"

signing_fingerprints() {
    /usr/bin/security find-identity -p codesigning "$signing_keychain" |
        /usr/bin/awk -v name="\"$signing_name\"" '
            $1 ~ /^[0-9]+\)$/ && index($0, " " name) != 0 && length($2) == 40 {
                print tolower($2)
            }
        '
}

signing_requirement() {
    printf 'identifier "%s" and certificate leaf = H"%s"' "$signing_identifier" "$1"
}
