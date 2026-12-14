---
type: Design
title: "Parser runtime"
description: "The parse job, the parser loop, its time limits, images, sizing, threads, logs and determinism"
status: stable
tags: [file-parsers]
---
# runtime.md: the parse job, the parser loop, time limits, images, sizing, threads, logs and determinism

## Parse job

- The parser is the command `specflow parser`. The api starts it as a child process in the api container, restarts it
  (after 2 s, doubling to 60 s) when it dies, and stops it first when the api stops. The parser cannot be scaled or
  placed apart from the api.
- The api checks the parser's health port (`GET /healthz` on `PARSER_HEALTH_PORT`) every 30 s, 5 s each, as a liveness
  probe would. After 3 failed checks in a row it kills the parser, which is then started again. A parser that has never
  answered since it started is not killed (on a developer's machine the port may belong to another process).
- A parse is a row of the table `parse_jobs`, one per document whose parse is open. The api queues it when a file is
  uploaded or imported; the parser takes the oldest job that nobody holds (`FOR UPDATE SKIP LOCKED`). There is no
  workflow, queue service or activity per page range (decisions D1 and D11 of
  [decisions/docling-replaces-pymupdf.md](decisions/docling-replaces-pymupdf.md#owner-decisions)).
- It reads the file's bytes from the table `pending_original_chunks`, picks the pipeline by `documents.media_type`
  ([architecture.md](architecture.md#the-parse-path)), stores the Markdown and the engine id, and deletes the bytes.
  No file is kept after its parse ends, parsed or failed.
- While it parses, a heartbeat every 20 s extends the lease of the job and carries pages done and pages total; the PDF
  pipeline updates them after each page range, the other formats once at the end.
- One parse runs at a time. A backlog waits in the queue.
- At start, before its first claim, the parser removes the `specflow-parse-*` directories a killed parser left under
  `TMPDIR`.
- At start, before it starts the parser, the api queues every waiting document whose bytes are stored but that has no
  job (the api stopped between the document and its job).

### The parser loop

| Step | What happens |
|---|---|
| Poll | Every 2 s the loop reaps the jobs that no attempt is left for (their documents fail with `internal_error`), claims the next job and runs it; with an empty queue it sleeps 2 s. |
| Sweep | Once a minute it deletes the bytes that no waiting document needs (bytes older than 15 minutes; a waiting document needs them while it has a job or was updated within 250 minutes). In the same step it touches every waiting document that has a job and was not updated for 30 minutes, so a file that waits behind others in the queue never reads as failed. |
| Stop | The api first gives its open requests 5 s, then sends the parser SIGTERM: nothing more is claimed. The running parse gets 15 s, then it is cancelled and the job is given back without counting the attempt. The api kills the parser 20 s after SIGTERM. |
| Crash | A parser that is killed (for example out of memory) stops extending its lease. The lease runs out and the next claim takes the job as the next attempt. |
| Overrun | A parse that has run 1 minute past the limit of an attempt (120 min) ends the parser process (`parser.attempt.overrun`): a conversion stuck in native code cannot be stopped otherwise, and it would hold up every other parse. The api starts the parser again; the job's next attempt, or the reaper, takes over. |

## Time limits

These are constants in the code, not settings.

| Limit | Value |
|---|---|
| Lease of a job | 60 s (a parser that did not extend for this long is gone) |
| Heartbeat | 20 s |
| Attempts | 2 (a timed-out attempt starts again at page 1) |
| One attempt | 120 min; the lease is not extended past it, and 1 min later the parser process ends itself |
| Retry after a failed attempt | 5 s |
| A stop of the api | Gives the job back without counting the attempt |
| An upload still `uploaded` or `processing` after | 250 min without a job, or without a running parser, reads as failed (`unknown_error`); time in the queue does not count |
| Drive import, one file | 30 min (3 attempts) |
| Drive import, listing a folder tree | Ends as too slow after 15 min; one attempt is also bounded at 20 min; 3 attempts, 5 s apart |
| Drive import, soft deadline and hard stop, from the time the source was added | 11 h and 12 h |

- The longest allowed parse, a PDF at the page cap of [limits.md](limits.md#parse-limits), takes about 28 min
  at the speed measured in the real image (gate G4, [acceptance-gates.md](acceptance-gates.md#status)), 33 min
  with 20 % noise. The 120 minutes of an attempt leave a wide margin over that.
- Two attempts keep one retry for a crashed parser; a third would only add time, because a timed-out attempt
  starts again from page 1.
- The values are decision N4 ([decisions/docling-replaces-pymupdf.md](decisions/docling-replaces-pymupdf.md#decided-questions)).

## Images

The api image carries the parser's dependencies: Docling, PyTorch, OpenCV, the models and the `llm` libraries the
parser uses (anthropic, claude-agent-sdk, langfuse, dotenv: the `parse` extra). The mcp image carries none of them. The
api process itself imports no Docling: only the child process does. What the image contains, its variables, its
memory limit, its filesystem and its grace period are deployment settings:
[configuration.md](../configuration.md#the-parser-process). The Dockerfiles are
`backend/docker/<service>/Dockerfile` for `api` and `mcp`; each installs its role's extras (`api` and `parse`; `mcp`).
The image of each is `specflow-<service>:local` in compose.

## Sizing

The memory limit holds because a PDF always converts in page ranges ([pdf.md](pdf.md#pipeline)), with the
allocator setting of [configuration.md](../configuration.md#the-parser-process): a whole-document conversion
needs far more
([benchmarks/docling-vs-pymupdf4llm.md](benchmarks/docling-vs-pymupdf4llm.md#pdf-speed-and-memory)). The
measured peak in the real image is gate G5 ([acceptance-gates.md](acceptance-gates.md#status)). Nothing is
downloaded at run time ([engines/docling.md](engines/docling.md#models)).

## Deploy order

The api and the parser are one image and one container, so they always run the same code. Nothing needs a rollout
order. The first deploy of Docling, with Office and web formats, has its own notes in
[decisions/docling-replaces-pymupdf.md](decisions/docling-replaces-pymupdf.md#deploy-order).

## Threads

Docling's thread count is the smaller of the CPU affinity and the cgroup CPU quota (`file_parsers/engines/cpu.py`,
cgroup v2 `cpu.max` or v1 `cpu.cfs_quota_us`). A `docker run --cpus 2`, a Kubernetes CPU limit or a Cloud Run
CPU setting limits CPU time, not the CPUs the process sees; more threads than the quota makes the parse slower
and holds more memory.

## Logs

| Event | When |
|---|---|
| `pdf.range.done` | After each PDF page range (first and last page, total pages) |
| `pdf.stage.start`, `pdf.stage.done` | Around the extraction and structure stages, with durations |
| `pdf.pages.no_text_layer` | Pages without a text layer in a range ([pdf.md](pdf.md#pages-without-a-text-layer)) |
| `pdf.structure.done` | After the structure pass, with the counts of headings and of each word repair ([pdf.md](pdf.md#structure-pass)) |

## Determinism

The same file gives byte-identical Markdown on every run, for every format: no model sampling, no OCR, no
network, pinned packages and model revisions. Gate G8 checks it ([acceptance-gates.md](acceptance-gates.md)).
