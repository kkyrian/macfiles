# macfiles

Read-only Markdown copies of your Mac's Notes, Reminders, Calendar, Mail and Messages, built for you
and your AI agent.

macfiles keeps all five apps in one local folder that you can open in Finder and any agent can
search with the tools it already has. It never writes back to your apps, so an agent can answer
questions across your notes, mail and messages without being able to send, edit or delete anything.
Every file is screened for secrets on your Mac before it reaches the folder.

<!-- media: docs/media/ask-across-apps.gif
     Film 1, demo data only. Your agent (Claude Code) is asked "What did I promise Sam this week, and
     is it on my reminders?". It searches the copies folder and answers in seconds, citing a message,
     a calendar day and a reminder, and points out one promise that has no reminder yet. -->

## Install

macfiles runs on Apple silicon Macs and installs with [Homebrew](https://brew.sh):

```sh
brew install kkyrian/tap/macfiles
macfiles setup
```

You can also let your agent (for example, Claude Code or Codex) set it up for you. Tell it:
"Install macfiles from github.com/kkyrian/macfiles and set it up for me." Your agent runs the same
two commands, and you click Allow when macOS asks for permission.

<!-- media: docs/media/setup.gif
     Film 2, in a test Mac account with demo content. `macfiles setup` explains the four permissions,
     three Allow clicks follow, Full Disk Access is skipped for now, the first copies are made, and
     setup ends with the folder to give your agent and a question to try. -->

`macfiles setup` walks through the macOS permissions, copies all five apps by default, and prints
the folder path to share with your agent. You can run it again anytime to finish anything you
skipped, such as turning on Full Disk Access later for Mail and Messages.

## What you get

All five apps live under one folder, `~/Library/Application Support/macfiles/copies`:

```text
copies/
├── README.md        what is here and how to search it
├── notes/           one file per note, in your Notes folders, with images beside it
├── reminders/       one file per reminder, in its account and list
├── calendar/        one file per day, grouped by month
├── mail/            one file per downloaded message
└── messages/        one file per conversation per month
```

Each file is plain Markdown with structured frontmatter at the top. A reminder looks like this:

```markdown
---
id: "5B1E2C4A-0D3F-4E7B-9A61-2C8F7D3E1A90"
source: "reminders"
created: "2026-12-01T15:04:00Z"
modified: "2026-12-08T09:12:00Z"
list: "iCloud / Errands"
completed: false
priority: "none"
due: "2026-12-12"
due_all_day: true
---

# Send Sam the lease draft

Before Friday.
```

Each source folder includes its own `README.md` with the last refresh time, what each field means,
and example searches. Give your agent only the `copies` folder and it can orient itself from there.
You can also open the folder in Finder and read or search the files yourself.

## Ask across apps

Because all five apps sit in one folder, one search covers your notes, reminders, calendar, mail and
messages together. Here is what a few everyday questions turn into:

| You ask | Your agent runs |
|---|---|
| What did I promise Sam this week? | `rg -l -i -F 'sam' .` |
| Which reminders are still open? | `rg -l '^completed: false$' reminders` |
| What is on my calendar today? | `cat "calendar/$(date +%Y-%m)/$(date +%F).md"` |

When you need current dates, new messages or updated completion status, you or your agent can run
`macfiles refresh`. Refresh only re-renders and re-screens what changed, so it usually finishes in
seconds.

## Why files, not MCP?

- **Search across every app at once.** Answering "what did I promise Sam this week?" takes one
  search across your mail, messages, notes and reminders, without separate tool calls for each app.
- **Works with any agent.** Any agent that can read local files works right away, whether you use
  Claude Code, Codex, Cursor or a local model. There is no server to run, no plugin to install, and
  no per-agent setup.
- **Read-only by design.** The files are copies on disk, and macfiles has no write commands. Your
  agent can read your context without any risk of sending an email, deleting a note or completing a
  reminder.
- **Secrets screened before an agent reads them.** Every file passes through local secret screening
  before it reaches the folder, so credentials are caught once before they can end up in prompts or
  logs.
- **Folders that explain themselves.** Each folder carries its own `README.md` with its layout,
  fields and search recipes, so a new agent knows where to look without extra prompting.
- **Readable by you too.** Everything is plain Markdown in a regular folder, so you can browse it
  in Finder or search it with your own editor and scripts.

The tradeoff is that the copies are only as current as the last `macfiles refresh`, and macfiles
cannot edit or send anything in your apps.

## Permissions

macfiles only asks for the permissions needed to read the apps you turn on. Reminders and Calendar
are read through a small helper called `macfiles-eventkit`, so you grant them once and they work
from every app. Notes Automation and Full Disk Access belong to the app you run macfiles from.

| Permission | Who macOS asks about | What it adds | Without it |
|---|---|---|---|
| Reminders | `macfiles-eventkit`, once per Mac user | Reminders | Reminders is not copied |
| Calendar | `macfiles-eventkit` (macOS calls reading "Full Access") | Calendar | Calendar is not copied |
| Automation for Notes | the app you run macfiles from | Notes | Notes is not copied |
| Full Disk Access | the app you run macfiles from, in System Settings | Mail, Messages, faster Notes refreshes, and Reminders' sections and tags | Mail and Messages are not copied; Notes rereads every note on each refresh |

If you run macfiles from Terminal and also from an agent app (for example, Claude, Codex or Cursor),
run `macfiles setup` once from each app so macOS grants Notes and Full Disk Access to each one.

## Limits and privacy

- **Plain text on your Mac.** The copies store your notes, reminders, calendar, mail and messages
  as plain text on disk. Only your Mac user account can read them, which includes any program or
  agent running as you.
- **Secret screening is not a full privacy filter.** macfiles screens text with
  [Gitleaks](https://github.com/gitleaks/gitleaks), which catches credential patterns like API keys
  and tokens. It does not catch other sensitive content, and images and attachments are not
  screened.
- **Helper access.** `macfiles-eventkit` has full Reminders and Calendar access from macOS and
  offers no write commands. Any program running as you can run it to read those two apps.
- **Full Disk Access scope.** macOS grants Full Disk Access to the whole app you run macfiles from,
  letting that app read all of your files. macfiles cannot narrow that grant.
- **macOS versions and private formats.** macfiles is tested on macOS 27 on Apple silicon. Faster
  Notes refreshes, Reminders' sections and tags, and Messages rely on Apple's private on-disk
  formats. When macfiles encounters an unfamiliar format, Notes falls back to standard Apple
  scripting (slower), Reminders keeps core EventKit fields without sections and tags, and Messages
  stops with a message instead of guessing.
- **Local only, on demand.** Nothing runs in the background, and nothing is downloaded from iCloud.
  Mail covers messages already downloaded to this Mac, and Messages covers your local history.
- **Calendar history.** Calendar keeps older days as they were last synced, so an old event deleted
  later in Calendar still appears in its day file.
- **Not a backup.** The copies are disposable reading files. Your Apple apps remain the source of
  truth.

## Updating and uninstalling

Upgrade with Homebrew:

```sh
brew upgrade macfiles
```

The first refresh after an upgrade may rebuild your copies once.

To uninstall macfiles and remove its local copies and settings:

```sh
brew uninstall macfiles
rm -rf ~/Library/Application\ Support/macfiles ~/.config/macfiles "$(brew --prefix)/var/macfiles"
```

Then switch `macfiles-eventkit` off in **System Settings > Privacy & Security**, under **Reminders**
and under **Calendars**.

## How it works

macfiles reads each app through its own interface: EventKit for Reminders and Calendar, Apple
Events for Notes, and read-only access to Mail and Messages on disk. Any folders, lists or
conversations you exclude with `macfiles configure` are skipped before their content is read. Every
name, text and file macfiles writes is screened for secrets before it reaches the `copies` folder.

On each refresh, macfiles checks what changed and verifies every reused file against its recorded
hash. Notes, Reminders and Calendar replace their folders in one atomic step. Mail and Messages
update changed files one by one, writing each file completely before it appears, so a reader never
sees a half-written file.

The design, its rules and its limits are in [`_docs/SYSTEM.md`](_docs/SYSTEM.md).

## Build from source

You need Xcode's command-line tools, [uv](https://docs.astral.sh/uv/) and Gitleaks 8.30.1 on your
`PATH`.

```sh
uv sync
uv run python -m unittest discover -s tests -v
cd helper && swift test && ./Tests/check-fixtures.sh
```

From the `helper` directory, build and install `macfiles-eventkit` into `~/.local/bin` (make sure
`~/.local/bin` is on your `PATH`):

```sh
./make-signing-key.sh     # once: a signing certificate of your own, kept in your login keychain
source scripts/signing-identity.sh && signing_requirement "$(signing_fingerprints)" > designated-requirement.txt
./install.sh
```

`./install.sh --ad-hoc` skips the certificate (run with `MACFILES_ALLOW_ADHOC_HELPER=1` in
development; macOS asks for Reminders and Calendar access again after every rebuild). Install the
`macfiles` command with `uv tool install .` from the repository root.

Issues and pull requests are welcome.

## License

MIT. See [LICENSE](LICENSE).
