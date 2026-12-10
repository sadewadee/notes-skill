---
name: analyzing-notes
description: "Use for analysis, audits, reviews, critiques, comparisons, plans, design or architecture advice and how/why questions when the Obsidian notes MCP is connected: ground the answer in the vault's YouTube learning library and apply it to the user's own projects and brands."
---

# Analyzing with Notes

The Obsidian vault holds two kinds of knowledge. The **learning library** (`Concepts/`, `YouTube/` video notes, `Topics/`, `Focus/<Area>.md`) is what experts teach, curated by the `yt-brain` worker against the user's focus profile. The **own record** (`Memory/`, `Memory/Brands/`) is what the user built, decided and rejected. This skill turns both into analysis.

**Core principle: answer from the library, applied to the user's reality.** Generic advice is the failure mode. The user curated this library on purpose; if it covers the topic, they want its version, applied to their project, not a textbook answer.

The companion skill **remembering-notes** handles memory: recalling the own record in depth and writing decisions back. This skill reads both sides; it writes only reusable analysis to `Memory/Knowledge/`.

## When to use
- Audit, review, critique, evaluate, analyze, compare, plan, design, improve, "gimana sebaiknya", "kenapa", "bagus nggak", "apa yang kurang".
- Any question in a focus area: ui-ux, seo, backend, saas-erp, llm-orchestration, data-driven (check `Focus/Profile.md` for the current list).
- Learning a topic ("jelasin", "ajarin", "apa itu"): synthesize across sources rather than summarizing one video, and note where channels disagree.
- Before giving advice from your own general knowledge on a topic the library might cover.

**Scale to the question:** a one-line answer needs one concept note or one video; an audit, plan or comparison needs several. Skip this skill for questions about the user's own state ("apa status X": remembering-notes) or pure mechanics (a typo, a command).

## Workflow

### 1. Frame
State in one line what is being analyzed, what decision it serves, and which focus area(s) it touches. Pick the lens the user wants for that kind of work:
- UI/UX: Steve Jobs (vision, simplicity, ruthless focus, saying no, care for unseen details).
- Code, architecture, technical review: Linus Torvalds (blunt, substance first; call out bad design and needless complexity). Engineering rules: KISS over DRY, rule of three before abstracting, make it work, make it right, make it fast.
- Positioning, marketing: Seth Godin (smallest viable audience, remarkable, tribes, permission).
- Copy: Joseph Sugarman (slippery slide, curiosity), Paul Graham (plain and true), Julian Shapiro (hooks, clarity, concision).

### 2. Library (what experts teach)
1. If the notes MCP has a `search` tool, start there: `search` with the question in plain words (any language) and `folder: "YouTube"` or `folder: "Concepts"`, plus `focus`, `channel` or `min_relevance: 2` when they narrow it. It ranks by meaning and keywords together, so you do not need the exact wording. Then call `related` on the best one or two hits to find the videos and concepts linked to them. Use the steps below to go deeper or when the server has no `search` tool.
2. Translate the question into 3 to 6 English concept names (a dashboard audit, for example: Heuristic Evaluation, Usability Heuristics, Severity Rating, Visual Hierarchy, KPI Card, Preattentive Features). `vault_list` on `Concepts/` once per session, then read the matching concept notes: their `Mentions` section lists the relevant videos with a one-line takeaway each.
3. Find videos directly: `search_query` with `{"and":[{"==":[{"var":"frontmatter.type"},"youtube-video"]},{">=":[{"var":"frontmatter.relevance"},2]},{"regexp":["[Dd]ashboard|[Hh]euristic|[Aa]udit",{"var":"path"}]}]}`. Add `{"in":["ui-ux",{"var":"frontmatter.focus"}]}` to stay inside one focus area.
4. For broad questions, read the `Paling relevan (skor 3)` section of `Focus/<Area>.md`.
5. Read the video notes' `Key points` and `Actionable ideas` (document map first; the H1 is the video title). When sources overlap, prefer relevance 3, then newer videos. Open a transcript only for exact wording.
6. **Thin or stale library**: if nothing fits, or only old sources on a fast-moving topic, say so in one line, then supplement with web search and label it apart from vault knowledge. If the gap matters to a focus area, suggest a channel or video for `yt-brain` to add.

### 3. Context (the user's reality, read only)
- Find the project and brand notes with `search` and `folder: "Memory"` when the server has it. Superseded notes are hidden by default; set `include_superseded: true` only for questions about history.
- The project notes for whatever is being analyzed: decisions, constraints, gotchas, owner complaints.
- The brand note in `Memory/Brands/` for any UI, visual or copy work. Never recommend anything listed under `Arah yang ditolak`; if a recommendation conflicts with a brand rule, say so and let the user decide.
- `Memory/Knowledge/`: prior research on the same topic. Build on it instead of redoing it.

### 4. Method
If the library teaches a method for this kind of task (Heuristic Evaluation, Technical SEO Audit, Competitor Analysis, Impact-Effort Matrix, Event Storming, and so on), follow its steps and name it. For audits: define the tasks to evaluate, then log each finding with the principle it breaks, a severity, and a recommendation.

### 5. Answer
Answer first. Then three parts:
1. **Apa kata sumber**: the principles, naming the channel and linking the video note with `[[wikilink]]`.
2. **Penerapan**: how they apply to this project or brand, concretely (screens, tables, endpoints, pages), citing the project notes.
3. **Konflik dan celah**: where sources disagree, where they clash with the user's own rules or tools, and what you could not verify.

Be honest about evidence: separate what the library says, what the notes say, and your own inference. If you have not seen the thing being analyzed (screens, code, live site), say so and name what you need to finish the job. End with one concrete next step.

### 6. Hand-off
- Decisions the user makes from the analysis are written back by remembering-notes' Update rules (`Keputusan & alasan`, brand note sections).
- Reusable analysis (a checklist, a framework applied, a research synthesis): offer in one line to save it as `Memory/Knowledge/<Title>.md`; save without asking if the user said "simpan", "catat" or "save". Indonesian, no em-dash, sources as wikilinks, redact credentials, IPs, domains, emails and IDs.

## Vault mechanics
- `regexp` in `search_query` is JavaScript: inline flags like `(?i)` throw an error. Use character classes such as `[Dd]ashboard`.
- Heading targets start at the H1: `["<H1 title>", "Section"]`. Get the path from `vault_get_document_map` instead of guessing.
- `search_simple` needs every word to match, so a question in natural language returns nothing; use it for one exact, distinctive term only. A broad term ("dashboard") matches hundreds of files. Search the library and the own record with separate queries (or separate `folder` values in `search`) so one never crowds out the other.
- Start with a handful of notes per side and read more when sources disagree or the task is big; stop once new notes stop changing the answer.
- Big analyses (roughly 10 or more notes, or long transcripts): delegate the reading to a subagent (haiku for lookup, sonnet for synthesis). Brief it with the question, the concept names and queries to run, and this output contract:
  1. **Summary** (200 to 500 words; up to 1000 for a large analysis), split into what the library teaches and what the user's own notes say, never mixed. Keep specifics (principles, numbers, method steps, owner decisions). No raw excerpts, no pasted search results, no commentary about the search itself.
  2. **Sources**, most relevant first: `[[wikilink]]`, type (video, concept, project, brand, knowledge), channel and `relevance` for videos, date, one-sentence takeaway, the section(s) used, and a status: `Read in detail`, `Read section only`, or `Skimmed` (frontmatter, Mentions line or search snippet only).
  3. **For follow-up**: what the main agent could ask next (a transcript for exact wording, a related concept, a neighbouring video, a refined query).

  Check the statuses before building the answer on a source: anything only skimmed is a lead, not evidence. Read it yourself if a recommendation depends on it.
- Never edit `YouTube/`, `Topics/`, `Concepts/`, `People/` or `Focus/`: they belong to the `yt-brain` worker.
- If the vault or the folders here look different, read `About this vault.md` and follow what the vault actually contains.
- The notes MCP is any connected server that exposes the vault tools (`vault_read`, `vault_list`, `search_query`, `search_simple`, and on some servers `search` and `related`, ...), under whatever prefix: a direct connector (`mcp__<server>__vault_read`) or a gateway that namespaces them (`mcp__<gateway>__obsidian__vault_read`). If several expose them, use one for the whole analysis.
- If no connected server exposes them, say so in one line and answer from general knowledge, labelled as such.