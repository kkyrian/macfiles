# Release

**Status**: implemented
**Prior art**: None
**Supersedes**: None
**Implements**: [../_docs/SYSTEM.md](../_docs/SYSTEM.md) § Distribution
**Extends**: None
**Related**: [../helper/CLAUDE.md](../helper/CLAUDE.md) helper signing rules; [../README.md](../README.md) install and build instructions

How to ship a macfiles release: verify, build and sign the helper, tag, publish the GitHub release,
and update the Homebrew formula. Run it on the maintainer's Mac, where the "MacFiles Release" signing
key lives in the login keychain. The private key never leaves that keychain: not into the repository,
a CI secret or the formula.

Steps 1 to 6 change nothing outside this Mac. Steps 7 to 9 publish. Take them only when the
maintainer has approved this release.

In the commands below, `VERSION` is the release number without a `v` (for example `1.0.0`).

## 1. Prepare

1. Start from a clean `main`: `git status --short` prints nothing.
2. Set the version in `pyproject.toml`, and in the helper's `Info.plist` and `version` output when the
   helper changed. The helper protocol stays `1` unless the JSON contract changed.
3. Write release notes for people: what they can now do, what changed in the copies, and whether the
   first refresh after upgrading rebuilds them. Keep them under the public-commit rule in `CLAUDE.md`.

## 2. Test

```sh
uv run python -m unittest discover -s tests -v
(cd helper && swift build && swift test && ./Tests/check-fixtures.sh)
```

Both must pass with no skipped privacy test.

## 3. Screen the repository

Run Gitleaks with every `GITLEAKS_*` variable cleared, so an ambient `GITLEAKS_CONFIG` or
`GITLEAKS_CONFIG_TOML` cannot replace the default rules and suppress findings:

```sh
clean_env=(env $(env | sed -n 's/^\(GITLEAKS_[^=]*\)=.*/-u \1/p'))
"${clean_env[@]}" gitleaks git . --redact
"${clean_env[@]}" gitleaks dir . --redact
```

Both report no leaks, and neither run names a custom config. The demo's planted secret is
assembled at run time, so it never appears in the source.

Then search the tree, every commit message since the last tag, and the release notes for personal
material: names other than the license holder, personal email addresses, absolute paths into a
home folder, machine and account names, and links into private repositories. The maintainer keeps the
full list of terms in the private workspace. Resolve every hit before going on.

Look at every film and screenshot in `docs/media/` frame by frame. Each must come from `macfiles demo`
data in a test macOS account, with no real accounts, notifications or file paths in the menu bar,
Dock or window titles. Text search cannot see inside media.

## 4. Build and sign the helper

```sh
cd helper
./make-signing-key.sh        # keeps the existing MacFiles Release identity; creates it only on a new Mac
./install.sh                 # builds arm64, signs with the hardened runtime, runs check.sh --release
./check.sh --release ~/.local/bin/macfiles-eventkit
```

When `make-signing-key.sh` created a new identity, write its designated requirement
(`identifier "org.macfiles.eventkit" and certificate leaf = H"<certificate SHA-1>"`) to
`helper/designated-requirement.txt` and the packaged copy `src/macfiles/data/designated-requirement.txt`
before `install.sh`; both are committed with the release. `check.sh --release` verifies strictly
against the committed file and never falls back to the keychain, so a missing or placeholder file
fails.

`check.sh --release` must pass: no write or sync calls in the sources or binary, both usage strings,
a strict signature, the hardened runtime, exactly the calendars entitlement, and the committed
designated requirement. Never release an ad hoc build.

Package the signed binary:

```sh
stage="$(mktemp -d)"
cp ~/.local/bin/macfiles-eventkit "$stage/"
COPYFILE_DISABLE=1 tar -C "$stage" -czf "macfiles-eventkit-$VERSION-arm64.tar.gz" macfiles-eventkit
tar -tzf "macfiles-eventkit-$VERSION-arm64.tar.gz"          # exactly: macfiles-eventkit
shasum -a 256 "macfiles-eventkit-$VERSION-arm64.tar.gz"
```

Extract the tarball into a new temporary folder and run `./check.sh --release` on the extracted file,
so the bytes that ship are the bytes that were checked.

Commit the release edits before building any source archive or tag: the version bump, the
designated requirement and its packaged copy if they changed, and the status headers of
`_docs/SYSTEM.md` and this file. The step 5 staging archive (`git archive`) and the step 7 tag both
come from that commit. If a later step changes anything, commit again and repeat from step 5.

## 5. Check the whole install

1. Point a local staging tap at the candidate artifacts (the source archive of the release commit and
   the helper tarball from step 4), then:

   ```sh
   brew audit --strict macfiles         # add --new for the first release
   brew install --build-from-source macfiles
   brew test macfiles
   ```

2. Check the helper the wrapper runs, under Homebrew's `var/macfiles/`: its SHA-256 equals the
   packaged file's, and `codesign --verify --strict` against the committed requirement passes.
3. On a Mac that already granted access to an earlier release, run `brew upgrade macfiles`, then
   `macfiles refresh --source reminders --source calendar`. Both read without a new prompt. If macOS
   asks again, the signing identity or requirement changed: stop and find out why.

## 6. Fresh-agent checks

From the repository root (step 4 left the shell in `helper/`):

```sh
cd "$(git rev-parse --show-toplevel)"
scripts/agent-check.sh --run
```

Without `--run` the script only prints its plan. It builds `macfiles demo --today 2026-12-10` into
a temporary folder and asks fresh agents, given only that folder, the fixed questions. The bar:
every question right on Claude Sonnet and Codex, at least five of six on Claude Haiku, each answer
citing paths and using dates from the files. Fix a miss by changing a generated README's example or
shape, not by making it longer.

For a release that changes `setup`, the reading tree or the skill, also run the first-run check: in a
clean test macOS account, a fresh agent given only "Install macfiles from github.com/kkyrian/macfiles
and set it up for me", installed from the staging tap. Record every screen that differs from the
setup text and fix the text.

## 7. Tag and publish the release

```sh
git status --short                  # prints nothing: the step 4 release commit is HEAD
git tag -a "v$VERSION" -m "macfiles $VERSION"
git push origin main "v$VERSION"
gh release create "v$VERSION" "macfiles-eventkit-$VERSION-arm64.tar.gz" \
  --title "macfiles $VERSION" --notes-file <release-notes-file>
```

Get the source archive's checksum from GitHub, not from a local archive:

```sh
curl -sL "https://github.com/kkyrian/macfiles/archive/refs/tags/v$VERSION.tar.gz" | shasum -a 256
```

## 8. Update the formula

In the `kkyrian/homebrew-tap` repository, edit `Formula/macfiles.rb`:

- `url` and `sha256` for the new source archive;
- the `macfiles-eventkit` resource `url` and `sha256` for the new helper tarball;
- the Python resources, with `brew update-python-resources macfiles`;
- the `gitleaks` resource only when this release moves the pin. A new Gitleaks version needs its
  diagnostics checked by the scanner tests first, and it resets every user's clean-scan ledger once.

Then run `brew audit --strict macfiles`, `brew install --build-from-source macfiles` and
`brew test macfiles` against the edited formula, commit (`macfiles VERSION`) and push.

## 9. Smoke-test the public install

On a Mac without a staging tap:

```sh
brew update && brew install kkyrian/tap/macfiles    # or brew upgrade macfiles
macfiles --version
macfiles status
```

`status` names the release version, Gitleaks 8.30.1 (bundled) and the helper signed by MacFiles
Release.

## How to update this document

Change this procedure in the same commit as the release tooling it describes (`helper/install.sh`,
`helper/check.sh`, `scripts/agent-check.sh`, the formula's shape). Keep private release records,
timings and the personal-terms list in the maintainer's workspace.

## Open Questions

- Whether a moved helper path keeps its macOS grants. If it does, the formula can drop the `var/`
  copy and run the helper from Homebrew's `opt` path, and step 5.2 changes with it.
- Hand-download steps for the helper outside Homebrew (macOS's Open Anyway flow for a command-line
  tool) are not yet observed, so the README does not offer that route.
