# Changelog

## 1.1.2

- Both skills now say which tools count as the notes MCP: any connected server that exposes the vault tools, under whatever prefix the client gives them, including a gateway that namespaces them (`mcp__<gateway>__obsidian__vault_read`). The vault is treated as unavailable only when no connected server exposes them, so a session that reaches the vault only through a gateway no longer reports it as missing.
- `dist/*.skill` rebuilt from the updated skills.

## 1.1.1

- The hook workers now share a machine-wide cap on concurrent summaries. Each summary is a full `claude -p` process, and the per-file debounce only merges edits of the same file, so a burst of different memory files, or several Claude Code sessions writing at once, started one process per file. `NOTES_SYNC_MAX_WORKERS` (default 2, minimum 1) sets the cap, as lock files `slot-<i>.lock` in `~/.config/notes-skill/locks/`; the operating system frees a slot when its worker ends, so a crash leaves nothing stale.
- A worker that finds no free slot waits and looks again about every 2 seconds. It is a sleeping Python process and runs no `claude` while it waits. It logs `INFO waiting for a worker slot (<n> busy): <path>` once and exits when a newer edit of its file has taken over. `NOTES_SYNC_SLOT_WAIT` (default 3600 seconds) limits the wait: on timeout it logs `WARN slot wait timed out: <path>` and exits without syncing. The next edit of that file, `push` or `sync-all` catches it up.
- `sync-all` and `push` are unchanged. `sync-all --jobs` is its own limit and adds to the running hook workers.
- README: how to turn on auto-update for the marketplace, and how to run a working copy with `claude --plugin-dir`.

## 1.1.0

First public release.

- The MCP endpoint has no built-in default. It is read from the `NOTES_MCP_URL` environment variable or, when that is unset or empty, from the first line of `~/.config/notes-skill/mcp-url.txt` that is not blank and does not start with `#`. Without an endpoint, `login`, `push`, a real `sync-all`, the worker and the hook report that it is not configured and stop. `scan`, `sync-all --dry-run` and `summarize <file> --print` need no endpoint.
- The marketplace is named `notes-skill`, so the install id is `notes-skill@notes-skill`.
- Added the MIT `LICENSE` file.

Upgrading from a local 1.0.x install: set the endpoint once, with `NOTES_MCP_URL` or `mcp-url.txt`. Until then the hook reports that the endpoint is not configured.
