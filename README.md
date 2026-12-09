# notes-skill

Claude Code plugin for an Obsidian second-brain vault. It works with a notes MCP server: an MCP server that exposes an Obsidian vault through tools such as `vault_read`, `vault_patch` and `search_query`, with OAuth 2.1 login for the sync hook.

It contains:

| Part | Path | What it does |
|---|---|---|
| Skill | `skills/remembering-notes/SKILL.md` | Recall the user's own record (`Memory/`, `Memory/Brands/`) and write decisions, lessons and status changes back. |
| Skill | `skills/analyzing-notes/SKILL.md` | Ground analysis, audits and advice in the vault's YouTube learning library and apply it to the user's projects. |
| Hook | `hooks/hooks.json` | PostToolUse on `Write`, `Edit`, `MultiEdit`: when Claude Code writes an auto-memory file, queue a background job that mirrors an Indonesian summary of it to the vault. |
| Script | `scripts/notes_mcp.py` | The hook handler, the background worker, the Haiku summarizer, the secret gate and redaction stage, and the `login`, `status`, `push`, `summarize`, `sync-all`, `scan` and `logout` commands. |
| Archives | `dist/*.skill` | The two skills zipped for upload to claude.ai (Settings, Capabilities, Skills). |

## Layout

```
notes-skill/
├── .claude-plugin/
│   ├── plugin.json
│   └── marketplace.json
├── skills/
│   ├── analyzing-notes/SKILL.md
│   └── remembering-notes/SKILL.md
├── hooks/hooks.json
├── scripts/notes_mcp.py
├── tests/test_notes_mcp.py
├── dist/
│   ├── analyzing-notes.skill
│   └── remembering-notes.skill
├── redact-terms.example.txt
├── CHANGELOG.md
└── LICENSE
```

## Install

```sh
claude plugin marketplace add sadewadee/notes-skill
claude plugin install notes-skill@notes-skill
```

Or inside Claude Code: `/plugin marketplace add sadewadee/notes-skill` then `/plugin install notes-skill@notes-skill`. Restart the session so the hook loads.

The skills need the notes MCP tools (`vault_read`, `vault_patch`, `search_query`, ...) to be connected in the session, through the claude.ai "notes" connector or any MCP server that exposes the same vault.

### Auto-update

Claude Code updates plugins from the marketplaces that have auto-update turned on. Turn it on in `/plugin`: Marketplaces, `notes-skill`, Enable auto-update. Or add the marketplace to `~/.claude/settings.json` with the flag set:

```json
{
  "extraKnownMarketplaces": {
    "notes-skill": {
      "source": { "source": "github", "repo": "sadewadee/notes-skill" },
      "autoUpdate": true
    }
  }
}
```

Updates are picked up when Claude Code starts, so restart it to apply one. Claude Code only detects a new version when `version` in `.claude-plugin/plugin.json` (and in the entry of `.claude-plugin/marketplace.json`) changes, so every release must bump both.

### Local development

To try a working copy, start Claude Code with `claude --plugin-dir <path-to-your-clone>` instead of installing the clone from a folder marketplace. That way the installed, auto-updating copy and the development copy do not both run the hook.

## Memory sync hook

The hook does not go through Claude's MCP connection. It calls the notes MCP endpoint directly, so it needs two things, once each: the endpoint URL and its own OAuth login.

**1. Set the endpoint.** The plugin has no built-in endpoint. It reads the URL of your notes MCP server from one of two places. Either export the variable:

```sh
export NOTES_MCP_URL=https://your-server.example/mcp
```

or write the URL to `~/.config/notes-skill/mcp-url.txt`:

```sh
mkdir -p -m 700 ~/.config/notes-skill
echo 'https://your-server.example/mcp' > ~/.config/notes-skill/mcp-url.txt
```

Use the file. A hook only sees an environment variable when Claude Code itself was started with it, so a variable exported in another shell never reaches the hook. In the file, the first line that is not blank and does not start with `#` is the URL. When both are set, `NOTES_MCP_URL` wins. The file lives in the state directory, which is `$NOTES_MCP_HOME` when that variable is set.

**2. Log in.** From a clone of this repository:

```sh
python3 scripts/notes_mcp.py login
```

This registers a client, opens the browser for approval, and stores the tokens in `~/.config/notes-skill/token.json` (mode 0600). The access token is refreshed automatically. When the hook finds that the script is not logged in, the note it adds to the conversation contains the full `python3 "<path>/scripts/notes_mcp.py" login` command for the copy of the script that Claude Code installed, so you do not need a clone for this step. `status` prints the same command when the endpoint is set and there is no login.

What it syncs:

- Project memory: `<config-dir>/projects/<slug>/memory/*.md` goes to `Memory/Claude Code/<Project>/<name>.md`. `<Project>` is the Title Case name of the session's working directory. `<name>` is the memory's frontmatter `name`, or the file stem if it has none, so `[[<name>]]` links between memories resolve in Obsidian. Characters that are illegal in file names or break wikilinks (`\ / : * ? " < > | # ^ [ ]` and control characters) are replaced with a space. Subfolders under `memory/` are kept.
- Global memory: `<config-dir>/memory/*.md` goes to `Memory/Claude Code/_Global/<name>.md`, named the same way.
- `MEMORY.md` (the index) is skipped.
- If two memory files map to the same vault path (the same `name` in one project), `sync-all` writes the first and skips the rest.

### How a memory is mirrored

The vault gets a clean Indonesian summary of each memory, not the raw file. Claude Haiku writes it through a headless `claude -p` call, in the background:

1. **Hook (fast).** After a write or edit of a memory file, the hook reads only the head of the file (for the `name`), checks that an endpoint is configured and that the script is logged in, starts a detached worker process and returns in a few milliseconds. It adds this note to the conversation: `Memory file queued for Haiku summary and sync to the notes vault at <vault path>.` If the endpoint is not configured or the script is not logged in, no worker starts and the note says so. The hook never blocks Claude and never waits for Haiku.
2. **Debounce.** The worker waits 8 seconds. Every worker takes a generation number for its file; when several workers were started by rapid successive edits of the same file, only the newest one goes on and the older ones exit.
3. **Worker slot.** Every summary is a full `claude -p` process, and the debounce only merges edits of the same file, so a burst of different memory files, or several Claude Code sessions writing memories at once, would start one process per file. The surviving worker therefore takes one of `NOTES_SYNC_MAX_WORKERS` slots (default 2), shared by every session on the machine: the lock files `slot-0.lock`, `slot-1.lock`, ... in `~/.config/notes-skill/locks/`. A worker that finds no free slot waits and looks again about every 2 seconds. While it waits it is a sleeping Python process and runs no `claude`. It exits when a newer edit of its file has taken over. After `NOTES_SYNC_SLOT_WAIT` seconds (default 3600) it logs `WARN slot wait timed out: <path>` and exits without syncing; the next edit of that file, `push` or `sync-all` catches it up. The operating system frees a slot when its process ends, even when the process crashes, so there is nothing to clean up. With a slot in hand the worker checks once more that no newer edit has arrived, then takes a lock per vault path, so two Haiku calls never write the same note at once.

   `push` does not use the slots, and neither does `sync-all`: its `--jobs` (default 3) is a limit of its own. A running `sync-all` therefore adds to the hook workers. With the defaults, up to 2 hook workers plus 3 jobs can run `claude` at the same time.
4. **Summary.** The worker runs `claude -p --model haiku --tools "" --strict-mcp-config --no-session-persistence --disable-slash-commands --output-format text` with the summarizer rules as the system prompt and the memory file on stdin. It runs in the state directory (`~/.config/notes-skill`), so no project `CLAUDE.md` is read, and with `NOTES_SYNC_CHILD=1` in its environment. A plugin hook that loads inside that child session sees the variable and does nothing, so there is no recursion. Haiku returns one JSON object: a one-sentence `summary` and a markdown `body` with the sections `## Ringkasan` plus `## Detail`, `## Keputusan & alasan`, `## Pelajaran & gotcha` or `## Preferensi kerja user`, according to the memory type. Rules in the prompt: Indonesian, keep facts, numbers, dates and reasons, leave secrets out, describe IPs, domains, emails, ids, account names and paths generically ("server staging", "akun rilis"), keep `[[wikilinks]]` verbatim, keep inline date fields (`[since:: YYYY-MM-DD]`, `[superseded:: YYYY-MM-DD]`) as written and never add one, no em-dash, no invented facts. The raw text goes to Haiku even when the source file would trip the secret gate: Haiku is the same provider that already saw it in the session, and what must be clean is the output.
5. **Safety net on the output.** The secret gate and the redaction below run on Haiku's summary and body, never on the raw file. If anything trips the gate, the note is blocked and nothing is written. Otherwise the redaction replaces any IP, email, domain, URL, absolute path, id or account name that is left (account names are the local username plus the terms you list, see [Redaction](#redaction)).
6. **Write.** The script renders the frontmatter itself and writes the note under `# <name>`. Before it writes, it reads the note that is already in the vault (`vault_read`) to carry over the validity fields, see below, and it writes with `ifMatch` so a note that changed in between is not overwritten (the sync then fails and a later sync catches up). A note that does not exist yet is simply created. A read that fails for any other reason stops the sync before anything is written. If Haiku fails or returns nothing usable (invalid JSON, empty fields, a failing exit), the call is retried once; after that nothing is written. There is no fallback to the raw body.

The worker reports to `~/.config/notes-skill/sync.log` only (status, category and path, never content): `OK mirrored <vault path>`, `WARN blocked <path>: contains <category>`, `ERROR sync failed: <reason> -> <vault path>`, `INFO superseded by a newer edit: <path>`, `INFO waiting for a worker slot (<n> busy): <path>` (once, when a worker starts to wait), `WARN slot wait timed out: <path>`. A failed or blocked sync is therefore not reported in the conversation; check the log, and fix the cause (a login, a secret in the summary) before running `push <file>`. One Haiku call takes about 25 to 35 seconds.

The note frontmatter is rendered by the script: `type: memory`, `project`, `category: claude-code-memory`, `memory_type`, `source`, `redacted: true`, `summarized_by: <model>`, `tags`, `aliases`, `summary`, `updated`, `valid_from`, `validity`. `aliases: ["<file stem>"]` is added only when the file stem differs from `<name>`, so older links by file stem still show up in Obsidian search. `redacted: true` is on every note and says that the content went through the redaction stage below. The file is read from disk when the worker runs, so the vault holds the version from the last edit.

`valid_from` and `validity` say when the facts of a note started to hold and whether they still do. Because the whole note is rewritten on every sync, they are added at write time from the note that is already in the vault: `valid_from`, `validity` (`current`, `superseded` or `historical`) and, for a superseded note, `superseded_by` and `valid_until` are carried over unchanged, so a value set by hand or by the `remembering-notes` skill is not lost. A note that is new gets `valid_from` from the date the memory file was created (its modification date on a system that does not record creation dates, today when neither is known) and `validity: current`. A value that is not usable (not a date, not one of the three words) falls back to those defaults, and a `valid_from` in the future is clamped to today. Inline date fields that are in the memory file stay in the summary; the summarizer is asked not to add any.

Environment variables for the summarizer:

| Variable | Default | Meaning |
|---|---|---|
| `NOTES_SYNC_MODEL` | `haiku` | Model passed to `claude --model`; also written to `summarized_by`. |
| `NOTES_SYNC_CLAUDE_BIN` | search | Path of the `claude` executable. Without it the script uses `PATH`, then `~/.local/bin/claude`, `~/.claude/local/claude`, `/opt/homebrew/bin/claude` and `/usr/local/bin/claude`, because hooks can run with a minimal `PATH`. |
| `NOTES_SYNC_DEBOUNCE` | `8` | Seconds a worker waits for further edits of the same file. |
| `NOTES_SYNC_MAX_WORKERS` | `2` | Most hook workers that run a summary at the same time, counted over every Claude Code session on the machine. Each summary is a full `claude -p` process, so the cap keeps a burst of memory writes from starting one per file. Minimum 1; a value that is not a whole number falls back to 2. The other workers wait for a free slot. `sync-all` is not counted, see [How a memory is mirrored](#how-a-memory-is-mirrored). |
| `NOTES_SYNC_SLOT_WAIT` | `3600` | Seconds a worker waits for a free slot. After that it logs `WARN slot wait timed out: <path>` and exits without syncing. `0` means do not wait. A value that is not a number falls back to 3600. |
| `NOTES_SYNC_CHILD` | unset | Set to `1` by the script in the summarizer's environment. A hook that sees it exits without doing anything. |
| `NOTES_SYNC_REDACT_TERMS` | unset | Comma-separated account names or handles to replace with `[akun]`. Merged with the local username and with `redact-terms.txt`. |

The summarizer uses the Claude Code login of the environment it inherits (`CLAUDE_CONFIG_DIR` included). `claude --bare` is not used because it only accepts an `ANTHROPIC_API_KEY`.

If the sync cannot even be queued (no endpoint is configured, the script is not logged in, or the worker process could not be started), the hook never blocks Claude. It adds a note to the conversation with the reason and the vault path, tells Claude to retry with the `push` command once the cause is fixed (not to write the raw file content to the vault by hand), and logs the failure to `~/.config/notes-skill/sync.log`.

When no endpoint is configured (`NOTES_MCP_URL` is unset or empty and `mcp-url.txt` is missing, unreadable or holds no URL), the hook checks that before it checks the login. The note says `notes MCP endpoint is not configured` and names both ways to set it, the `NOTES_MCP_URL` variable and the full path of `mcp-url.txt`; no worker starts. The other commands that talk to the vault stop for the same reason, before any Haiku call is spent and without writing anything: `push` exits 1, a real `sync-all` reports a failure and exits 1, and the worker logs `ERROR sync failed: notes MCP endpoint is not configured ...`. `login` exits 1 without a network call, `status` prints the same message and exits 1, and a token refresh counts as failed without sending a request. `scan`, `sync-all --dry-run` and `summarize <file> --print` need no endpoint.

### Secret gate

Every note goes through the secret gate before it is written, and before any call to the vault. The gate runs on Haiku's summary and body (the output of the summarizer), plus once more on the rendered note, because the memory type reaches the frontmatter without passing through Haiku. `scan` runs the same gate on the raw source file, as a preview. A note that matches is blocked: it is never written to the vault, whether by the hook's worker, `push` or `sync-all`. The gate fails closed, so the patterns lean towards blocking; a skipped note costs little, a leaked secret costs a lot.

The categories, in the order they are checked:

- `private key`, `certificate`, `PEM block`: any `-----BEGIN ...-----` armor.
- `credential URL`: `scheme://user:password@host` and database DSNs. A masked password (`***`, `...`) still blocks, and so does token-like or masked user info (`scheme://...@host`). Only a template slot (`<password>`, `${DB_PASS}`) is exempt.
- `GitHub token`, `API key (sk-)`, `Slack token`, `AWS access key`, `Google API key`, `JWT`, `webhook URL`, `Telegram bot token`, `vendor API token`: well-known token formats.
- `bearer token`: `Authorization: Bearer <token>` and `Basic <base64>` headers with a real-looking value.
- `credential CLI flag`: `-p<secret>`, `--password <secret>`, `--token <secret>`, `-u user:secret`, `sshpass -p`.
- `credential assignment`: a secret-named key (`password`, `passwd`, `pwd`, `secret`, `token`, `api_key`, `access_key`, `private_key`, `auth`, ... including camelCase and `DB_PASSWORD`-style names) followed by a value, with `:`, `=`, `=>`, `|`, whitespace or `is` between them.
- `credential pair`: a machine-generated `user:password` pair.
- `key/token blob`: a random-looking token of 32 or more characters (hex or base64-like) on a line that talks about a key, token or secret.

Prose that only mentions these words does not match (`the password field`, `token refresh`, `Auth: Better-Auth`), and neither do placeholders (`<redacted>`, `***`, `xxxx`, `${TOKEN}`, `$TOKEN`, `changeme`, `process.env.X`), `git@github.com:org/repo`, `-p 8080:80`, or values that are plain identifiers or environment variable names.

When a file is blocked:

- The worker logs `WARN blocked <path>: contains <category>` to `sync.log`; the conversation is not told, because the hook has returned long before Haiku answers. No vault call is made.
- `push <file>` prints `Memory file not mirrored to the notes vault: it contains <category>. Secrets are never synced. Remove the secret from the memory file to have it mirrored.` on stderr and exits 3.
- `summarize <file> --print` prints only `blocked (<category>)` and exits 3.
- `sync-all` prints `blocked (<category>): <vault path>` and counts the file in the `N blocked` part of its summary line. It then continues with the next file.
- The log (`sync.log`) records only the category and the path of the memory file relative to its `memory/` directory, never the matched text. If the memory `name` itself holds a secret, the vault path printed for the blocked file is built from the file stem instead.
- A secret in the source file does not block it by itself: the file still goes to Haiku, which is told to leave secrets out. When the source trips the gate but the summary is clean, the note is written and the log gets `WARN source <path> holds <category>; only the gated, redacted summary was mirrored`, so that you can remove the secret from the local memory file.

### Redaction

A note that passes the gate is redacted inline before it is written. The redaction covers the frontmatter `name`, the file stem, the `summary` and the body (both as written by Haiku), code blocks included. Each match is replaced by a short label:

| Kind | Matches | Replacement |
|---|---|---|
| `ip` | IPv4 addresses (all four-part addresses with octets up to 255, with optional `/prefix` or `:port`; loopback and `0.0.0.0` too) and IPv6 addresses | `[ip]` |
| `email` | email addresses | `[email]` |
| `domain` | URLs (`scheme://...`) and bare host names whose last label is in a TLD allow-list (`com`, `net`, `org`, `io`, `dev`, `internal`, `local`, ...) | `[url]`, `[domain]` |
| `path` | absolute paths under common roots (`/home`, `/Users`, `/root`, `/opt`, `/srv`, `/var`, `/etc`, `/mnt`, `/data`, ...), `~/` paths, Windows drive paths and `-Users-name-...` slugs | `[path]/<last component>` |
| `id` | UUIDs, numbers of 10 or more digits, 21-character random ids (Dokploy style), and hex strings of 32 or more characters | `[id]` |
| `account` | account names and handles: the local username, the terms in `NOTES_SYNC_REDACT_TERMS` and the lines of `~/.config/notes-skill/redact-terms.txt` (see below) | `[akun]` |

Things that look similar are kept: three-part versions and `v`-prefixed versions (`1.2.3`, `v1.2.3`), file names (`notes_mcp.py`, `package.json`, `app.dev.js`), times (`12:30`), `::`, calendar timestamps (`YYYYMMDDHHMM[SS]`), URL paths such as `/api/v1/users`, relative paths, and the text of `[[wikilinks]]`. URLs count under `domain` in the replacement counts. The redaction is idempotent: running it on its own output changes nothing.

#### Account names

The prompt tells Haiku to describe account names generically, but a model does not always obey, so the script also replaces them itself. This runs in the same stage as the other kinds, so it covers the Haiku summary and body, the regex-only `scan` view, the memory `name` and file stem (and with them the vault file name and the `# <name>` heading), the subfolders under `memory/` and the project folder name derived from the working directory. The terms come from three sources, merged, de-duplicated without regard to case and tried longest first:

- The local username: the basename of the home directory and the login name (`getpass.getuser()`). Names shorter than 3 characters and the generic `root`, `admin`, `user`, `ubuntu`, `home` and `guest` are skipped.
- `NOTES_SYNC_REDACT_TERMS`, a comma-separated list.
- `redact-terms.txt` in the state directory (`~/.config/notes-skill/`, or `$NOTES_MCP_HOME`): one term per line, blank lines and lines that start with `#` are ignored. [`redact-terms.example.txt`](redact-terms.example.txt) shows the format.

Matching is case-insensitive and by whole token. Letters, digits, `_`, `.` and `-` belong to a token, so with the term `alice`, `malice`, `alice_bot`, `alice-bot` and `alice.md` stay as they are (list `alice-bot` as a term of its own to hide it too), while `Alice`, `(alice)`, `@alice` and a handle at the end of a sentence (`ask alice.`) match. `/` is a boundary, so a GitHub `owner/repo` becomes `[akun]/repo`. Text inside `[[wikilinks]]` is not changed, and neither are the frontmatter keys, which the script writes itself. If `redact-terms.txt` exists but cannot be read, the sync fails instead of writing a note that was meant to be cleaned.

`scan` reports how many replacements each kind would make in the raw source file, without printing the replaced text. `summarize --print` reports how many replacements the redaction made in the summary.

### Commands

```sh
python3 scripts/notes_mcp.py status              # endpoint configured? logged in? token expiry
python3 scripts/notes_mcp.py push <memory-file>  # summarize and sync one file now (exit 3 if blocked)
python3 scripts/notes_mcp.py summarize <memory-file> --print  # preview the note, write nothing
python3 scripts/notes_mcp.py scan                # regex only: report blocked / redacted / clean, no network
python3 scripts/notes_mcp.py scan --config-dir DIR  # same, for one Claude Code config directory
python3 scripts/notes_mcp.py sync-all --dry-run  # list what a full backfill would write
python3 scripts/notes_mcp.py sync-all            # backfill every existing memory file (3 Haiku calls at a time)
python3 scripts/notes_mcp.py sync-all --jobs 5 --limit 20 --config-dir DIR
python3 scripts/notes_mcp.py logout              # delete the stored tokens
```

`summarize <file> --print` runs the pipeline up to the finished note and prints it to stdout. Nothing is written to the vault, and neither a login nor an endpoint is needed. It still calls Haiku, so it takes about half a minute. A line on stderr says which model ran, whether the source file tripped the gate, and what the redaction replaced in the summary. If the summary is blocked, only `blocked (<category>)` is printed and the exit code is 3. Use it to judge the summary quality before a backfill.

`push <file>` runs the same pipeline and writes the note. It checks the endpoint and the login before it spends a Haiku call.

`sync-all` plans the files first (the vault path depends on each file's `name`), then summarizes them with up to `--jobs` Haiku calls at a time (default 3) and writes each note. `--limit N` stops the plan after N files. When the endpoint is not configured or the script is not logged in, it fails before the first Haiku call; on an authentication error during the run it stops submitting new files. A full backfill is slow: with the default of 3 jobs, expect about ten seconds per file. A real run prints `ok   <vault path>`, `blocked (<category>): <vault path>`, `FAIL <vault path>: <reason>` or `skip (same vault path ...)` for each file, in completion order, and ends with `<n> mirrored, <n> failed, <n> skipped, <n> blocked`.

`sync-all --dry-run` and `scan` read local files only. They make no Haiku call and no network call, and need neither an endpoint nor a login. `sync-all --dry-run` prints `plan: <vault path>`, `plan (source flagged: <category>): <vault path>` (the file still goes to Haiku; the verdict that counts is on its output) or `skip (same vault path ...)` for each file, and ends with `<n> planned, <n> failed, <n> skipped, 0 blocked`.

`scan` is the regex-only view of the raw source files. It prints one line per memory file, then a summary:

```
clean: <vault path>
redacted (<n> replacements: ip=<n> email=<n> domain=<n> path=<n> id=<n> account=<n>): <vault path>
blocked (<category>): <vault path>
<n> files: <n> clean, <n> redacted, <n> blocked, <n> failed
blocked categories: <category>=<n>, ...
replacements: ip=<n> email=<n> domain=<n> path=<n> id=<n> account=<n>
```

There is also an internal `worker <file> [--cwd DIR]` command, which is what the hook starts. Do not run it by hand; use `push`.

Environment settings: `NOTES_MCP_URL` (the endpoint; it has no default, and when it is unset or empty the first line of `mcp-url.txt` that is not blank and not a `#` comment is used), `NOTES_MCP_HOME` (the state directory: token, log, lock, `mcp-url.txt` and `redact-terms.txt`, and the summarizer's working directory), `CLAUDE_CONFIG_DIR` (Claude Code config directory), and the `NOTES_SYNC_*` variables above.

### Security

Secrets are never synced. The raw memory file is sent to Claude Haiku (the same provider that already handled it in the session) so that it can be summarized; the vault only ever receives Haiku's output after the secret gate and the redaction have run on it. If the output trips the gate, nothing is written. Mirroring a note does not delete anything from the vault: a note that an older version of this script wrote (a raw copy) stays in the vault until it is removed there by hand, and the next sync of the same memory overwrites it with the summary. Run `scan` to see which local memory files hold a secret or an identifier: those are the files whose summaries depend most on Haiku following the rules.

The summarizer call has no tools and no MCP servers (`--tools ""`, `--strict-mcp-config`), so text inside a memory file cannot make Haiku act; the worst a hostile memory can do is produce a bad summary, and that summary goes through the same gate and redaction. The safety net is pattern-based: a secret in an unusual shape, or an account name that is not in your term list (see [Account names](#account-names)), can still pass, and the quality of the generic descriptions depends on the model. Use `summarize --print` to spot-check.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

The tests use a local fake MCP and token server and a fake `claude` executable (a small script written to a temp directory and pointed to by `NOTES_SYNC_CLAUDE_BIN`); they make no network calls and never run the real `claude`.
