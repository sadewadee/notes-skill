# Changelog

## 1.3.0

- Both skills use the vault tools `search` and `related` when the notes MCP has them. `search` ranks notes by meaning and keywords together, matches paraphrases and other languages, filters by folder, type, focus, channel, relevance and date, and hides notes with `validity: superseded` unless `include_superseded` is set; `as_of` answers "what was true on date D". `related` lists the notes linked to a note through links, shared concepts, topics or people, and channel. Servers without these tools keep the `search_query` and `search_simple` workflow, which the skills still describe.
- `search_simple` is described as an exact-term tool: it needs every word to match, so a question in natural language returns nothing.
- `dist/*.skill` rebuilt from the updated skills.

## 1.2.0

- Memory notes carry temporal validity. `remembering-notes` has a new "Validity" section: the frontmatter fields `valid_from`, `updated` and `validity` (`current`, `superseded` or `historical`, plus `superseded_by` and `valid_until` for a superseded note), and the inline fields `[since:: YYYY-MM-DD]` and `[superseded:: YYYY-MM-DD]` for a fact inside a note. Recall skips superseded notes and lines by default, a change of a fact keeps the old line with `[superseded::]` and adds the new one with `[since::]` instead of replacing it, and the search examples can filter on `frontmatter.validity`. The existing `status` field (the lifecycle of a project) is not touched, and `validity` is a separate field.
- The memory mirror writes `valid_from` and `validity` too. It reads the note that is already in the vault before it writes (`vault_read`) and carries over `valid_from`, `validity`, `superseded_by` and `valid_until`, so a rewrite of the note no longer drops them. A note that is new gets `valid_from` from the creation date of the memory file and `validity: current`. The write uses `ifMatch` with the version that was read, so a note edited in between is not overwritten. If the read fails for a reason other than a missing note, the sync fails before it writes.
- The summarizer keeps `[since::]` and `[superseded::]` fields that are in the memory file and does not add new ones.
- `dist/remembering-notes.skill` rebuilt from the updated skill.

Upgrading: nothing to configure. Notes that were mirrored before this version get `valid_from` and `validity` at their next sync; the memory file's creation date is used for `valid_from`, so set it by hand in the vault where the real date is different, and it is kept from then on.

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
