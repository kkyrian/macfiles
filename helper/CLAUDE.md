# EventKit helper

Keep the command set read-only. Only the explicit `request reminders` and `request calendar`
commands may ask for full access, and only when authorization is undetermined. Never invoke
EventKit save, remove, commit, reset, sync, or write-only authorization APIs.

Read [SYSTEM.md](../_docs/SYSTEM.md) before changing the helper protocol, projection or signing.
Preserve protocol 1, the single JSON object on stdout, and fixed error strings. Validate selections
before fetching content. Reserve EventKit's nil scope for explicit `--all`. Check returned
container IDs before projecting item content. Use synthetic values and a fake store in tests.

Run `swift build`, `swift test`, and `./Tests/check-fixtures.sh` here before handing off a change.
The package deploys to macOS 14. Runtime verification so far is on macOS 27.

`./make-signing-key.sh` creates or keeps the MacFiles Release identity in the login keychain.
Keep its private key there. `./install.sh` builds for arm64, signs with hardened runtime and
exactly the calendars entitlement, audits, then atomically installs `~/.local/bin/macfiles-eventkit`.
`./install.sh --ad-hoc` builds for local use without the release identity. Run
`./check.sh --release <binary>` on release candidates. It uses the committed designated requirement
when present, otherwise the local release identity. Local audits do not prove privacy-grant
continuity or Gatekeeper acceptance.
