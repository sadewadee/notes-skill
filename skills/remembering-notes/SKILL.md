---
name: remembering-notes
description: "Use whenever the Obsidian notes MCP is connected to remember: recall what the user built, decided, rejected or learned (Memory, Brands) before guessing or asking, and write durable decisions, lessons, status changes and brand rules back. For analysis or advice, analyzing-notes."
---

# Remembering Notes (Obsidian second brain)

The Obsidian vault behind the notes MCP (tools named vault_read, vault_patch, search_query, search_simple, and on some servers search and related, ...) is the user's long-term memory. Chat memory and conversation history are partial; the vault holds the fuller record.

**Which tools count as the notes MCP:** any connected MCP server that exposes these vault tools, whatever prefix the client gives them. A direct connector shows them as `mcp__<server>__vault_read`; a gateway that bundles several servers may namespace them, as in `mcp__<gateway>__obsidian__vault_read`. The arguments are the same either way. When more than one server exposes them, they usually reach the same vault: pick one and stay with it for the session. Treat the vault as unavailable only when no connected server exposes them.

This skill is the **memory** function: recall the user's own record, and write durable knowledge back. Analysis, audits, reviews, critiques, comparisons and advice belong to the **analyzing-notes** skill, which also reads the learning library (YouTube, Concepts). When a request needs both, analyzing-notes does the reading and this skill does the writing afterwards.

**Core principle: search before reinventing, write back before forgetting.** Reading a note costs almost nothing. Re-deriving a decision, repeating a fixed bug, or asking the user something they already wrote down costs a lot. This applies to any topic, not only projects.

Run silently as part of normal work; the user should only notice better answers and a one-line note when something was saved.

## The vault at a glance

| Path | `type` | Owner |
|---|---|---|
| `Memory/Projects/<Project>.md` (or `<Project>/_Overview.md`) | `memory` | **You** read + write |
| `Memory/Infra & Ops/…`, `Memory/Knowledge/…` | `memory` | **You** read + write |
| `Memory/Brands/<Brand>.md` | `brand` | **You** read + write |
| `YouTube/<Channel>/…`, `Topics/`, `Concepts/`, `People/`, `Focus/<Area>.md` | video, topic, concept, person, focus | `yt-brain` worker: read only |
| `Focus/Profile.md` | `profile` | User: edit only on explicit request |
| `Home.md`, `Memory/_Index.md`, `About this vault.md` | dashboard / schema | Don't edit unless asked |

Memory frontmatter: `type: memory`, `project`, `category`, `focus` (list), `status` (lifecycle of the project, e.g. `active`, `paused`, `done`), `tags: [memory, memory/<category>]`, `summary` (one sentence), `valid_from`, `updated` (YYYY-MM-DD), `validity` (`current`, `superseded` or `historical`; see Validity below). `status` and `validity` are different: `status` is where the project stands, `validity` is whether the note's facts still hold.

Memory body sections, in order: `Ringkasan`, `Status terakhir`, `Keputusan & alasan`, `Pelajaran & gotcha`, `Preferensi kerja user`, `Strategi produk`.

Brand frontmatter: `type: brand`, `brand`, `products` (wikilinks to project notes), `focus`, `status` (`draft` until the user confirms it), `tags: [brand]`, `aliases`, `summary`, `valid_from`, `updated`, `validity` (see Validity below).

Brand body sections, in order: `Ringkasan`, `Positioning`, `Voice & copy`, `Prinsip visual`, `Sumber token`, `Arah yang ditolak`, `Celah`. A brand note holds decisions and their reasons, never tokens: hex values, fonts and spacing stay in their source of truth (token file, design system artifact, Canva template), and the note only links to it.

If the vault has new folders or anything here looks out of date, read `About this vault.md` first: it is the schema of record. Treat the folder, section and slug names in this skill as the current layout, not a fixed contract: follow what the vault actually contains, with the same rules (the user's own record is read + write, worker output is read only).

## Validity: what is true now

Memory notes mix facts from different dates. When a service moves, stops or a decision is reversed, the old and the new statement would otherwise sit side by side and a reader could not tell which one holds today. Notes carry their validity in two places.

**Frontmatter** on every note under `Memory/` except the `_Index` and `_Overview` notes, which only carry `updated`:

| Field | Meaning |
|---|---|
| `valid_from` | `YYYY-MM-DD`. When the note's subject or main fact started to be true; if the note does not show it, the date the note was created. |
| `updated` | `YYYY-MM-DD`. Last meaningful content change. |
| `validity` | `current`: describes the present state. `superseded`: a newer note replaces it. `historical`: a finished or closed matter kept for the record (a completed migration, a resolved incident) that no newer note contradicts. |
| `superseded_by`, `valid_until` | Only with `validity: superseded`: `superseded_by: "[[Newer note]]"` and `valid_until: YYYY-MM-DD`. |

**Inline Dataview fields** at the end of a bullet or line, for single facts inside a note:
- `[since:: YYYY-MM-DD]`: the fact became true on that date.
- `[superseded:: YYYY-MM-DD]`: the line stopped being true on that date. The old text stays; the field is appended to it.

Dates are absolute ISO dates. Do not invent precision: when only a month is known, write the first day of that month and say in the text that the day is not known. A bullet that already starts with its date, as in `- (YYYY-MM-DD) <decision>`, still gets the field when a later line replaces it.

**Writing rules**
- Recording a new fact or decision: set `updated` to today. Add `[since:: <date>]` to the bullet when the fact can change later (location, state, number, decision), using the date it became true, not the date you write it.
- A fact changes: never delete or overwrite the old line. Append `[superseded:: <date>]` to it, put the new line next to it with `[since:: <same date>]`, and set `updated`. Only do this when the note itself or the user states both the old and the new state and the date; when unsure, add the new line and leave the old one unmarked.
- A whole note becomes obsolete: set `validity: superseded`, `superseded_by` and `valid_until`, and link the new note in the first lines of the body. A finished matter that nothing contradicts gets `validity: historical`. Do not delete either.
- A new note starts with `valid_from`, `updated` and `validity: current`.

**Mirrored notes** (`Memory/Claude Code/…`, see section 3 below): the hook rewrites the whole note on every sync. It keeps `valid_from`, `validity`, `superseded_by` and `valid_until` from the note that is already in the vault, so those four frontmatter fields can be set by hand and survive the next sync. Inline fields in the body do not survive unless the memory file itself holds them. Record the change of a fact in the curated note under `Memory/Projects/` or `Memory/Infra & Ops/`, not in a mirrored body.

**Reading rules**
- Recall prefers current facts. Skip notes with `validity: superseded` and lines marked `[superseded::]` unless the question is about history or about a past date. To filter, exclude them in `search_query`: `{"!=":[{"var":"frontmatter.validity"},"superseded"]}`. `search` hides them by default (`include_superseded: true` shows them).
- "What was true on date D": use the facts whose `[since::]` or `valid_from` is on or before D and that were not yet superseded on D. With `search`, pass `as_of: D`.
- When you quote a superseded fact, say that it is superseded, give its date, and name the line or note that replaces it.

## 1. Recall

**Trigger it when:**
- The user asks about or works on anything their own record might cover: a project, client, tool, server, idea, past research or decision.
- The user uses historical cues: "kemarin", "waktu itu", "last time", "kita pernah", "inget nggak", "X gimana".
- You are about to guess, say "I don't know", ask the user for context, or treat a topic as new.
- You are stuck, or a past decision, pattern or pitfall could change the approach.
- **Any UI, visual, design or copy work** (screens, landing pages, emails, articles, ads, store listings, support replies): read the brand note in `Memory/Brands/` for that product before producing anything. Follow its voice and visual principles, and never re-propose anything listed under `Arah yang ditolak`. If the product has no brand note, say so in one line and offer to start one.

**Steps:**
1. For a recall that is more than one quick read, say in one short line what you are looking up.
2. **Search by meaning** with `search` when the server has it: `{"query": "<the question in plain words>", "folder": "Memory"}`. It matches paraphrases and other languages and hides superseded notes. Use `related` on a hit to find the notes linked to it. Go on with the steps below for exact metadata filters, or when the server has no `search` tool.
3. **Metadata first** with `search_query` (JsonLogic). Examples:
   - By type and focus: `{"and":[{"==":[{"var":"frontmatter.type"},"memory"]},{"in":["backend",{"var":"frontmatter.focus"}]}]}`
   - Recently updated: `{">=":[{"var":"frontmatter.updated"},"2026-11-01"]}`
   - By tag: `{"in":["memory/web-product",{"var":"tags"}]}`
   - By path: `{"glob":["Memory/Knowledge/*",{"var":"path"}]}`
   - For a known name, `vault_list` on the folder is often fastest.
   - `regexp` is JavaScript: inline flags like `(?i)` throw an error. Use character classes such as `[Dd]ashboard`.
   - Heading targets for `vault_read` and `vault_patch` start at the H1: `["<H1 title>", "Section"]`. Some project notes use a prefixed H1 ("Acme Billing: ..."). Take the path from `vault_get_document_map` instead of guessing it.
4. **Full text** with `search_simple`, 1 to 3 distinctive terms (not common words). Keep to `Memory/` hits; the learning library is analyzing-notes' job.
5. **Start with 2 to 5 hits, then use judgment.** Read more when notes disagree or point to better notes; stop once new notes stop changing the answer. For notes over ~8 KB, read just the needed heading with a targeted `vault_read`.
6. **Answer** first, then the supporting facts with `[[wikilink]]` sources. State the age of time-sensitive facts ("per 2026-09-08"). Prefer current facts and say when you rely on a superseded one (see Validity). Status lines can be stale: verify against code or the live system before acting on them.
7. Nothing relevant: say so in one line and carry on. Never invent vault content.

**Big recall (roughly 10 or more notes):** delegate to a subagent (haiku for plain lookup, sonnet for synthesis). This keeps the main context small. Brief it with the question, the queries to run, and this output contract:
1. **Summary** (200 to 500 words; up to 1000 for a large recall). Shape fits the findings: short answer, sections, comparison or timeline. Keep specifics (names, numbers, error messages, dates). Focus on the problem, the decision and its reason, rejected alternatives and gotchas. No raw excerpts, no pasted search results, no commentary about the search itself.
2. **Sources**, most relevant first: `[[wikilink]]`, `updated` date, one-sentence summary, the heading(s) used, and a status: `Read in detail`, `Read section only`, or `Skimmed` (frontmatter or search snippet only).
3. **For follow-up**: what the main agent could ask next (read one source in full, a neighbouring note, a refined query).

Check the statuses before relying on a claim: anything only skimmed is a lead, not evidence. Read it yourself if the answer depends on it.

## 2. Summarize

- **On request** ("rangkum", "apa status X", "what do I know about Y"): build the answer from the user's own notes, 200 to 1000 words, with sources. For project notes, shape it as Ringkasan / Status / Keputusan / Gotcha.
- **Knowledge worth keeping** (a pattern across projects, a research result, a useful explanation): offer in one line to save it as `Memory/Knowledge/<Title>.md`. Save without asking if the user said "simpan", "catat" or "save".
- A request to analyze, audit, review, advise or learn a topic goes to analyzing-notes.

## 3. Update (capture)

**Claude Code auto-memory is mirrored by a hook.** When this skill ships in the `notes-skill` plugin, every memory file Claude Code writes (`<config>/projects/<slug>/memory/*.md`, except the `MEMORY.md` index) is copied by a PostToolUse hook to `Memory/Claude Code/<Project>/<file>.md` in the vault. Do not copy those files by hand. The mirror is a raw per-fact record; the curated project note in `Memory/Projects/` is still yours to update with the rules below. If the hook reports that it could not sync (not logged in, server unreachable), it says so in a system note: mirror that one file yourself with `vault_write` to the path it names (with `valid_from`, `updated` and `validity: current` in the frontmatter), then tell the user to run the login command it gives.

**Write without asking** when the session produces durable knowledge, on any topic, including decisions the user takes after an analysis:
- A decision and its reason.
- A lesson or gotcha: root cause of a bug, a pitfall, a non-obvious fix, a verified number.
- A status change: shipped, blocked, abandoned, next step agreed.
- A new project, client or area started.
- A working preference the user states.
- A research finding or explanation the user will want again.

**Do not write:** small talk, ideas the user did not adopt, your own suggestions they did not accept, anything already in the vault, raw logs or code dumps, secrets.

**Where it goes:**

| Kind | Target | How |
|---|---|---|
| Current state | `Status terakhir` | Mark the superseded bullet `[superseded::]`, add the new bullet with `[since::]`; about 8 current bullets max |
| Decision | `Keputusan & alasan` | Append `- (YYYY-MM-DD) <keputusan>. Alasan: <alasan>.` |
| Lesson | `Pelajaran & gotcha` | Append |
| Preference | `Preferensi kerja user` | Append |
| Strategy | `Strategi produk` | Append |
| What it is | `Ringkasan` | Only for a new note, or when the current text is wrong |
| Not tied to one project | `Memory/Knowledge/<Title>.md` | New note or append to the closest existing one |
| Positioning, audience, voice, visual rule (with date and reason) | Brand note: `Positioning` / `Voice & copy` / `Prinsip visual` | Append; mark a line the new decision supersedes `[superseded::]` and give the new one `[since::]` |
| A direction the user rejected (visual, copy, component library, feature) | Brand note: `Arah yang ditolak` | Append with the reason |
| Where tokens, logo or templates now live | Brand note: `Sumber token` | Mark the old pointer `[superseded::]`, add the new one with `[since::]` |
| A gap the user fills (e.g. positioning written, palette chosen) | Brand note: remove it from `Celah`, add it to the right section | Replace |

**How:**
1. Find the target note via Recall. If two notes could fit (e.g. `Acme.md` and `Acme (staging).md`), ask once.
2. `vault_get_document_map` to get the headings and `version`.
3. `vault_patch` on the heading with `operation: append`, `rejectIfContentPreexists: true`, `ifMatch: <version>`. Missing heading: `createTargetIfMissing: true`. To change one bullet (for example to append `[superseded::]` to it), use `within` with the right block index, or rewrite that section's content while keeping every existing line.
4. Set frontmatter `updated` to today and apply the inline fields from Validity. Change `summary` only when it has become wrong; change `validity` only as Validity describes.
5. Version conflict: re-read, redo the edit once against the current content.
6. **New note**: copy the frontmatter shape from a sibling note in the same folder and set `valid_from`, `updated` and `validity: current`, then `vault_write` with `ifNoneMatch: "*"`, using the section skeleton above (empty sections can be omitted).
7. **Batch**: write at natural checkpoints (decision made, task finished, end of session), not after every message. One patch per section.
8. **Report** in one line at the end of the reply: `Dicatat: [[Memory/Projects/X]] (Keputusan, Gotcha).`

**Writing style:**
- Indonesian, short plain declarative sentences, matching the existing notes.
- No em-dash.
- Each bullet stands alone: what, why, and a date when time matters.
- **Redact**: no credentials, API keys, tokens, IP addresses, domains, emails, account IDs or absolute paths. Describe them instead ("server staging", "akun rilis").

**Consolidation:** when a section passes ~40 bullets or a note passes ~15 KB, propose merging duplicates and rolling lines marked `[superseded::]` into a dated summary. Rewrite only after the user agrees.

**Never:** delete notes, delete a superseded line, move or rename without a request, edit worker-owned folders, or overwrite a whole note with `vault_write` when `vault_patch` can do it.

## When not to search
- Current code structure: use Grep/Read on the repo.
- Information already in this conversation.
- Before you understand what the task is.

## If the notes MCP is unavailable
Check every connected server first: the tools may be namespaced by a gateway (see the top of this skill). If none exposes them, say in one line that the vault is not reachable and continue. At the end, list what you would have saved so the user can add it later.