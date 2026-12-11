# macfiles

A local, read-only personal context layer for AI agents on macOS.

macfiles turns your Apple Notes, Reminders, Calendar, Mail and Messages into one structured folder of clean Markdown files. Any coding agent (Claude Code, Codex, Cursor, or a local model) can search across all five apps with standard shell tools, with no server or plugin to maintain. Read the idea behind this approach in [Preparing Resources for Agents](https://kkyrian.com/writing/preparing-resources).

## Set up with your agent

Paste this into Claude Code, Codex, or your coding agent:

```text
Install macfiles from https://github.com/kkyrian/macfiles and set it up for me.
```

Or install manually on Apple silicon Macs with [Homebrew](https://brew.sh):

```sh
brew install kkyrian/tap/macfiles
macfiles setup
```

`macfiles setup` walks through macOS permissions, creates your initial copies, and prints the folder path to share with your agent. To enable only specific apps, run `macfiles setup --sources reminders,calendar` (or turn any source off later with `macfiles configure <source> --off`). Run `macfiles refresh` anytime to update what changed.

## What you get

All five apps live under `~/Library/Application Support/macfiles/copies`:

```text
copies/
├── README.md        layout, fields, and example searches
├── notes/           one Markdown file per note, preserving folders
├── reminders/       one file per reminder, by account and list
├── calendar/        one file per day, grouped by month
├── mail/            one file per downloaded message
└── messages/        one file per conversation per month
```

Example file paths inside `copies/`:

```text
notes/iCloud/Projects/Launch notes--a1b2c3.md
reminders/iCloud/Errands/Send Sam the lease draft--d4e5f6.md
calendar/2026-12/2026-12-11.md
mail/Work/INBOX/2026-12/2026-12-10-lease-draft--7890ab.md
messages/Sam--c1d2e3/2026-12.md
```

Each folder includes its own `README.md` with the last refresh time, frontmatter fields, and search recipes. Point your agent at the `copies` folder and it can query across all five apps at once:

| You ask | Your agent runs |
| --- | --- |
| What did I promise Sam this week? | `rg -l -i -F 'sam' .` |
| Which reminders are still open? | `rg -l '^completed: false$' reminders` |
| What is on my calendar today? | `cat "calendar/$(date +%Y-%m)/$(date +%F).md"` |

## Permissions and privacy

| Permission | Granted to | Covers |
| --- | --- | --- |
| Reminders & Calendar | `macfiles-eventkit` (once per Mac user) | Reminders, Calendar |
| Notes Automation | Launching app (Terminal, Claude, Codex) | Notes |
| Full Disk Access | Launching app, in System Settings | Mail, Messages, faster Notes, Reminders tags/sections |

- **Read-only and local.** macfiles has no write commands, makes no network requests, and runs only when you call it. Your Apple apps stay the originals.
- **Secret screening.** Text is screened locally with [Gitleaks](https://github.com/gitleaks/gitleaks) before it reaches `copies/`. It catches credential patterns (API keys, tokens), not general private text; images and attachments are not screened.
- **macOS scope.** Full Disk Access is granted to the whole launching app by macOS. Tested on macOS 27 (Apple silicon).

Full architecture, private-format fallbacks, and build-from-source instructions live in [`_docs/SYSTEM.md`](_docs/SYSTEM.md).

## Update or uninstall

```sh
brew upgrade macfiles
```

To remove macfiles and all local copies:

```sh
brew uninstall macfiles
rm -rf ~/Library/Application\ Support/macfiles ~/.config/macfiles "$(brew --prefix)/var/macfiles"
```

Then toggle `macfiles-eventkit` off under **System Settings > Privacy & Security** (Reminders and Calendars).

## License

MIT. Built by [Kyrian Liang](https://kkyrian.com) · [LICENSE](LICENSE)
