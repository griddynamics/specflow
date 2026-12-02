---
type: Design
title: "Graph gap answers"
description: "Severity, routing and gates, the question card, clarifications, edits and placement, the clarifications document, applying answers, AI answers, revert and dismissal"
status: stable
tags: [graph, gap]
---
# answers.md: severity, routing, the question card, clarifications, edits, placement, applying, AI answers, revert and dismissal

A checked report ([investigation.md](investigation.md)) becomes a gap with options. This file says who
answers it, what a person sees, how an answer becomes a `Clarification` and corpus text, how answers are
applied through an update build, and how AI answers, reverts and dismissals work. What happens when a
source document changes after an answer is in [reconcile.md](reconcile.md); statuses and the close check are
in [lifecycle.md](lifecycle.md).

One rule runs through the whole file: **gap never edits the spec graph**. An answer is recorded as a
`Clarification` node and, for its text, as amendment rows. The text enters the spec only when the corpus
reader hands it to a normal update build, which extracts it like any other document text.

## Severity

The investigator proposes a severity; code accepts it, or lowers it when the report's evidence does not
support it (a gap that touches no planned node is never `blocker`). The four levels:

| Severity | Meaning | Who answers | Graph | Effect on the plan |
|---|---|---|---|---|
| `blocker` | The affected part cannot be built without a decision | A person, always | `Gap` node | Tasks that implement a node the gap is `ABOUT` cannot be claimed while it is open ([lifecycle.md](lifecycle.md) "Plan link") |
| `major` | Building it means guessing behaviour users will see | A person, with the recommended option preselected | `Gap` node | Shown in task and story briefs and on stories |
| `minor` | A local detail the text already implies | AI when every gate holds, otherwise a person | `Gap` node | Shown in briefs |
| `info` | Worth knowing, nothing to decide | No one | A `gap_note` row only | None |

Severity rules applied by code after the report is checked:

| Rule | Effect |
|---|---|
| No `ABOUT` or `IMPACTS` node is implemented by a plan task, and the run has a plan | `blocker` becomes `major` |
| The gap is `ABOUT` only out-of-scope nodes (`in_scope` `no`) | Any severity becomes `info` |
| Kind `contradiction` between two stated lines with different numbers | At least `major` |
| A development gap that blocks its task | At least `major`; `blocking` `yes` holds the reporting agent's claimed story regardless of severity ([lifecycle.md](lifecycle.md) "Development gaps") |
| The report's severity is `info` | Written as a `gap_note`; no node, no options |

## Routing

Routing is code, not a model. The model proposes the severity and the evidence for each gate; code reads
the thresholds from `routing` in [gap-rules.yaml](gap-rules.yaml) and decides the route (`ask` or `ai`).

```
route(gap):
  if severity == info:                      -> gap_note (no route)
  if severity in (blocker, major):          -> ask
  if kind not in routing.ai_kinds:          -> ask
  if origin != analysis:                    -> ask      # a person sees what an agent or a person asked
  if the gap is already in the graph:       -> ask      # only a run's new gap is answered by AI
  if any gate fails:                        -> ask
  if run.ai_answers >= limits.ai_answers_per_run
     or run.ai_touched_nodes / spec_nodes >= limits.ai_answers_max_node_share:
                                            -> ask      # the valve
  otherwise                                 -> ai
```

`routing.ai_kinds` is `missing`, `ambiguous` and `inconsistency`. AI never answers `contradiction` (choosing
a side is a decision), `open_question` (the authors asked a person), or `assumption` (only a person can
confirm one). The one exception is a pointer: when the investigation finds that the spec already answers
the gap, the route is `ai` with mode `pointer` for any kind except `contradiction`, because nothing new is
decided ("Pointer answers" below).

### Gates

| Gate | Holds when | Evidence |
|---|---|---|
| Entailed | The recommended option follows from text already in the spec | At least one basis quote on the recommended option, found in its fragment |
| Local | The gap's `ABOUT` and `IMPACTS` nodes together number at most `local_max_nodes` (5), in at most `local_max_areas` (1) work area or owning module | Counted from the checked report |
| Consistent | No stated line says otherwise | The second check found no contradicting line ([investigation.md](investigation.md) "Second check") |
| Confident | The second check agrees with confidence of at least `min_confidence` (0.85) | The second check's answer |

Every gate result is stored on the gap's `gap_event` "routed" entry, so a person can see why AI answered or
why it did not: the route, its mode (`pointer` or `ai`), the reasons, `gates` (each gate's result) with the second
check's `confidence`. The reasons a gap went to a person: `severity`, `kind`, `origin`, `existing`,
`ai_answers_off`, `gate_entailed`, `gate_local`, `gate_consistent`, `gate_confident`,
`ai_judge_failed` (the second check's call failed; the gap is asked, never deferred), `ai_limit` (the valve),
`gates_off` (no gates were looked at), `amendments_unavailable` (the run had no `Amendments` port to write the
answer); an AI answer has `gates_hold`, a pointer `pointer_confirmed`.

How the shipped route of a site decides (`steps/route.py`):

| Rule | Detail |
|---|---|
| Who gets a second check | The check of a site asks the second check of an AI answer (prompt `gap.judge.1.ai_answer.1`) only for a new gap (no gap in the graph has its signature, and the site joined none) of severity `minor` whose kind and whose seeds' kinds are all in `routing.ai_kinds` (a report cannot relabel a stated question, an assumption or a contradiction seed into an AI kind; reason `kind`), while `GapSettings.ai_answers` is on, whose recommended option has edits and a basis quote and whose local gate holds; every other gap is routed without a model call. A site with a contradiction seed gets no pointer either |
| Origin | The origin of a site's primary seed: `person` or `development` for a raised gap's own seed (reason `origin`); such sites always join their gap, and the record writes an AI answer only for a site that joined no gap |
| A resumed run | A site that was routed but not recorded is recorded from its stored artifact; an AI route is demoted to `ask` when `GapSettings.ai_answers` is now off or the kind is no AI kind |
| Entailed | The recommended option has edits and kept at least one basis quote through the checks (a quote not found in its shown, active fragment is dropped) and the second check answered `entailed` |
| Local | `ABOUT` and `IMPACTS` together at most `local_max_nodes`; their spine owners (the roots of the ontology's spine paths) at most `local_max_areas`; a node with no owner adds no area |
| Order under the valve | The order the sites are investigated in (deferred sites first, then rank score, then site id), as each is routed; the counters cover the whole run, a resumed run counting the AI answers its stored sites made; pointers are not counted |
| Share | Checked before each AI answer: the nodes the run's earlier AI answers touch, over the project's spec nodes (the snapshot's), must be below `ai_answers_max_node_share`. The answer that crosses the share is the last; a run's first AI answer is never stopped by the share |

### The valve

Per run, AI answers at most `ai_answers_per_run` gaps (20), and the nodes those answers touch (`ABOUT` and
`IMPACTS`) are at most `ai_answers_max_node_share` (5 %) of the project's spec nodes. Both are running counters: the
run records its sites one by one, and each AI answer counts as its site is routed. Gaps over the valve are
routed `ask`, with the reason "AI answer limit reached" (`ai_limit`) in their event, and show in the inbox like
every other new question. The valve protects a project from a run that would rewrite much of its spec without anyone
looking.

## The question card

Every open gap of route `ask` reaches people as one card with the parts below. The chat channels render it in
their own way — the Slack bot posts the question in the project's channel and takes the answer in its thread
([../../slack/gap-answering.md](../../slack/gap-answering.md)), the Jira channel posts it as a comment on the plan's
sub-task ([../../jira-sync/gaps.md](../../jira-sync/gaps.md)), the Linear channel as a sub-issue
([../../linear/gaps.md](../../linear/gaps.md)) — and the MCP server serves it as the form of the `answer_gap`
elicitation ([../../mcp-server/tools.md](../../mcp-server/tools.md) "answer_gap"). The channels take the questions
in the service's order: severity, then reach (the number of plan tasks behind the `ABOUT` and `IMPACTS` nodes),
then age. Every new question of a run shows at once: no run holds any back (FR-GRTE-06).

| Part | Content | Source |
|---|---|---|
| Chips | Severity, kind, origin (found by analysis, reported by a coding agent, raised by a person), the stories behind it | `Gap` properties; trace from `ABOUT` to plan tasks |
| Title | One line, at most 160 characters | `Gap.title` |
| Question | What has to be decided, as a question | `Gap.question` |
| Why | Why this is a gap and what depends on it | `Gap.why` |
| Affected nodes | One chip per `ABOUT` node and per `IMPACTS` node, marked as such, each opening the node view | Graph |
| Quotes | Each witness line with document, section and line numbers | `CITES` |
| Options | 2 to 4 offered answers; exactly one marked **Recommended** and preselected for `major`; each with label, detail and a preview of its edits | `gap_option` rows |
| Other | A free-text answer of the person's own | Always offered |
| Placement | "Amend the source section" or "Clarifications document"; preset from the option's edits; the person may switch | Option edits |
| Answer | An option (a channel reply names its letter) or the person's own text; a development gap that blocks a coding agent's task applies at once; a staged answer is replaced by answering again ("Changing an answer") | |

A card never shows an option without edits, and never more than one recommendation. When the investigation
of a development gap is still running, the card shows the agent's question with "Options are being
prepared" and accepts an own answer at once.

## Answering

### AnswerInput

`GapService.answer_gap(project_id, AnswerInput)` records an answer and returns an `AnswerResult` (the
clarification id, the pending clarification it replaced, the placement, the amendment ids, the apply time and
whether it is applied at once). `AnswerInput`:

| Field | Meaning |
|---|---|
| `gap_id` | The gap |
| `option_rank` | The chosen option (mode `option`); exactly one of `option_rank` and `own_text` |
| `own_text` | The person's own text (mode `own`); `ai` and `pointer` are set only by a gap run |
| `edits` | Optional: the edits confirmed in the preview; an option's own edits when absent; an own text without edits goes to the clarifications document as written (not for a `contradiction`: "Placement rules") |
| `placement` | Optional override: `amend` or `document` |
| `answered_by` | The user id, from the host's session; `ai` for AI answers |
| `updated_at` | The gap's `updated_at` as the caller read it; a gap changed since then raises `StaleGapError` (the MCP dialog and the Slack form require it) |
| `via` | Where the person answered: `web` (the default; the value the removed web card sent), `elicitation` (the dialog of the MCP tool `answer_gap`, [../../mcp-server/tools.md](../../mcp-server/tools.md) "answer_gap"), `slack`, `jira` or `linear` (a reply in the project's channel on that app: [../../linear/gaps.md](../../linear/gaps.md) for `linear`); kept in the detail of the `answered` event |

Checks; nothing is written when one fails:

| Check | Error (`field`, `reason`) |
|---|---|
| The gap exists in the project | `GapNotFoundError` |
| The gap is `open` or `answered`, or `resolved` with an applied clarification ("Changing an answer") | `GapStateError` |
| The gap did not change since the caller read it | `StaleGapError` |
| `option_rank` names one of the gap's options | `AnswerInvalidError` (`option_rank`, `unknown`) |
| `own_text` is 1 to 4000 characters | `AnswerInvalidError` (`own_text`, `length`) |
| 1 to 12 edits, each passing "Edits" below | `AnswerInvalidError` (`edits`, the failed check: `edit_text_length`, `edit_text_heading`, `edit_document_target`, `edit_operation`, `edit_target`, `edit_anchor`, `edit_replace_outside_gap`, `edit_anchor_twice`, `edits_count`) |
| An option without edits is answerable only on a reconcile follow-up ("Keep the upload", "Drop it"), where it resolves the gap at once without a build ([reconcile.md](reconcile.md) "Conflict follow-up", "Orphaned follow-up") | Elsewhere `AnswerInvalidError` (`edits`, `edits_count`) |
| An answer to a follow-up replaces the answer it follows up when that one is `conflict`, `orphaned`, or `pending` and never grounded (`not_fixed`): when it is applied (or settled) the old clarification becomes `superseded` and its amendments `reverted` ([lifecycle.md](lifecycle.md) "Clarification transitions") | — |
| A placement override fits ("Placement rules") | `AnswerInvalidError` (`placement`, `contradiction_amends` or `no_anchor`) |
| An own answer to a `contradiction` has at least one `amend` edit: an own text without edits, or with only clarifications-document edits, is refused for every caller (channels and MCP dialog alike). A reconcile follow-up takes an own answer as any gap ([reconcile.md](reconcile.md) "Conflict follow-up"); an option keeps the placement of its edits | `AnswerInvalidError` (`placement`, `contradiction_amends`) |
| The caller is a member of the project (host check) | host error |

### Clarification

A valid answer creates a `Clarification` and its relation `ANSWERS` to the gap, in one transaction with
the amendment rows:

| Property | Value |
|---|---|
| `clr_id` | As in [data-model.md](data-model.md) "Identity" |
| `mode` | `option`, `own`, `ai` or `pointer` |
| `option_label` | The chosen option's label (`option`, `ai`); empty for `own` |
| `text` | The answer text the edits carry, joined |
| `placement` | `amend`, `document` or `none` (pointer) |
| `status` | `pending` (`applied` at once for a pointer, see below) |
| `answered_by`, `answered_at` | Who and when |
| `basis`, `confidence` | For `ai` and `pointer`: the basis quotes and the second check's confidence |

`PLACED_IN` links the clarification to each document its edits go into: the source document of every
amendment, or the clarifications document (linked once the generated document exists in the graph, with the
corpus integration). The gap moves to `answered`. Order of writes: the amendment rows (`pending`) first, then
the graph (clarification, `ANSWERS`, `PLACED_IN`, `REPLACES`, a replaced pending clarification deleted, the gap's
status and `updated_at`) in one transaction; when it fails the amendment rows are deleted again. The events
(`replaced`, `answered`) follow.

### Own answers become edits

An own answer is free text; the corpus needs edits. `GapService.preview_edits(project_id, gap_id, text,
placement)` asks the gateway role `gap_edits` to turn the text into edits for this gap. The call sees the
gap's question, why, the witness lines and the sections they are in (as untrusted data), and the text. It
returns edits in the same shape as an option's edits. Code checks every edit ("Edits" below); the preview itself
stores nothing. When the `gap_edits` call fails or its edits do not check, the answer falls back to the
clarifications document placement with the text as written, which needs no anchor.

The V1 card showed the preview as a diff before the person submitted; it went with the card. The live channels take
an own answer without a preview, so an own text goes to the clarifications document as written (a `contradiction`
refuses it: "Answering").

### Changing an answer

| When | What happens |
|---|---|
| Before it is applied (gap `answered`, clarification `pending`) | A new answer replaces the pending clarification: the old one is deleted with its amendment rows (an event `replaced` keeps it in the log) |
| After it is applied (gap `resolved`) | A person answers again from the gap's history: a new `pending` clarification `REPLACES` the old one at once; when the answers are applied, the old one becomes `superseded` and its amendments `reverted`, and the new amendments take their place in the same update build. The gap stays `resolved`; the close check runs again |

## Edits

An edit says where an answer's text goes:

| Field | Meaning |
|---|---|
| `target` | `fragment_id` and `anchor_quote` (a line in that fragment), or `clarifications_document` |
| `operation` | `replace` (the anchor line), `insert_after` (after the anchor line), or `append_section` (a new section, only in the clarifications document) |
| `text` | The text to place; plain Markdown, one or more sentences |

Checks on every edit, from an option, from `gap_edits` or from AI:

| Check | Effect when it fails |
|---|---|
| The fragment is active and the anchor quote is found in it (normalised whitespace and quotes) | The edit is rejected |
| `replace` targets a line the gap `CITES`, or a line of a node the gap is `ABOUT` | Rejected: an answer replaces only what the gap is about |
| The text is 1 to 2000 characters per edit and holds no heading line | Rejected |
| At most one edit per anchor line per answer | Rejected |
| No edit targets a document of another project | Rejected |

### Placement rules

| Case | Placement | Operation |
|---|---|---|
| A gap that lives in one section of one document (one `CITES` fragment, or all `ABOUT` nodes evidenced in one section) | `amend` (default) | `replace` the question or vague line; `insert_after` the line it extends |
| A `contradiction` | `amend`, always | `replace` the losing line in its own document; the winning line stays untouched |
| An `inconsistency` across documents (one name for one thing) | `amend` | One `replace` per document that uses the losing name |
| A system-wide rule, a new requirement across modules, or a gap with no source line (structure only) | `document` | `append_section` |
| A pointer | `none` | No edit |

A person may switch an `amend` answer to `document`. A `contradiction` cannot be switched: with the
document placement both statements would stay in the graph. For the same reason an own answer to a `contradiction`
must amend: when its text cannot be turned into an `amend` edit (the preview's fallback), the answer is refused
(`contradiction_amends`), not placed in the clarifications document.

### One answer, several edits

One answer may carry several edits, in one or more documents. Example: the gap "Order review limit is 1,000
EUR in orders-spec and 500 EUR in payments-spec", answered "500 EUR everywhere", has one edit: `replace` in
orders-spec.md › Order review. The payments line stays as it is. A naming gap "Customer or Client" answered
"Customer" has one `replace` per document that says "Client". Each edit becomes one amendment row; all of
them belong to one clarification and are applied by the same build.

### Answer marker

Every amended text ends with a marker line naming the gap, so a reader of the effective text can see why it
changed:

```
> Clarified by GAP::7C2A91E04B3D
```

The marker is a blockquote line the build's fragment parser keeps as part of the section text. The ontology's
extraction guidance treats such a line as provenance, not as a requirement; if a build extracts it as a node,
the test corpus check of slice 3 fails ([lifecycle.md](lifecycle.md) "Close check"). The clarifications
document carries the gap id in each section heading instead.

## Amendments

Each `amend` edit becomes one `corpus_amendment` row ([data-model.md](data-model.md) "Relational store"):

| Column | Value |
|---|---|
| `lineage` | The lineage of the target fragment's document: `doc:<document id>` or `drive:<connection id>:<file id>` |
| `heading_path` | The heading path of the target section, from the document title down |
| `anchor_text`, `anchor_hash` | The anchor line, normalised, and its SHA-256 |
| `operation`, `text` | From the edit; `text` includes the answer marker |
| `status` | `pending` with the answer; `active` when the answers are applied ("Applying answers") |
| `last_revision_id` | The revision id of the document the anchor was found in |

The corpus reader applies active amendments in [reconcile.md](reconcile.md) "Applying amendments".

## Clarifications document

Answers with no single home go into one generated document per project:

| Property | Value |
|---|---|
| Storage | Generated by the host's corpus reader on every corpus read (FR-GCOR-03), never stored as a `documents` row: lineage `doc:<uuid5 of the project>` (`graph.gap.corpus.clarifications_lineage`, stable across reads), path `Specflow/Clarifications.md`, title "Clarifications". |
| Content | One section per clarification with status `applied` or `pending` (once an update build is requested) and placement `document`, ordered by answer time |
| Section heading | `## <title of the gap> (GAP::<id>)`, naming the parts it is about in plain words, so the build's hub catalogs link the section to the nodes it names |
| Section body | The answer text, then the line "Answers: <question>" |
| Rebuilt | From the current clarifications on every corpus read; a reverted or superseded clarification simply disappears. A `pending` one is in it once its answers were sent to a build (`apply_requested_at`) |
| Revision id | The content hash of the generated text, so the build sees a change only when a section changed |

The document is not a file of the project: the web app does not list it, and only the build reads it.

A clarification placed in the document does not replace the stated line it answers. For an `open_question`
the build's answered-elsewhere check then drops the question node, because another fragment answers it.

## Applying answers

An answer is staged first: it is stored, and nothing reaches the spec until it is applied — every staged answer of
the project, everyone's, in one update build. On the chat channels an answer applies as it is recorded: a Slack
thread reply, a Jira comment reply and a Linear comment all record and apply in one step (`record_and_apply`), and
the Slack form applies when its "Apply now" box is ticked. An answer through MCP (`answer_gap`) applies as it is
recorded too: the agent route records it, then calls `apply_now` ([../../mcp-server/tools.md](../../mcp-server/tools.md)
"answer_gap"); an apply that fails there leaves it staged for the next apply. AI answers a gap run records stay staged
until a person's answer applies them with everything else. People see three statuses: Open (`open`), Staged
(`answered`, and `applying` while the rebuild runs) and Resolved (`resolved`).

```
answer recorded (gap answered = staged, clarification pending)
  -> applied at once: a chat answer (record_and_apply, GapService.apply_now; the Slack form's "Apply now"),
     an MCP answer_gap answer (apply_now after the record), or a development gap that blocks a task (a coding
     agent waits on it)
  -> amendments active, clarifications document rebuilt
  -> BuildRequests.request_update_build(project_id, reason="gap_answers", immediate=...)
  -> every answered gap in the batch moves to applying
  -> the host runs the update build when no other build of the project runs
  -> the build returns; the host runs a gap run; its close check settles each applying gap
```

| Rule | Detail |
|---|---|
| One build at a time | `BuildRequests` queues the request when a build of the project is running; one queued request covers every answer recorded before it starts. The host's build runner answers `started` or `queued` |
| Order of writes | Amendments `pending` to `active` (and the superseded ones' to `reverted`) first, then the graph (`answered` to `applying`, `superseded` clarifications) in one transaction; when it fails the rows are set back. Then an `applying` event per clarification and the build request |
| Staged answers | Wait without a timer until the next apply; a person may change one before by answering again ("Changing an answer"). `apply_now` applies every staged answer of the project, everyone's, whoever calls it |
| `immediate` | Applies a blocking development answer without waiting for a channel apply; it never starts a second concurrent build |
| A failed build | Gaps stay `applying`; the next successful update build settles them. After two failed builds the event log records "apply failed" |
| Answers recorded while a build runs | Wait for the next request |

### Restarts and failures

Every answer is stored when it is staged (a `pending` clarification, its `pending` amendment rows), so nothing an
answer needs lives only in the process:

| What happens | What follows |
|---|---|
| The API restarts, or the build request fails, after an apply | The clarifications carry `apply_requested_at`. When no build started at or after it finished and none runs, the host requests the update build again; when one finished but no gap run followed it, the host queues that `update` run |
| A write after a committed answer, apply, revert or dismissal fails once | The event log, the deletion of a replaced answer's amendment rows and the build request are retried twice after short pauses (`graph.gap.retry`); a refusal of the callee (a `GraphError`) is not retried |
| The deletion of a replaced answer's rows fails for good | `pending_answers` deletes `pending` rows whose clarification no longer exists |
| An apply fails | Nothing is applied and the channel says so; the answers stay staged and the next apply takes them |

## AI answers

A gap routed `ai` is answered by the gap run that created it, with the recommended option:

1. A clarification with mode `ai`, `answered_by` `ai`, the option label, the basis quotes and the second
   check's confidence.
2. Its edits become amendments or a clarifications document section, as for a person's answer.
3. The gap moves to `answered` (staged), then `applying` with the next apply;
   AI answers never use `immediate`.

As built: the record of the site writes the gap `answered` with route `ai` and its clarification (status `pending`,
placement by the edits as in "Placement rules", `ANSWERS`, `PLACED_IN` each source document it amends) in one
transaction; the amendment rows (`pending`) go first through `Amendments` and are deleted again when the graph write
fails. The gap's option rows are stored as for any gap, so a revert hands them to a person. The events are
`created`, `routed` (gates and confidence) and `answered` (actor `ai`, mode `ai`). A run that recorded AI answers
(run metric `ai_answered`) leaves them staged, as a person's answers are, until the next apply; from
there the apply, the update build and the close check are the same (resolution `ai_answered`). A gap that
a run answered by AI and that is still `answered` is not part of the input hash of the sites on its nodes (as an open
gap of origin `analysis` is not), so the next run on an unchanged graph investigates nothing again.

### Review list

`GapService.ai_answers(project_id, *, limit=50)` reads the review list: every clarification with mode `ai` or
`pointer` — the gap's title, the answer, the basis quotes, the confidence and the build that applied it — newest
first, every status included (`AiAnswerList`: per clarification the gap id, title, question and status, the
`ClarificationView`, and for a reverted one the follow-up gap its revert opened). Nothing waits for a review; the
list exists so a person can check and undo. (The V1 inbox showed it as its "Answered by AI" tab; the read is a
service call without a live surface in this release.)

### Revert

`GapService.revert_clarification(project_id, clr_id, *, by, reason)` withdraws an answer, from a person's or AI's,
and returns a `RevertResult` (the clarification, the gap a person answers next, whether it is a follow-up, the
amendments reverted, the build request's answer):

| Step | Effect |
|---|---|
| Which answers | An `applied` or `absorbed` clarification of a `resolved` gap, or the `pending` one of an `answered` or `applying` gap; any other is `GapStateError`; an unknown id `GapNotFoundError`; the reason is 1 to 500 characters (`AnswerInvalidError`, `reason`) |
| Clarification | Status `reverted` (with `reverted_at`, `reverted_by`); the event `reverted` records who, why, the mode and the follow-up |
| Amendments | Status `reverted` (all of its rows); the clarifications document drops its section at the next rebuild |
| Build | An update build is requested at once (reason `gap_revert`, never `immediate`: a running build makes it wait) when text the build reads leaves the corpus: an `active` or `undecided` amendment, or a document section of an applied (or sent) answer. A pending answer's text never reached the corpus: no build |
| Gap | If `resolved`: a follow-up gap opens (`FOLLOWS_UP` reason `reverted`) with the old gap's kind, severity, origin, title, question, why, detector, seed signatures, `ABOUT`, `IMPACTS`, `CITES` and option rows, route `ask`; the old gap stays `resolved` as history. If still `answered` or `applying`: the gap returns to `open` with route `ask` and keeps its options |
| Order of writes | Amendment statuses first, then the graph in one transaction (set back when it fails), then the build request (a revert cannot be repeated, so the text must leave the corpus before anything else can fail), then the follow-up's option rows and the events |

A reverted AI answer always goes to a person: its follow-up gap has route `ask`, and the same signature
never routes `ai` again unless the person sends it back. A follow-up's signature is new (`follow_up_signature` of the
old gap and `reverted|<clr_id>`), and a later run's report with the old signature re-checks the existing gap instead
of making one; only a run's new gap is ever routed `ai`. A revert follow-up, and a gap reopened by a revert (it holds
a `reverted` clarification), wait for a person: they never become obsolete (the text the revert removes may still
be in the graph until its build). A person's answer to a gap AI answered sets its route to `ask`.

## Pointer answers

When the investigation finds lines that already answer the gap (the build missed them, or a coding agent
did not see them), the clarification has mode `pointer`:

| Property | Value |
|---|---|
| Placement | `none`; no edit, no amendment, no build request |
| `GROUNDED_IN` | The fragment(s) holding the answering lines, set at once |
| Status | `applied` at once |
| Gap | `resolved` with resolution `pointer` by the same run, after the second check confirms the lines answer the question |

For an `open_question`, the next build's answered-elsewhere check drops the question node if it now sees
the answer; if it does not, OQ-STATED fires again on the same signature and the run finds the existing
pointer, so no new gap opens. For a development gap, the held story is released at once with the answering lines
in its brief ([lifecycle.md](lifecycle.md) "Development gaps").

## Dismissing

`GapService.dismiss_gap(project_id, gap_id, reason)` closes a gap a person judges not to be one (the V1 card's
"Not a gap" action went with the card; the call has no live surface in this release):

| Step | Effect |
|---|---|
| Reason | Required, 1 to 500 characters; one of "not a gap", "not spec", "duplicate", "won't decide now" or free text |
| Suppression | A `gap_suppression` row with the signature, question, reason and who; detectors that produce the same signature stay quiet |
| Graph | The `Gap` node and its relations are deleted; its options are deleted; the event log keeps the record |
| "not spec" | Also offers to add a noise rule for the section ([detection.md](detection.md) "Relevance filter") |
| Plan | A blocker hold on its tasks ends |

Order of writes: the suppression row first, then the graph deletion in one transaction (the suppression is removed
again when it fails), then the option rows are deleted and the `dismissed` event (with the reason) logged.

A suppression ends when the signature changes: other `ABOUT` nodes, another detector, or a changed witness
line. "Won't decide now" is a suppression too; the gap returns when its lines change.

## Who answers

Any member of the project may answer a gap; the host checks membership. `answered_by`
and every event record the user id. The owner and the collaborators of a project answer alike: no role limits who
answers which gap in this release ([later.md](later.md)).

A gap that is not resolved may have one assignee, the member who resolves it. Assignment follows the answer: when a
member answers a gap in a channel and nobody holds it, the answerer becomes its assignee (`assign_answerer`, after
a chat answer; an assigned gap keeps its assignee), and a follow-up gap takes the assignee of the gap it follows up.
Assignment does not limit who answers: any member still answers any gap.

| Rule | Effect |
|---|---|
| Store | A `gap_assignment` row ([data-model.md](data-model.md) "Relational store"), not a graph property; the gap's `updated_at` does not change |
| Events | `assigned` (`user_id`, `previous`) or `unassigned` (`previous`), with the member as actor; no event when the assignee does not change |
| Resolved gap | Not assigned (`409 gap_wrong_state`); it keeps its assignee as history |
| Follow-up gap | Takes the assignee of the gap it follows up (event `assigned` with `from_gap`; the run or the member who withdrew the answer as actor) |
| Dismissed or obsolete gap | Its assignment is deleted |
| Member leaves or is removed | The database deletes their assignments with the membership; the gaps are unassigned (no event) |
| Where it shows | The MCP inbox rows (`browse_gaps`) name each gap's assignee and filter by it (`assigned`: `me`, `unassigned`; `assignee`: a member's name); the gap's card and detail name it too. The list read (`GET .../gaps`) takes `assigned_to`: `me`, `none` or a member's user id |

## Raising a gap by hand

`GapService.raise_gap(project_id, RaiseInput)` opens a gap by hand: a coding agent (origin `development`,
through MCP, [../../mcp-server/tools.md](../../mcp-server/tools.md) "add_finding") or a person (origin `person`;
the call has no live surface in this release) — question, optional kind, the spec ids it is about, optional quoted
lines, and, for an agent, the task and whether it blocks. Code checks the ids and quotes as for a report;
an investigation of the site starts at once and adds options, `IMPACTS` and a severity. Until it finishes,
the gap is `open` with severity `major` (or the one given) and route `ask`.

| Rule | Detail |
|---|---|
| Checks | The question is 10 to 1000 characters; 1 to 20 spec ids that resolve (aliases too), or at least one quote; every quote is found in its active fragment of the project; else `AnswerInvalidError` (`question`, `about` or `quotes`) |
| Signature | A person's gap: `person`, the sorted current spec ids and the normalised question ([data-model.md](data-model.md) "Identity"); the same open question about the same ids is that gap (`RaisedGap.created` false) |
| The gap | Title: the question's first line (at most 160 characters); `detector` the origin; `ABOUT` the ids, `CITES` the quotes with their line |
| Site run | The host queues a `site` run on the gap at the head of the queue. The sites step seeds the gap's own site (detector `person` or `development`, the question as a fact, the quoted lines, the `ABOUT` nodes); the investigation refines severity, kind, title and why and adds options and `IMPACTS`; the question stays |
