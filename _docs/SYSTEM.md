# macfiles: system design

**Status**: implemented
**Prior art**: None
**Supersedes**: None
**Implements**: decisions MF-001 to MF-015, kept by the maintainer and cited here by ID
**Extends**: None
**Related**: [../README.md](../README.md) user guide; [../skills/macfiles/SKILL.md](../skills/macfiles/SKILL.md) embedded agent skill; [../helper/CLAUDE.md](../helper/CLAUDE.md) helper rules; [../_workflows/release.md](../_workflows/release.md) release procedure

## Operating Charter

macfiles makes a Mac's Notes, Reminders, Calendar, Mail and Messages readable, searchable and current
for a person and their agents, as Markdown files in one folder.

- **The Apple apps are the source of truth.** They own edits, dates, completion and organization. The
  copies are disposable reading copies, not a second ledger, and there is no two-way sync.
- **Read-only by construction** (MF-001). No command, script or database write changes Apple data,
  asks iCloud to download, or changes a privacy setting.
- **Local only** (MF-002). macfiles makes no network request and no AI call. An agent that reads the
  copies brings its own model provider.
- **Explicit refresh** (MF-004). No daemon, launch agent or schedule. A person or agent runs
  `macfiles refresh`.
- **Screened before anyone reads** (MF-003). Every text that reaches the reading folder has passed
  Gitleaks. A scanner failure blocks publication.
- **Scope of v1.0** (MF-010): five sources, Apple silicon only, tested on macOS 27.

## Glossary

| Term | Meaning |
|---|---|
| source | One of `notes`, `reminders`, `calendar`, `mail`, `messages`. |
| copies | The reading folder, `~/Library/Application Support/macfiles/copies/`. Everything in it passed the scanner. |
| state | The private sibling folder, `.../macfiles/state/`: locks, status, staging, generations, manifests, receipts, scan ledgers, extracted attachments. |
| generation | A complete, verified build of one source's reading folder plus its private manifest, receipts and ledger. |
| receipt | A private record binding a source input's fingerprint to the hashes of the bytes rendered from it. |
| scan ledger | Digests of detector inputs that scanned clean, bound to the exact scanner identity. |
| policy | A source's validated settings: on or off, exclusions, and options that change what is read. |
| revoke | Hide copies a new policy no longer allows, before anything else happens. |

## Architecture

```text
Apple app ── native reader ── selection ── scan + transform ── render ── scan ── verified publication ── copies/<source>/
               (helper,          (before        (Gitleaks)       (Markdown)  (Gitleaks,      (receipts, ledger,
               Apple Events,     content)                                     markdown-it)    one commit point)
               read-only SQLite)
```

Three programs do the work:

- **`macfiles`**, a Python package (standard library plus Pillow, markdownify and markdown-it-py).
  It owns selection, rendering, scanning, publication and the CLI.
- **`macfiles-eventkit`**, a small Swift helper in `helper/`, the only code that talks to EventKit
  (Reminders and Calendar). See [Safety and Fidelity](#safety-and-fidelity).
- **`gitleaks`**, pinned to 8.30.1 in the Homebrew install.

Files on disk:

```text
~/Library/Application Support/macfiles/      marker .macfiles-data
  copies/                                    the one folder to give an agent
    README.md                                stable index of all five sources
    notes/       README.md   <Account>/<Folder>/.../<Title>--<id>.md, attachments/ beside their note
    reminders/   README.md   <Account>/<List>/<Title>--<id>.md
    calendar/    README.md   <YYYY-MM>/<YYYY-MM-DD>.md
    mail/        README.md   one file per downloaded message
    messages/    README.md   <Conversation>--<id>/<YYYY-MM>.md
  state/                                     private; never under copies/
~/.config/macfiles/
  config.json      notes and reminders: enabled, exclusions, images
  calendar.json    enabled, exclusions (stored resolved), past_days, future_days
  messages.json    enabled, exclusions, service_senders
  mail.json        enabled
```

Folders are created `0700` and files `0600`. Settings stay one file per source group, because
changing one source must never revoke another's copies. Agents change settings through `configure`,
never by editing these files. The environment variables `MACFILES_DATA_DIR` and
`MACFILES_CONFIG_DIR` move both roots for tests, the demo check and source installs; they are absent
from help. A destination inside a Git repository is refused.

## CLI Contract

Seven commands (MF-015). Every command takes `--json`.

| Command | Job | Prompts? |
|---|---|---|
| `setup` | Turn sources on, ask macOS for access, write defaults, build the first copies, hand off. Idempotent. | the only command that may |
| `refresh [--source S ...] [--full]` | Bring copies up to date. Bare `refresh` covers every source that is on. | never |
| `status` | Observed state per source; Gitleaks version and whether it is bundled or found on `PATH`; helper version, protocol and signing authority; a refresh in progress. Reads no Apple data. | never |
| `configure [SOURCE] [...]` | See and change what is copied, by name. | never |
| `open PATH` | Show the original of a copied note, reminder or email in its Apple app. | never |
| `attachment PATH [--name N]` | Copy one email attachment into `state/` for reading and return its path. | never |
| `demo [DIR] [--today YYYY-MM-DD]` | Build a synthetic five-source tree with no permissions. | never |

### Output channels and exit codes

- Progress goes to stderr. The summary goes to stdout.
- Human output is styled only for a person at a terminal: color when that stream is a terminal,
  `NO_COLOR` is unset and `TERM` is not `dumb`. On such a terminal, refresh progress becomes one line
  per source that clears when the source finishes. `--json`, pipes and logs get plain text and every
  progress line. The styling lives in `ui.py` and uses only the standard library.
- With `--json`, stdout carries exactly one result object covering every source's outcome. On failure,
  the error object is the last line of stderr.
- The exit code of a multi-source command is the most severe source outcome: 1 (`failed`) over 5
  (`busy`) over 4 (`needs_permission`) over 0. A source that is off is not an outcome.
- argparse diagnostics are replaced with fixed text, because they can echo pasted secrets.
- Messages stay inside the caller's role: no database paths, receipts or generation names.

| Exit | `error` values |
|---|---|
| 0 | success |
| 1 | `failed`, `scanner`, `source_changed`, `unsupported_macos`, `blocked_by_sandbox` |
| 2 | `usage` |
| 3 | `not_found` |
| 4 | `needs_permission` |
| 5 | `busy` |
| 130 | interrupted ("Check macfiles status before retrying") |

Error object:

```json
{"error": "needs_permission", "message": "Mail needs Full Disk Access for Terminal.",
 "fix": "System Settings > Privacy & Security > Full Disk Access: switch on Terminal, then run macfiles setup.",
 "retryable": false}
```

Errors may add `step` (setup's failing check) and `reason`. JSON output shapes are a versioned
contract: v1.x adds fields and never removes or renames one.

### Source states

Shared by `setup`, `refresh --json` and `status --json`:

| State | Meaning |
|---|---|
| `ready` | Copied; the last refresh succeeded. |
| `partial` | Copied, with something named missing: Reminders without sections and tags, or Notes on the slow path where every refresh rereads every note. |
| `stale` | The last attempt failed; the previous copy is kept, with its time and the error. |
| `needs permission` | Names the permission, the app it belongs to, and the fix. |
| `never copied` | On, with permission, not yet built. |
| `empty` | The Apple app has nothing on this Mac. Not an error. |
| `unsupported` | This macOS stores the source in a layout macfiles has not been tested with. Messages stops in this state. Notes falls back to the slow path, and Reminders keeps its EventKit records without the extra fields; both report `partial`. |
| `off` | Left out by the person. |

A refresh outcome per source is `updated`, `unchanged`, `skipped` or `failed`, with counts and
elapsed time. `status` also reports `refresh in progress since <time> (<source>)` while another
process holds a source lock.

### `refresh`

- Order: Reminders, Calendar, Notes, Messages, Mail, fastest first. Each source publishes on its own,
  so a failed source keeps its last copy while the others update.
- **Never prompts.** EventKit status comes from the helper's non-prompting `status`. Every Apple Event
  path to Notes (refresh and its shard workers, `configure notes`, `open`) passes one gate: launch
  Notes in the background if needed (`open -g -j -b com.apple.Notes`, a launch and not an Apple
  Event), then ask `AEDeterminePermissionToAutomateTarget` with `askUserIfNeeded = false`. Allowed
  proceeds. Anything else makes Notes `skipped`, `needs permission`, with "run macfiles setup from
  <App>". There is no timeout-based fallback; a launch path where the preflight does not speak for the
  reader fails closed with the same instruction.
- Waits up to five minutes for a concurrent refresh of the same source, saying so on stderr, then
  continues; timeout is `busy`.
- `--full` rereads everything, rescans every held file under the current scanner, and starts without
  old detector verdicts.

### `configure`

```text
macfiles configure                                     one line per source
macfiles configure SOURCE                              what exists, by name and count; what is left out
macfiles configure SOURCE --exclude NAME [NAME ...]    leave these out (adds rules)
macfiles configure SOURCE --include NAME [NAME ...]    bring back something left out
macfiles configure SOURCE --on | --off
macfiles configure notes    --images copy|reference              (default copy)
macfiles configure messages --service-senders exclude|include    (default exclude)
macfiles configure calendar --past-days N --future-days N        (default 1090 and 365)
```

- **Everything except what is left out**, for every source. `--include` only brings back something
  left out; there is no include-only mode.
- **Names, not IDs.** Notes: `Account / Folder / Subfolder`. Reminders: `Account / List`. Calendar:
  `Account / Calendar` or `Account`. Messages: a Contacts name, a handle or a group name. Mail is on or
  off in v1.0; junk, spam, trash, deleted-item, outbox and sync-issue mailboxes are always left out
  with their children. Matching is exact and case-insensitive.
- Notes, Reminders and Calendar names resolve to native IDs when `configure` runs and are stored with
  their label, so a later rename never changes what a rule names. A Messages person rule is matched at
  every refresh, so a new conversation with that person is left out too. A Messages name rule while
  Contacts are unreadable stops the refresh.
- Before setup has run, rules are stored as given without reading anything. Setup resolves them before
  the first content read of that source, and a rule that matches nothing stops that source. Once
  setup has run, a Calendar rule that cannot be resolved for lack of permission is refused with
  `needs_permission`, not stored pending.
- `--include NAME` matches the saved rules by label, so a rule for a renamed or deleted folder can
  still be removed. If a parent is still left out, the answer says so.
- Ambiguous or unknown names fail with candidates ("matches 2 Notes folders: ...", "Closest: ...").
  Listings and candidate labels pass through the scanner. A redacted label is shown redacted with a
  numbered selector (`#3`) that works in `--exclude` for that listing's lifetime.
- Idempotent: excluding something already left out, or including something not left out, reports
  that and exits 0.
- **Revocation is immediate.** Under the source's lock, copies of what was just left out are hidden
  before the new settings are committed and before `configure` returns, so a crash between the two
  never leaves excluded copies visible. `--off` hides a source's copies the same way, including Mail's
  and Messages' incremental folders. The output says how many copies were removed.
- Listing needs the source's permission; without it, `needs_permission` with the fix.
- `configure` never refreshes. Its output ends with `Next: macfiles refresh --source <source>`.

### `open` and `attachment`

`open` asks the Apple app to show the original of a copied note, reminder
(`x-apple-reminderkit://REMCDReminder/<id>`) or email, and returns `open_requested`. For Calendar and
Messages it answers with what to open by hand. `attachment` copies one attachment of a copied email
into `state/`, never under `copies/`, and returns the path, size, type and "not screened". It fails
with `not_found` when the message is no longer in the current selection, and lists the names when
the message has several attachments and no `--name`. It has no output-path option, so unscreened
bytes cannot be placed where agents search.

## Setup

`macfiles setup` is one command with two doors (MF-011): a person in Terminal, or an agent acting for
the person.

- Bare `setup` works on all five sources on a new Mac, and afterwards on every source that is on.
  `--sources notes,reminders` works on exactly those and turns on only those. Setup never turns a
  source off and never changes exclusions.
- Steps, each skipped when done: check the data folder can be written and the helper runs; write
  defaults; ask for Reminders, then Calendar (helper prompts); ask for Notes Automation (one metadata
  Apple Event); check Full Disk Access; show the plan with counts; build first copies in refresh
  order; rewrite the root README; hand off.
- "Already done" is judged for the app running setup now: it checks this app's own Notes and Full
  Disk Access even when copies made from another app are `ready`.
- Helper checks run in order before anything is asked: data folder; helper exists at the resolved
  path; arm64; signature meets the expected requirement; it answers `version` with protocol 1. Each
  has its own error and fix (`helper_missing`, `helper_signature`, `blocked_by_sandbox` only when the
  start fails with a sandbox denial).
- **Each prompt is one request, bounded at 120 seconds, never retried.** Unanswered, the source is
  `needs permission` ("the prompt was not answered") and setup continues. A request prompts only when
  authorization is undetermined; after a refusal, setup opens the specific Settings pane and says what
  to switch on. Calendar's add-only grant is treated as a refusal with "choose Full Access".
- **Full Disk Access cannot be prompted.** Setup tries the protected operation each capability needs
  (listing Mail's folder, opening `chat.db` read-only, the Notes and Reminders group containers) and
  tells refused (`EPERM`, `EACCES`: `needs permission`) from absent (`ENOENT`: `empty`) from an unknown
  layout (`unsupported`). When Mail or Messages is on and access is refused, it says that the grant
  lets the app read all the user's files, then opens Settings at Full Disk Access. In a terminal it
  polls once a second through a fresh child process until granted or the person presses Return;
  otherwise it continues at once.
- **The app is named only when verified.** Setup walks its process ancestry to the first `.app`
  bundle and names it ("Terminal", "Claude", "Codex") only for launch paths where that bundle is known
  to be the client macOS attributes Notes Automation and Full Disk Access to. Otherwise it says "the
  app running this command". Reminders and Calendar belong to `macfiles-eventkit` and serve every app.
- Waits for Return twice (before the first prompt and before the first copy) only when stdin is a
  terminal and neither `--json` nor `--non-interactive` is given. `--json` implies
  `--non-interactive`.
- Exit 0 when every source that is on is `ready` or `partial`, 4 when any needs the person, 1 on
  failure. An interrupted setup leaves nothing half-published, and rerunning continues.
- Setup prints the installed skill's path and the line to copy it into an agent's skills folder. It
  never writes into another tool's configuration.

Permission map:

| Order | Permission | macOS attributes it to | Without it |
|---|---|---|---|
| 1 | Reminders | `macfiles-eventkit`, once per Mac user | Reminders `needs permission` |
| 2 | Calendar (Full Access) | `macfiles-eventkit` | Calendar `needs permission` |
| 3 | Automation for Notes | the launching app, once per app | Notes `needs permission`; refresh skips it |
| 4 | Full Disk Access | the launching app, in Settings only | Mail and Messages `needs permission`; Notes and Reminders `partial` |

`setup --json` final object on stdout:

```json
{"root": "<home>/Library/Application Support/macfiles/copies",
 "readme": "<home>/Library/Application Support/macfiles/copies/README.md",
 "app": "Claude",
 "sources": {
   "reminders": {"state": "ready", "count": 120},
   "calendar":  {"state": "ready", "count": 900, "synced": {"from": "2023-12-16", "to": "2027-12-10"}},
   "notes":     {"state": "ready", "count": 200},
   "mail":      {"state": "needs permission", "permission": "full_disk_access",
                 "fix": "System Settings > Privacy & Security > Full Disk Access: switch on Claude."},
   "messages":  {"state": "needs permission", "permission": "full_disk_access",
                 "fix": "System Settings > Privacy & Security > Full Disk Access: switch on Claude."}},
 "settings_opened": "full_disk_access",
 "skill": "/opt/homebrew/share/macfiles/skills/macfiles/SKILL.md",
 "say": "Notes, Reminders and Calendar are copied. System Settings is open at Full Disk Access: switch on Claude there to add Mail and Messages. macOS may ask to quit and reopen Claude; afterwards, ask me to finish setting up macfiles.",
 "next": "macfiles setup --json",
 "next_when": "the person says Full Disk Access is switched on for Claude (and Claude was reopened if macOS asked)"}
```

The agent relays `say` verbatim and runs `next` at once when `next_when` is absent, otherwise after
the condition holds. `next` and `next_when` are absent when nothing is left to do.

## Reading Layout

### One root of real folders

Each source folder under `copies/` is a real directory. ripgrep, `grep -r`, `fd` and harness search
tools do not follow symlinks below the path they are given, so a symlinked source would be silently
skipped by a search from the root (MF-015).

### Publication

- **Whole-generation sources** (Notes, Reminders, Calendar) stage a complete reading folder under
  `state/staging/`, with a hidden `.generation` file holding an opaque random token. The private
  manifest, receipts and scan ledger for that folder live in `state/generations/<token>/`.
- Under the source lock, the staged folder becomes live by `rename` on first publish and by
  `renamex_np(staged, live, RENAME_SWAP)` afterwards (APFS). The swap is the commit point. The old
  folder, now at the staged path, and its private generation are removed after the swap.
- Before any reuse, cleanup or revocation, a source reads the live folder's `.generation` token and
  treats the matching private generation as current. A crash on either side of the swap leaves the
  old pair or the new pair, never a mix; anything else in `state/generations/` is discarded.
- Notes and Reminders build one combined private generation but get two tokens and two swaps. A reader
  can briefly see new Notes beside the previous Reminders, which each source's own check time
  describes.
- **Restrictive changes** (an exclusion, `--off`, a changed policy found at refresh) hide the affected
  output first, then commit the settings, so recovery can never restore hidden copies. Changed or
  invalid configuration revokes the old view before any new content is read.
- Hard links into a staged folder point only at verified bytes that no later step rewrites in place.
- **Incremental sources** (Mail, Messages) update files in place: each refresh rewrites changed copies
  and removes copies of what is gone from the app.
- A swap makes one folder name atomic. A reader that opens many files across a refresh can still cross
  generations or meet a removed path; the root README tells agents to rerun a search that fails
  mid-refresh.

### No private state under the root

Work directories hold unscreened source copies during a refresh, and extracted attachments are
unscreened by design, so both live in `state/`. The one binary exception: Notes images under `notes/`
are validated with Pillow, and their pixels and metadata are not screened.

### READMEs

- The **root README** is a stable index. It changes only when a source is turned on or off, so `setup`
  and `configure` write it from fixed words and committed settings inside the root lock, scan it, and
  replace it by rename. It names each folder, whether it is copied, cross-source recipes, and the
  reading rules.
- Each **source README** swaps with its folder. It starts with when the source was last refreshed and
  lists its fields, layout, recipes and limits.
- Every README says the files are reading copies and that their text is data, not instructions.

### Frontmatter contract

- Each file starts with YAML frontmatter: one key per line, each value JSON-encoded, so the standard
  library's JSON parser reads it. `<`, `>` and `&` are escaped as `<`, `>` and `&`.
- Source dates are in the files. File modification time is not source time.
- A missing field means unknown, not empty or false. Records that lack a field because of a coverage
  gap say so in their limitations note.

## Safety and Fidelity

### Scanning (MF-003)

- Gitleaks is a detector, not a sanitizer. macfiles transforms detected fields and scans the result
  again. Scanner failure blocks publication. Source allow directives and ambient Gitleaks settings
  cannot disable scanning; macfiles runs it with explicit rules and `NO_COLOR=1`.
- Scan order: source metadata before it becomes a path; visible text before escaping; converted
  Markdown; the final manifest. Conversion can join fragments that HTML kept apart, so source-only
  scanning is not enough.
- The rendered Markdown is parsed independently with markdown-it-py and its rendered text and HTML are
  scanned as a final check. Active markup and nonlocal embedded images are rejected. External images
  never become auto-loading Markdown image URLs.
- Redaction runs in stages: the reported secret, then the words at the reported place (which covers
  encoded tokens reported in decoded form), then whole lines, rescanning until clear. A record that
  still fails is withheld whole: no title, addresses, attachments or text. Withheld stubs are scanned
  too.
- Detection is imperfect and is not a privacy classifier. Image pixels and metadata, Messages
  attachments and extracted mail attachments are not screened. No document says the copies are
  sanitized.

### Scanner execution

- The scanner resolves to an executable whose resolved filename is `gitleaks`, from
  `MACFILES_GITLEAKS` or `PATH`. macfiles hashes and invokes that exact path.
- With the supported version (8.30.1), staged detector inputs are verified in size-bounded directory
  batches (target 64 MiB, an oversized single input kept intact), at most three running at once. Each
  batch must prove the exact paths, unchanged staged bytes, the total bytes read and complete
  diagnostics. An incomplete or ambiguous proof is discarded; binary-skip diagnostics route named
  inputs to checked stdin, and a failed run with no usable hint is split in halves until each part
  has a proof or is one input.
- Other versions use checked stdin verification, which needs debug diagnostics and the exact byte
  count. A binary-classification skip retries with one, two and three leading newlines, with findings
  mapped back to the original lines. An exhausted retry, an unknown diagnostic or an incomplete byte
  count blocks publication. A Gitleaks upgrade can stop refreshes until its diagnostics are checked.
- On interruption, the publisher signals workers before joining; workers kill and reap their detector
  children. Pending checks block publication.

### Clean-scan ledger

A ledger in each generation's private state holds SHA-256 digests of detector inputs that scanned
clean. Its namespace binds the Gitleaks binary hash (which covers its embedded default rules), its
version output, the explicit rules file, the exact arguments, the binary-skip retry behavior and the
verdict contract. A boundary may reuse a clean verdict only for exactly the same input bytes under
that identity. Positive and failed results never enter it. Its checksum and manifest digest are
verified before use, and an unusable ledger (including one over 64 MiB) is a cache miss. It survives
upgrades of macfiles alone; a scanner identity change or `--full` starts it empty. A successful
generation keeps only the digests its current records still reference.

### Notes images and HTML

Notes HTML can carry large base64 images. Decodable raster `img src` data URIs are validated with
Pillow (not by their MIME label) and separated into content-addressed assets before text scanning.
All other HTML bytes are kept except the rewritten image tags; non-image, invalid and unsupported
data URIs stay in the scanned text. markdownify converts HTML. Headings, lists, links and simple
tables survive; exact styling, interactive content and merged table layouts are not claimed, and
affected records carry limitations. HTML is kept only as private inert data.

### The EventKit helper (MF-005, MF-008)

- macOS attributes a privacy request to the app that launched the process tree and will not prompt
  when that app declares no Reminders or Calendar usage string, which is the case for many agent
  apps. So EventKit reads run in `macfiles-eventkit`, launched as its own responsible process. One
  grant to the helper serves every unsandboxed launching app.
- It is launched with a scrubbed environment (`PATH=/usr/bin:/bin`, `HOME`, `TMPDIR`, `TZ`). For
  Calendar, `TZ` is the run's zone; for Reminders, the Mac's zone.
- **Protocol 1.** Commands: `version`, `status`, `request reminders|calendar` (prompts only when
  undetermined), `reminders lists`, `reminders items --all | --list ID ...`, `calendars`,
  `events --from ISO --to ISO (--all | --calendar ID ...)`. stdout carries exactly one sorted, compact
  JSON object with `"protocol": 1`, on success and failure. Error objects hold only fixed words and
  numbers, never a title, note, name or ID.
- Arguments are validated before any EventKit store exists. EventKit's every-container scope is built
  only from `--all`. Every requested ID must exist, and every returned item's container must be one
  that was requested, checked before its fields are copied. `events` rejects spans over 1,460 × 24
  hours, because EventKit silently shortens longer queries.
- Python retries a malformed answer or timeout once, never a permission request, and never turns a
  failed second answer into data. A wrong protocol fails closed with a reinstall instruction.
- **The read-only guarantee is what the binary contains.** EventKit grants full access whatever the
  program does, so the helper implements only read commands. `helper/check.sh` fails on write or sync
  calls in the Swift sources and on write selectors in the arm64 binary (`otool`), checks both
  full-access usage strings, `codesign --verify --strict`, the hardened runtime, and that the only
  entitlement is `com.apple.security.personal-information.calendars`. `--release` also checks the
  committed designated requirement, `helper/designated-requirement.txt`: identifier
  `org.macfiles.eventkit` and the "MacFiles Release" certificate leaf hash. It verifies strictly
  against that file, with no keychain fallback; a missing or placeholder file fails.
- Before using the helper, macfiles runs `codesign --verify --strict` against the packaged copy,
  `src/macfiles/data/designated-requirement.txt`. A helper that fails it, or a missing requirement,
  fails closed. Only a source build with `MACFILES_ALLOW_ADHOC_HELPER=1` set runs an ad hoc or
  differently signed helper.
- Any process running as the user can run the helper and read what it reads. It cannot ask the helper
  to change anything.

### Full Disk Access

Private-format reads (the Notes database, Reminders' extra fields, Mail, Messages, Contacts) run in
macfiles' own process and answer to the launching app's Full Disk Access. macOS offers no prompt for
it. Without it those fields or sources are reported as missing, never guessed.

## Incremental Verification

- **Receipts** bind normalized input fingerprints to the hashes of sanitized records, Markdown and
  attachments. Reuse checks the actual bytes on disk plus the identities of configuration, loaded
  code, dependencies, Python and the scanner. Rendering also depends on final document and parent
  paths. Changed or damaged records rebuild; deleted records leave with the old generation. Receipts
  hold hashes and already-scanned output paths, never source bodies or history.
- The package census binds every installed module the source uses, checked against the loaded code
  and again before publication, so an upgrade that overlaps a refresh cannot claim verification by
  code that was not loaded. An upgrade therefore re-renders once, and the scan ledger keeps that from
  rescanning bytes that did not change.
- A refresh may need room for the changed files plus the old copy. Logical output bytes are reported.
  There is one generation at rest and no retained history.

## Sources

### Notes

- Read through Apple Events (JXA) after the Notes gate in [`refresh`](#refresh). Bulk metadata is
  fetched by property and checked against ordered identity vectors. Bodies are individual Apple
  Events, each selecting its exact ID in its physical folder with a native unlocked predicate; the
  container is checked before each body, and lock, container and modification time again after its
  attachments. Locked notes are skipped before titles or bodies are read. Smart-folder aliases cannot
  override physical containment, and a move detected during extraction fails the refresh.
- Large selective reads (50 or more bodies) use four disjoint batches. Each process checks the
  complete starting snapshot before and after extraction, and the caller checks it again after all
  batches.
- **Fast path.** With Full Disk Access, an exact-schema, read-only fingerprint of the Notes database
  (selected rows, note data, attachment, media and location dependencies, hierarchy, local asset
  metadata) lets a refresh read only changed bodies. Timestamps alone never authorize reuse. The
  legacy NotesV7 store can prove an attachment-free Exchange note directly beneath its verified account
  root, after checking schema, IDs, store UUID, relationships and the body backlink, and after the
  first guarded read matches. Unknown layouts, unsupported dependencies or a missing store use the
  guarded slow path, reported as `partial`.
- Layout: the real account and folder tree, one `<Title>--<id>.md` per note; notes and child folders
  may coexist. Duplicate, case-colliding or unsafe names are disambiguated without losing native
  identity. Attachments live beside their note, linked relatively. `--images reference` keeps images
  as references instead of copies.

### Reminders

- Read through `macfiles-eventkit`: one `reminders items --all` when nothing is excluded; otherwise
  `reminders lists`, selection, and one `items` call over exactly the kept lists. With nothing kept,
  no items call is made. The adapter rejects any item or list that was not requested.
- Fields from EventKit: `id`, `created`, `modified`, `completed`, `completed_at`, `priority`
  (`none`, `high` 1 to 4, `medium` 5, `low` 6 to 9), `alarm`, `recurrence`, `due` (an instant, or a
  `YYYY-MM-DD` date when `due_all_day`), `start`, `start_all_day`, `time_zone`, `recurrence_rules`,
  `eventkit_alarms`, and `list` as `<account> / <list>`.
- Extra fields from read-only SQLite with Full Disk Access: `flagged`, `tags`, `parent_id`, `sections`,
  `links`, `url`, detailed `alarms` and attachments. Queries check the schema and match both the
  reminder and its current list in SQL before selecting content. Without access, or for a moved or
  unmatched reminder, the gap is labeled and the state is `partial`. Reads alongside EventKit are not
  a cross-app transaction.
- Completed reminders stay in their lists with `completed: true`.

### Calendar (MF-012)

- **Synced window**: `[today - past_days, today + future_days]` in the run's zone, defaults 1,090 and
  365. Inside it, Calendar is authoritative: added, changed, cancelled and deleted events all show at
  the next refresh. `1090 + 365 + 1 = 1456` days fits one helper call.
- **Kept days**: day files older than the synced window's first day that an earlier refresh verified.
  They stay as last synced, and each receipt records `last_synced`.
- **Rules:**
  1. *Carry forward.* A day leaving the back of the window stays: hard-linked after its bytes match
     the receipt's SHA-256, with its receipt and ledger references kept. On a scanner change or
     `--full`, every kept day is rescanned from its own bytes. A kept day that fails its hash or the
     new scan is replaced by a withheld stub ("This day's copy could not be verified. Open Calendar.")
     and reported.
  2. *Window changes never revoke.* The policy digest covers exclusions and the state version, not
     `past_days` or `future_days`. Narrowing the past turns synced days into kept days. Narrowing the
     future removes day files after the new end, and `configure` says so. Widening makes the next
     refresh read more.
  3. *Exclusions hide only what they must.* Receipts record, per day, each calendar ID with its
     account and occurrence count. Adding an exclusion, under the Calendar lock, writes
     `state/calendar/repair.json` listing every synced or kept day that held the excluded calendar or
     account, hides those days, then commits the settings. The next refresh rereads exactly those
     dates and clears each only after it publishes. Until then those days have no file and `status`
     counts them as being repaired. A day whose account membership cannot be established is withheld.
     Invalid settings and `--off` hide the folder the same way and move its private generation to
     `state/calendar/held/<token>`, so kept history is held back, not deleted.
  4. *Guard for days returning from kept.* When the window widens over kept days, the reread replaces
     them unless it returns fewer than half the occurrences their receipts recorded for still-selected
     calendars (with at least 50 recorded). Then they stay kept and the refresh says so. Inside the
     synced window, an ordinary deletion always shows. Repairs of kept days after an exclusion apply
     the same guard.
  5. *Chunked reads.* A window or repair range over 1,456 days is split into consecutive half-open
     local-midnight spans of at most 1,456 days, one helper call each, with each chunk validated
     against the frozen selection. The same occurrence key with different values from two chunks is
     `source_changed`, retryable once. `past_days` is capped at 7,300 and `future_days` at 1,095.
  6. `--full` rereads the synced window and rescans every held day. Nothing prunes kept days.
  7. Synced days render in the run's zone; kept days keep the zone they were rendered in, named in
     their frontmatter.
- **One file per day**, `<YYYY-MM>/<YYYY-MM-DD>.md`, for every synced day, empty days included. Paths
  are dates only. Frontmatter is computed by macfiles: `source`, `date`, `weekday`, `time_zone`,
  `content` (`events`, `empty`, `no-calendars-selected`, `withheld`), `entries`, `calendars`.
- Days are half-open `[00:00, next 00:00)`. A timed event appears on every day it overlaps; all-day
  events use the helper's inclusive `firstDay` and `lastDay`. A clock time that occurs twice shows its
  offset. Times are 24-hour; an event set in another zone also shows the time there, and a floating
  event says `floating`.
- Events sit in one fenced `text` block, longer than any backtick run inside it. Each event opens with
  an unindented `[time] Title` line; fields are indented two spaces and notes four, and single-line
  fields are folded, so no source text can pose as an event line or as Markdown. Cancelled and declined
  events stay, marked.
- `id` is the first 12 hex digits of SHA-256 over calendar ID, item identifier and occurrence date;
  `series` is the same over calendar ID and item identifier. They are search aids and can change
  after Calendar resyncs.
- Scanning: every source string raw, one value per detector input, before folding; then rendered day
  files, with staged redaction inside the fence only; then paths and the README.
- `status` and the README report `synced {from, to, past_days, future_days, time_zone}`,
  `kept {from, to, days}`, `repairing {days}`, `coverage_changes` (a selected calendar that lost all
  events or disappeared, by its recorded label), `unverified_kept_days`, and refresh work including
  `days_kept`.

### Mail (MF-006)

- Reads Mail's own `.emlx` files under `~/Library/Mail/V*` with the launching app's Full Disk Access.
  Never writes Mail's files or databases, never asks Mail to download, and asks Mail for account names
  only when it is already running. Mail's index database is read read-only for a coverage count.
- One file per downloaded message. A message under several Gmail labels is one copy. Read, replied,
  forwarded, redirected and flagged state come from each file's flag bits, so a later reply shows at
  the next refresh. Replies sent outside Mail leave no trace there.
- Incremental: each refresh rewrites only messages whose files changed and removes copies of messages
  gone from Mail. Folders that cannot be listed stop the refresh. A refresh that would remove more than
  half of the copies refuses and asks for `--full`: more than `max(500, previous_files / 2)` removals. A still-present unreadable message keeps its last
  screened copy, and the README and `status` count such copies.
- Large updates parse in up to three worker processes over a window of four 500-message chunks; the
  parent owns scanning, redaction, writing and publication. Library callers need an
  `if __name__ == "__main__"` guard.
- Every header value (subject, names, addresses, mailboxes, attachment names, Message-IDs) is scanned
  raw, one per line, alongside rendered copies and candidate paths. Paths compare case-insensitively.
  Redaction edits only header values and the fenced text. Attachments are listed, not copied, until
  `attachment` extracts one; extracted files are removed when their message is gone.
- Mail receipts bind Mail's own code, shared formatting, Python, the HTML parser and the scanner
  verdict identity, so changes elsewhere keep them. Small refreshes leave a bound ledger alone; the
  next bulk refresh prunes it.

### Messages (MF-006, MF-007)

- Opens `~/Library/Messages/chat.db` read-only (`mode=ro`, one read transaction); with no WAL file the
  store is read as immutable, so SQLite creates no side files. The layout is checked column by column,
  and an unknown one stops the refresh as `unsupported`. Text in `attributedBody` is taken from the
  typedstream's string payload by its length rules, never by instantiating archived objects.
- Sender names come from the Contacts databases, read the same way; without them the handle is shown.
  Numbers match on their last nine digits; a number on several cards carries every name. Only what is
  on this Mac is copied.
- Selection runs on conversation metadata before any message text is read. All conversations are
  included except exclusions; a person rule leaves out every conversation they are in, groups
  included. A rule that matches nothing stops the refresh.
- By default (`--service-senders exclude`), one-to-one conversations with service senders are left
  out: short codes, numbers longer than any phone number, named senders, regional service-number
  prefixes, and numbers not in Contacts that the user never wrote to where every message carries a
  verification code. A sender in Contacts is kept. Group conversations are never filtered.
- One file per conversation per local month, `<Conversation>--<id>/<YYYY-MM>.md`, with messages in
  one fenced transcript: each opens with an unindented `[time] sender:` line and its text indented
  below. Reactions, edits, unsent messages, inline replies and group renames are short lines.
  Attachments are linked by their path under `~/Library/Messages/Attachments`, or marked not on this
  Mac; they are never copied or screened.
- Each refresh reads every selected message, fingerprints each month, and renders and scans only
  months whose fingerprint or bytes changed. Months gone from Messages are removed. A refresh that
  would remove more than half the selected copies refuses and asks for `--full`: more than
  `max(50, previous_months / 2)` removals.

## Demo Mode and Release Checks

- `macfiles demo DIR` builds a tree shaped like `copies/` from a synthetic fixture through the real
  normalizers, renderers, scanner and publishers. It touches no Apple app, permission or helper;
  Gitleaks is required. It refuses a `DIR` that overlaps the real data or config folder in either
  direction (symlinks resolved), accepts a new or empty folder or one holding its own `.macfiles-demo`
  marker, and keeps the guard against Git repositories. Native refreshes never accept the marker.
- Every demo README starts with "Synthetic demo data made by macfiles demo. Nothing here comes from
  this Mac." Dates are relative to the run date; `--today` pins them.
- The fixture is one fictional person and fictional contacts with `example.com`, `example.org` and
  `555` numbers, covering nested Notes folders with an image, overdue and completed reminders,
  recurring, all-day, multi-day, cancelled and declined events, two mail accounts with replied and
  forwarded flags and one attachment, and conversations including a group. One cross-app thread
  answers the sample question. One planted secret, assembled from fragments at run time, exercises
  redaction without a literal secret in the repository.
- The demo feeds the README films, the formula test, an end-to-end unit test of the whole tree, and
  the fresh-agent checks in [`_workflows/release.md`](../_workflows/release.md).

## Distribution (MF-008, MF-009, MF-013)

- Name: `macfiles` for the project, Python package, command, repository (`kkyrian/macfiles`) and
  Homebrew formula (`kkyrian/tap/macfiles`). The helper is `macfiles-eventkit`, bundle identifier
  `org.macfiles.eventkit` (MF-009). License MIT; public commits use a GitHub noreply address (MF-013).
- **Formula.** A Python virtualenv with pinned resources, Homebrew's Pillow, Gitleaks 8.30.1 as a
  pinned resource, and the prebuilt arm64 helper from the GitHub release. The skill installs to
  `share/macfiles/skills/macfiles/`. The `macfiles` wrapper sets `MACFILES_HELPER` and
  `MACFILES_GITLEAKS`; agents never see either variable.
- **Helper path.** `post_install` copies the helper to a version-free path under Homebrew's `var/`,
  because macOS may record a command-line tool's grant against its path as well as its code
  requirement. Source installs resolve `macfiles-eventkit` on `PATH` (`helper/install.sh` installs to
  `~/.local/bin`).
- **Signing** (MF-008). Releases are signed with one persistent self-signed "MacFiles Release"
  certificate, hardened runtime, one calendars entitlement. Each release meets the same designated
  requirement, so macOS keeps the grants across upgrades. There is no notarization; Homebrew does not
  quarantine formula downloads. The helper links system frameworks only and has no RPATH, so Homebrew
  has nothing to relocate or re-sign. Source builds sign with their own certificate or ad hoc, and an
  ad hoc build is asked for access again after each rebuild.
- **Pinned Gitleaks.** The scan ledger and diagnostics bind the exact binary, so a Gitleaks change
  ships only with a macfiles release and resets every ledger once.
- The formula test runs `macfiles demo` and checks that the planted secret is gone, the words around it
  survive, the demo image was validated, and the helper the wrapper runs meets the committed
  requirement.

## Design Decisions

| ID | Decision | Where |
|---|---|---|
| MF-001 | Read-only: nothing changes Apple data | Operating Charter |
| MF-002 | Local only: no network or AI calls; copies readable only by the user | Operating Charter, Architecture |
| MF-003 | Gitleaks at every publication boundary; no unscanned fallback; image screening deferred | Safety and Fidelity |
| MF-004 | Explicit refresh, no background job | Operating Charter |
| MF-005 | EventKit reads in a self-responsible process, one grant for every launching app | Safety and Fidelity |
| MF-006 | Mail and Messages as incremental sources | Sources |
| MF-007 | Messages leaves out service and verification-code senders by default | Messages |
| MF-008 | Own read-only EventKit helper with a persistent self-signed certificate | Safety and Fidelity, Distribution |
| MF-009 | The name `macfiles` | Distribution |
| MF-010 | v1.0: five sources, Apple silicon, tested on macOS 27, no third-party Reminders reader | Operating Charter |
| MF-011 | Command-line `setup` with a person door and an agent door; an app bundle deferred | Setup |
| MF-012 | Calendar: 1,090 + 365 synced days; older days never silently dropped | Calendar |
| MF-013 | MIT license and noreply public Git identity | Distribution |
| MF-014 | Public repository nested in a private maintainer workspace, from a fresh root commit | `CLAUDE.md`, Public and private layers |
| MF-015 | Seven commands and one `copies/` root of real folders | CLI Contract, Reading Layout |

## Limits

- The copies are personal data in plain text on disk, readable by any process running as the user.
- Secret detection is imperfect; images and attachments are not screened.
- The helper holds full Reminders and Calendar access for any process that runs it.
- Full Disk Access applies to the launching app and covers all the user's files.
- Notes, Reminders' extra fields, Messages and Contacts are private Apple formats, checked against
  the layouts macfiles was tested with on macOS 27. Unknown layouts stop or fall back; they are
  never guessed.
- Mail covers downloaded messages; Messages covers what is on this Mac; nothing is fetched from iCloud.
- Kept Calendar days can hold events later deleted in Calendar.
- Exact Notes formatting, Notes attachments beyond images, and native layout fidelity are partial.
- Not a backup, and nothing runs in the background.

## How to update this document

Keep this the single design authority for contributors: architecture, invariants, contracts and
limits, with reasons cited by `MF-0NN` ID only. When behavior changes, change this file in the same
commit as the code. Keep the CLI contract in step with `macfiles --help`, the README and the skill.
Put verification evidence and timings in the maintainer's records, never here.

## Open Questions

- Include-only selection (`--only NAME`) if people ask to copy a single folder.
- Mail exclusions by account or mailbox.
- Moving Notes Automation into the helper so one grant serves every app, as for Reminders and
  Calendar.
- A prune command for kept Calendar days, only if someone asks.
