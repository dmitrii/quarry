# quarry

Dig through your [Claude Code](https://claude.com/claude-code) session history from the
terminal, following `ls`/`rm` conventions. `quarry` inspects Claude's on-disk state under
`$CLAUDE_CONFIG_DIR` (default `~/.claude`) and `~/.claude.json` — listing, inspecting, and
removing sessions only ever read files, never launching Claude or any agent. (Resuming is
the one exception: `quarry resume`, which `quarry fzf` runs on enter, hands off to
`claude --resume`.) One command, a few subcommands:

- **`quarry ls`** — list sessions, or show one in detail.
- **`quarry cat`** — print a session's or chat's transcript as text.
- **`quarry rm`** — remove a session's on-disk artifacts (with confirmation).
- **`quarry rename`** — set session titles from a template, in bulk or one at a time.
- **`quarry fzf`** — interactively find a session (fuzzy over names/prompts/replies) and
  resume it. Requires [`fzf`](https://github.com/junegunn/fzf).
- **`quarry resume`** — continue a session in Claude Code. An imported session continues
  as a fork.
- **`quarry export`** — pack sessions into one `.zip` bundle for another machine.
- **`quarry import`** — unpack a bundle, or your claude.ai chats from an account data
  export, into quarry's own archives, so `ls` and `fzf` list them beside local sessions.
- **`quarry completions`** — emit a shell completion script (fish/zsh/bash).

> Independent project, not affiliated with or endorsed by Anthropic. Claude and Claude
> Code are trademarks of Anthropic, PBC. "for Claude Code" is descriptive/nominative use.

## Install

Dependency-free: Python 3.8+ and, for `quarry fzf`, [`fzf`](https://github.com/junegunn/fzf)
0.59 or later on your `PATH`. The tool runs straight from the checkout; `make install` just
symlinks the entry point onto your `PATH` (it resolves the symlink to find `src/`, so the
repo can stay put).

```sh
git clone https://github.com/dmitrii/quarry.git && cd quarry
make install               # symlink bin/quarry -> ~/.local/bin/quarry
make install-completions   # fish autoloads; zsh/bash print the one rc line to add
make install-config        # optional: starter config.ini (won't clobber an existing one)
```

Override locations with `PREFIX=` / `BINDIR=` etc. (`make help` lists them). Make sure the
bin dir is on your `PATH` — fish: `fish_add_path ~/.local/bin`. Undo with `make uninstall`.

## `quarry ls`

```
quarry ls [-l] [-a] [-c] [-r] [-t] [-S] [--size {log}] [--color {auto,always,never}] [query]
```

### Listing

- `quarry ls` — one session per line: the session's name, or its UUID when it has no
  custom name. Sorted by **last interaction**, most recent first (like `ls -t`).
- `-l` — long view. Columns: open marker, size, timestamp, launch directory
  (fixed 20 chars), and name/UUID. A trailing **`↳N`** marks a session that spawned
  `N` subagents (see below).
- `-a` — also list **hidden** sessions, like `ls -a`: **removed** sessions still
  referenced in `~/.claude.json` (in grey), and **scripted** sessions — non-interactive
  runs launched by a harness (their opening prompt was *enqueued*, not typed), shown
  dimmed. Sub-agent *sidechains* are never listed here; they're folded into their parent.
- `-c` — sort by **start** time instead of last interaction.
- `-S` — sort by **size**, largest first.
- `-r` — reverse the sort (oldest/smallest first).
- `-t` — accepted for `ls` familiarity (time sort is already the default).
- `--size {log}` — which notion of size to show and sort by (see below).
- `--color {auto,always,never}` — `auto` colorizes only on a TTY and respects `NO_COLOR`.

In `-l`, a leading **`*`** (bold green) marks a session that is **currently open** in a
live `claude` process, determined from `$CLAUDE_CONFIG_DIR/sessions/<pid>.json` (the PID
must still be alive; stale entries are ignored).

**Subagents (sidechains).** When Claude spawns a subagent, its transcript is written to a
separate `agent-*.jsonl` file whose records are all `isSidechain` and point back at the
session that spawned them. These aren't resumable conversations of their own, so they're
kept out of the listing; instead each parent shows a **`↳N`** count in `-l` and a
**`Sidechains`** row in the detail view, and `quarry rm` removes them along with the parent.

```
$ quarry ls -lS
*   1.2M  Jan 15 09:42  my-app                2026-01-15-refactor-auth-module
    486K  Jan 14 16:20  my-app                2026-01-14-add-dark-mode-toggle
     72K  Jan 12 11:03  scratch               2026-01-12-debug-flaky-test
     18K  Jan 10 14:55  scratch               8f3c1a92-4b7e-4c1d-9a2f-1e6d0b5c7a34
```

### Detail view

Pass a UUID (or unique prefix) or a name to inspect one session. Matching precedence:
exact UUID → exact title (custom or AI) → UUID prefix → case-insensitive title
substring. Ambiguous queries list the candidates.

```
$ quarry ls debug-flaky
Track down and fix the intermittent test failure
  Session ID     8f3c1a92-4b7e-4c1d-9a2f-1e6d0b5c7a34
  Name           2026-01-12-debug-flaky-test
  AI title       Track down and fix the intermittent test failure
  Directory      /Users/you/code/scratch
  Started        2026-01-12T11:03:54-08:00
  Last update    2026-01-12T11:41:12-08:00
  Duration       37m 18s
  Process        NOT OPEN
  Resume         cd /Users/you/code/scratch && claude --resume 8f3c1a92-…
  User prompts   9
  Agent replies  14
  Tool calls     22
  Tokens         ↓ 8.1k generated · ↑ 96.4k peak context
  Log size       71.6 KiB (73,301 B)
  Latest context 42.0k tokens (41,984)
  Model          claude-opus-4-8
  Git branch     main
  CLI version    2.1.197
  First prompt   …
  Last prompt    …
```

Notes:
- **Name vs AI title.** `Name` is the user-set title (`/rename`); `AI title` is Claude's
  auto-generated one. Both are always shown so it's clear which is which.
- **Resume.** `claude --resume` is scoped to the *current directory's* project, so the
  command prepends `cd <launch dir> &&` unless you're already there. (Running it from the
  wrong directory is why `claude --resume <id>` reports "No conversation found".)
- **Agent replies** counts distinct model responses (unique message IDs), not raw log
  records. **Tokens** are summed generated output and peak input context from usage data.
- **Latest context** is how full the window was on the *last* request (input + both cache
  buckets of the final main-thread `assistant` record) — distinct from the *peak* on the
  Tokens line. Useful for gauging how heavy a session is to resume.
- Prompt previews grow to fill a wider terminal.
- **Removed sessions.** The detail view works for a removed session too (resolvable by
  UUID/name even without `-a`): log-only fields show `-`, while directory, duration,
  tokens, cost, and model are recovered from `~/.claude.json`'s last-run record.

## `quarry cat`

```
quarry cat [--color {auto,always,never}] query
```

Prints the transcript of a Claude Code session or an imported claude.ai chat, resolving
`query` as the detail view does. Pipe it to a pager to read it. `--color auto` turns color
off in a pipe, so `--color always` keeps it for `less -R`:

```
$ quarry cat --color always debug-flaky | less -R
# 2026-01-12-debug-flaky-test

## You  2026-01-12 11:03

The integration test fails about one run in five. Find out why.

## Claude  2026-01-12 11:03

> The failure is intermittent, so I should look for shared state first.

I'll start with the fixtures the test shares with its neighbours.

- Grep: def db_session
- Read: /Users/you/code/scratch/tests/conftest.py
```

- A heading opens each turn and carries the local time of its first message.
- **Thinking** is printed as a blockquote, dimmed in color. The `thinking` toggle in
  `[search]` switches it off.
- **A tool call** is one line: the tool's name and the input that identifies the call. Tool
  output is left out.
- Subagent transcripts are left out.

With color off, which is the default in a pipe, the output is Markdown. A Markdown renderer
can take it from there, for example `quarry cat <id> | glow -`.

## `quarry rm`

```
quarry rm [-f] [-n] [--color {auto,always,never}] [query]
```

Removes a session's on-disk artifacts, resolving `query` exactly as the detail view does
(ambiguous queries are **refused**, not guessed). It deletes the files/dirs named after
the UUID, plus the session's subagent transcripts:

- `projects/<encoded-cwd>/<uuid>.jsonl` and its `<uuid>/` sidecar dir
- `session-env/<uuid>/`
- `file-history/<uuid>/`
- `projects/<encoded-cwd>/agent-*.jsonl` — the session's sidechain (subagent) transcripts

Centralized files (`history.jsonl`, `~/.claude.json`) are **left untouched** — the
orphaned references there are harmless, and this keeps `quarry rm` from ever rewriting
shared state. (A session you remove therefore lingers as a grey `-a` entry until Claude
next overwrites that directory's `lastSessionId`.)

**No argument** — offers the session Claude **last ran in the current directory**
(`~/.claude.json`'s `lastSessionId` for `$PWD`), so right after quitting a session you can
just type `quarry rm`. It considers *only* that one session — never falling back to older
ones — and declines cleanly if it's already removed or still running. `-f` is refused with
no argument (an inferred target must be confirmed interactively).

Safety:
- **Refuses to remove a session that is currently open** in a live `claude` process.
- Prompts before deleting (`rm -i` style). `-f` skips the prompt; `-n` previews the exact
  file list and total size and deletes nothing. Without a TTY and without `-f`, it refuses
  rather than delete unprompted.

```
$ quarry rm -n debug-flaky
Would remove session 8f3c1a92-4b7e-4c1d-9a2f-1e6d0b5c7a34  "Track down and fix the intermittent…"
    72K  ~/.claude/projects/-Users-you-code-scratch/8f3c1a92-….jsonl
      0  ~/.claude/session-env/8f3c1a92-…/
  2 item(s), 71.6 KiB (73,301 B)
```

## `quarry rename`

```
quarry rename [-t TEMPLATE] [--retitle] [-n] [--model M] [--color {auto,always,never}] [selector]
```

Sets session **titles** — the name `/rename` sets — from a template, so a year of
UUID-named sessions can be titled without resuming each one. It writes the title exactly
as Claude Code does: a `custom-title` record appended to the session's transcript (nothing
else is touched). Each session is shown in detail with its proposed title, then a prompt: **Enter** accepts
it, **type a new title** to replace it, **`-`** skips this session, **Ctrl-C** aborts the
batch.

- **selector** — a UUID/prefix or shell glob matched against each session's UUID **or**
  current name. **Omit it** to target the last session run in the current directory (like
  `quarry rm` with no argument) — leave a session and just type `quarry rename`.
- Already-titled sessions are **skipped** unless `--retitle` (or the selector names exactly
  one). Subagent sidechains are never touched. Open sessions are refused.
- `-n/--dry-run` lists the matched sessions and the rendered template (with `$SUMMARY` left
  literal — no model calls), and writes nothing.

### Template

The title comes from a template of `$VAR` placeholders; `${VAR:-fallback}` uses `fallback`
when `VAR` is empty. The default (`default_template` in config) is `${AI_TITLE:-$SUMMARY}`
— reuse the auto-generated title if there is one, otherwise generate a fresh summary.

- **Offline / free:** `$START_DATE`, `$LAST_ACTIVITY_DATE` (`YYYY-MM-DD`), `$LAUNCH_DIR`
  (launch-dir basename), `$GIT_PROJECT` (enclosing `.git` root basename), `$BRANCH`,
  `$UUID`, `$UUID8`, `$AI_TITLE` (kebab of Claude's auto title).
- **Generated:** `$SUMMARY` — a 3–8 word kebab summary. This is the only variable that
  calls a model, and only when actually reached (so `${AI_TITLE:-$SUMMARY}` costs nothing
  when an AI title already exists).

### `$SUMMARY` generation (pluggable)

`$SUMMARY` is produced by the `summary_command` in `[rename]` config. The contract:
**quarry pipes the session's user-prompt context to the command's stdin; the command prints
the title to stdout.** Swap in any command (another model, a local LLM) — nothing about the
wording is baked into quarry. The shipped default shells out to the `claude` CLI:

```
claude -p --no-session-persistence --model haiku --effort low --tools "" --system-prompt "…"
```

which reuses your existing Claude Code auth (no API key), leaves **no** session on disk (so
titled sessions don't pollute `quarry ls`), and needs no extra dependency. Tune the model,
effort, wording, `summary_context_chars`, and `summary_timeout_secs` in the config
(`make install-config` drops a starter copy). It does **not** feed the agent's commands
(`tool_use`) or their output (`tool_result`) — those would need a persistent index.

```
$ quarry rename -n '*'
d0809692-…  ->  2026-03-14-memfis-migrate-config-store
9fcdb292-…  ->  2025-08-12-reckoner-multi-cloud-data-inventory
```

## `quarry fzf`

Interactive picker. It's a thin launcher — `quarry ls --tsv` piped into `fzf` — so `fzf`
provides the whole UI and the keybindings decide what happens to the session you pick:

| key | action |
|-----|--------|
| `enter` | **resume** it through `quarry resume`: a local session in its launch directory, an imported session as a fork, a claude.ai chat in the browser |
| `right` | **read** its transcript in the preview pane (transcript mode, below) |
| `ctrl-x` | **delete** it (`quarry rm`), then refresh the list |
| `ctrl-y` | copy its UUID to the clipboard |
| `tab` | **cycle the search scope**: `names` → `prompts` → `replies` (looping) |

**Transcript mode.** `right` turns the preview pane into a reader: the pane widens and
shows `quarry cat <uuid>`, and the query line hides. The keys then act on the transcript:

| key | action in transcript mode |
|-----|--------|
| `up` / `down` | scroll one line |
| `pgup` / `pgdn` | scroll one page |
| `enter` | open the transcript full-screen in `$PAGER`, or in `less` when `$PAGER` is unset; in `less`, `/` searches and `q` returns to the pane |
| `left` | return to the list and the detail view |
| `alt-up` / `alt-down` | move to the neighbouring session in the list and show its transcript |

Typing, `tab` and `ctrl-x` are switched off in transcript mode, so the list stays as it
was. `left` and `right` are taken by this mode in the list as well; `ctrl-b` and `ctrl-f`
still move the cursor in the query.

The header shows the active scope in **CAPS** so the current search breadth is always
visible. `enter` **refuses to resume a session that's currently open** in a live process
(checked at resume time) — it prints a message and bails rather than risk a second attach.
Deleting an open session via `ctrl-x` is likewise refused by `quarry rm`.

The preview pane is `quarry ls <uuid>` (the detail view), live as you scroll. Matching is
**exact-substring** (`fzf --exact`) — fuzzy subsequence matching is useless once the
searchable text includes whole transcripts (any short query's letters appear *somewhere*
in a 100k-token blob).

**Scope** (cycled with `tab`) controls how much text is searchable, via
`quarry ls --tsv --scope`:

- `names` — session title + AI title (cheap; the default)
- `prompts` — the above + everything you typed
- `replies` — the above + the agent's text responses, its chain-of-thought, and the text
  of any subagents it spawned (the last two are configurable — see below)

`prompts`/`replies` parse each log, so they're heavier than `names` — but only the picker
uses them, on demand.

**What `replies` searches is configurable** via `~/.config/quarry/config.ini` (override the
directory with `$XDG_CONFIG_HOME`; `make install-config` drops a starter copy). A missing or
malformed file falls back to the defaults:

```ini
[search]
# Extra content the `replies` scope searches (names/prompts are unaffected).
sidechains = true    # also search the session's subagent transcripts
thinking   = true    # include the agent's chain-of-thought, not just visible replies
```

`replies` always includes the agent's visible text responses; the two toggles add its
reasoning and its subagents' text on top. It does **not** search the exact commands the
agent ran (`tool_use`) or their output (`tool_result`) — those are far larger and would
need a persistent index.

> **Selecting text from the fzf screen** (e.g. to copy a path out of the preview): fzf
> captures the mouse, so use your terminal's bypass modifier — in **iTerm2**, hold
> **⌥ Option** and drag, then ⌘C.

`quarry ls --tsv` emits `UUID⇥label⇥dir⇥date⇥searchable` and is the machine-readable
counterpart to the normal listing; you can pipe it into your own tools too.

Resume is directory-scoped, so on `enter` the wrapper `cd`s into the session's launch
directory before `exec claude --resume`. The resume happens in the wrapper *after* fzf
exits (fzf prints the selection; the script execs Claude) rather than via fzf's `become` —
with `become` the resumed session renders but never receives keyboard input, because it
doesn't inherit the terminal on stdin. Removed sessions aren't listed (they can't be
resumed).

## `quarry resume`

```
quarry resume [--force] query
```

Continues one session in Claude Code. `quarry fzf` runs this command on `enter`.

- **A local session** resumes in its launch directory: `cd <dir> && claude --resume <uuid>`.
  quarry refuses while the session is open in a live process.
- **An imported session** resumes as a fork. quarry copies its files from the session
  archive into `$CLAUDE_CONFIG_DIR` and runs
  `claude --resume <uuid> --fork-session --session-id <fork uuid>`, so Claude Code
  continues it under a new session ID that quarry picks. The session on the exporting
  machine keeps its ID and stays resumable there. The fork starts in the launch
  directory, or in the current directory when the launch directory is absent on this
  machine. Each resume copies the archived files again when a later import replaced
  them, so the fork continues the latest import.
- **A claude.ai chat** opens in the browser.

**When an imported session can resume.** Claude Code refuses a conversation that another
organization produced. `quarry export` therefore records a SHA-256 fingerprint of the
exporting machine's signed-in organization and of its `ANTHROPIC_BASE_URL`, and
`quarry resume` compares both with this machine's. On a difference the session is view
only: `quarry ls <uuid>` names the reason and `quarry cat` prints the transcript.
`--force` skips the comparison and lets Claude Code decide.

**Forks and their parent session.** Claude Code keeps no reference from a fork's log to
the session it continues. quarry therefore records one for each fork it starts:
`~/.local/share/quarry/forks.json` maps the fork's UUID to its `parent_session`, the UUID
of the imported session. `quarry export` writes the `parent_session` of a fork into the
bundle manifest, and `quarry import` keeps it, so the record follows the fork to another
machine. The detail view shows both directions:

```
$ quarry ls 1b2c3d4e
  Fork of         9f3c1a2e  2026-01-12-debug-flaky-test  (imported from workmac)

$ quarry ls 9f3c1a2e
  Forks           1b2c3d4e  2026-01-14-flaky-test-fix
```

A fork that `claude --resume <uuid> --fork-session` starts outside quarry has no record.

## `quarry export`

```
quarry export [-o FILE] [-f] [-n] [--file-history] session...
```

Packs Claude Code sessions into one `.zip` bundle that `quarry import` reads on another
machine. Each `session` is a UUID, a UUID prefix or a name, resolved as `quarry ls` does,
or a quoted shell glob over UUIDs and names:

```
$ quarry export 2026-01-12-debug-flaky-test
Exporting 1 session to 2026-01-12-debug-flaky-test.zip:
    212K  9f3c1a2e     3 files  2026-01-12-debug-flaky-test
wrote 2026-01-12-debug-flaky-test.zip (61.4 KiB (62,871 B))

$ quarry export '2026-01-*' -o january.zip
```

- **`-o FILE`** names the bundle. Without it, one session gives `<session name>.zip` and
  several give `quarry-sessions-<date>.zip`, both in the current directory.
- **`-f`** overwrites an existing bundle. **`-n`** lists what would be exported and writes
  no bundle.
- **What a bundle holds.** For each session: its log, its subagent logs, and its sidecar
  directory with stored tool output. `--file-history` adds the file-edit snapshots, which
  are copies of the files the session edited. The manifest `quarry-manifest.json` adds the
  host name, the launch directory, the `origin` URL without credentials, the `HEAD` commit
  at export, the two fingerprints, the `parent_session` of a fork, and a SHA-256 of each
  file.
- **Review a bundle before it leaves the machine.** A log holds everything the session
  printed, read and ran. The bundle file is readable by its owner only.

## `quarry import`

```
quarry import <source>...
```

Copies sessions and chats into quarry's own archives. Each `source` goes to the importer
that recognizes its content:

| source | importer | archive |
|--------|----------|---------|
| a `.zip` holding `quarry-manifest.json` | session bundle | `~/.local/share/quarry/sessions/` |
| a claude.ai export `.zip`, an unpacked export folder, or a `conversations.json` | claude.ai data export | `~/.local/share/quarry/chats/` |

Both archives sit under `$XDG_DATA_HOME` when that is set, are owner-only, and belong to
quarry. Import does not write under `$CLAUDE_CONFIG_DIR`. `src/cmd_import.py` keeps one
entry per importer in `IMPORTERS`.

**An item that was imported before** is recognized by its UUID, so a second import of the
same source writes no duplicate. An item is written when it is new or more recent than the
archived copy, and an archived item stays when a later source omits it. Import names each
item it writes on a line of its own and ends with the counts per archive:

```
$ quarry import january.zip
added    9f3c1a2e  2026-01-12-debug-flaky-test
updated  4d5e6f70  2026-01-09-release-notes
/Users/you/.local/share/quarry/sessions: 1 added, 1 updated, 12 unchanged
```

### Session bundles

An imported session is listed, searched and read like a local one. Its directory column
shows the launch directory, then the exporting host:

```
$ quarry ls -l
    212K  Jan 12 11:40  scratch@workmac       2026-01-12-debug-flaky-test
```

The detail view's `Resume` row says whether this machine can resume the session (see
[`quarry resume`](#quarry-resume)). A bundle that carries a later export of a session
replaces the archived copy, and quarry reads an imported session from the archive, so the
listing, the search and the transcript show the latest import. Import checks each file
against the manifest's SHA-256 and refuses a bundle that names a path outside the
session's own archive directory. A resumed log becomes Claude's context, so import bundles
that you exported yourself. `quarry rename` and `quarry export` act on local sessions
only. `quarry rm` removes the copy that a resume placed under `$CLAUDE_CONFIG_DIR` and
leaves the archive as it is.

### claude.ai chats

The source is the account data export, which is the route Anthropic documents for an
individual account:

1. On claude.ai (web or desktop app), open **Settings > Privacy** and click
   **Export data**.
2. Anthropic emails a download link. The link expires after 24 hours.
3. Run `quarry import ~/Downloads/<export>.zip`.

On a Team or Enterprise plan, members see the button once an owner enables "Allow
members to export their own data".

`<export>` is an export `.zip`, an unpacked export folder, or a `conversations.json`.
Anthropic can split one export across several archives; pass them all in one command.

**What it writes.** One file per conversation, `~/.local/share/quarry/chats/<uuid>.json`
(under `$XDG_DATA_HOME` when that is set). Each file holds the export's conversation
object. The directory is owner-only and belongs to quarry. Import does not write under
`$CLAUDE_CONFIG_DIR`.

**Importing again.** Import writes a conversation when it is new, or when its
`updated_at` is later than the archived copy. A conversation you delete on claude.ai
keeps its archived copy. To pick up new chats, request another export and import it.

**In `ls` and `fzf`.** Chats are listed with Claude Code sessions and show `claude.ai`
in the directory column. The detail view shows the rows that apply to a chat, with the
chat's URL in place of the `Resume` command. The `prompts` and `replies` scopes search
chat text, and the `thinking` toggle in `[search]` applies to chats. `quarry cat` prints a
chat's transcript. `quarry rm` and `quarry rename` act on Claude Code sessions only.

```
$ quarry ls -l
    486K  Jan 14 16:20  my-app                2026-01-14-add-dark-mode-toggle
     31K  Jan 13 08:02  claude.ai             Sourdough hydration ratios
```

**Limits.** Search covers message text. Text extracted from attachments is stored in
the archive file and is outside the search scopes. The export leaves out uploaded files
and artifact bodies, so keep the export `.zip` if you want its other contents.

**Backing up.** Your history lives in three directories: `$CLAUDE_CONFIG_DIR/projects`
for Claude Code transcripts, the chat archive for claude.ai chats, and the session
archive for imported sessions. `forks.json` sits beside the two archives.

## Completions

`quarry completions {fish,zsh,bash}` prints a completion script to stdout;
`make install-completions` installs all three. Reliability differs by shell:

- **fish** — installed to `~/.config/fish/completions/quarry.fish`, which fish autoloads.
  Includes **dynamic** completion of session names/UUIDs (via `quarry ls --tsv`).
- **zsh / bash** — static completion of subcommands and flags. The Makefile installs the
  file and prints the one rc line to add (`fpath+=…` before `compinit`, or a `source …`).

## Size metrics

Size is pluggable via the `SIZE_METRICS` registry in `src/claude_sessions.py`; `--size`
and `-S` both read from it. Today the only enabled metric is `log` (log-file bytes on
disk), which is cheap — a `stat()` per file.

A metric declares a `unit` (`bytes`/`tokens`) and whether it's `expensive` (needs the log
parsed). Cheap metrics read a field off `Session`; expensive ones are filled by
`ensure_sizes()` before listing. A `context` metric (latest post-prompt context size) is
wired up and commented out in the registry — uncommenting it enables `--size context` for
the column and `-S` sorting. It's left off by default because, unlike `log`, it must parse
every log just to list.

## Layout

- `bin/quarry` — the entry point: a dispatcher that routes each subcommand to its own
  argument parser. Puts `src/` on `sys.path`.
- `bin/quarry-fzf` — thin shell launcher around `fzf` + `quarry ls`/`quarry rm`/`quarry resume`.
- `src/claude_sessions.py` — shared core: discovery, matching, log analysis, artifact
  listing, config, title templating/generation, and formatting.
- `src/cmd_ls.py`, `src/cmd_cat.py`, `src/cmd_rm.py`, `src/cmd_rename.py`,
  `src/cmd_resume.py`, `src/cmd_export.py`, `src/cmd_import.py` — the `ls`, `cat`, `rm`,
  `rename`, `resume`, `export`, and `import` command implementations.

## Data source

Everything comes from `$CLAUDE_CONFIG_DIR` (default `~/.claude`): `projects/*/*.jsonl` for
the logs, `sessions/<pid>.json` for liveness, and `~/.claude.json` for per-directory
`lastSessionId` pointers (used to surface removed sessions). These are undocumented Claude
Code internals (developed against CLI v2.1.x) and may change; the tool degrades gracefully
when files are missing or unparseable.

claude.ai chats come from the chat archive that `quarry import` fills,
`$XDG_DATA_HOME/quarry/chats` (default `~/.local/share/quarry/chats`). quarry does not
contact claude.ai. Imported sessions come from the session archive beside it,
`$XDG_DATA_HOME/quarry/sessions`. `quarry resume` copies an imported session into
`$CLAUDE_CONFIG_DIR/projects` when it resumes it, which is the one write quarry makes there
besides `quarry rm` and `quarry rename`.

## License

BSD 2-Clause. See [LICENSE](LICENSE).
