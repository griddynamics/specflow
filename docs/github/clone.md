---
type: Design
title: "GitHub clone check"
description: "The clone check of a project repository, run as a task inside the api: the steps, the token, the hardened shallow clone, the facts it records, retries and recovery"
status: stable
tags: [github, api]
---
# clone.md: the clone check

The check runs inside the api process, as an asyncio task started when a member adds a repository
(`api.github_clone.runner.CloneCheckRunner`, held on `Runtime.github_clones`). One task per repository: a repository
that has a task is not started again. No other service is involved. **The check stores no
archive**: it clones, reads the facts of the working tree and deletes the clone. What stays is the row of
`project_repositories` (branch, head SHA, file count, size); `snapshot_key` and `snapshot_bytes` stay empty, and the
screen shows the repository size.

## Steps

1. Mark the row `cloning` (stop quietly when the repository is gone).
2. Get an access token of the row's `added_by` (`GitHubConnections.access_token`, refresh under the row lock). No
   `added_by` or no connection is `github_not_connected`; an expired one is `github_reconnect_required`. An api
   without the `GITHUB_*` settings has no GitHub routes, so no check starts; a check that still finds no settings ends
   `github_auth_failed` (log `github.clone.unconfigured`).
3. `GET /repositories/{github_repo_id}` with that token: not readable is `github_repo_not_accessible`; over 1 GiB is
   `github_repo_too_large`. The clone uses the `owner/name` of this answer (a renamed repository still clones); a name
   outside `owner/name` of `[A-Za-z0-9_.-]` is refused (`github_clone_failed`).
4. A shallow clone of the default branch into a temporary directory under `TMPDIR`, hardened (below); 10 minutes at
   most (`github_clone_timeout`).
5. Count the regular files of the working tree (no `.git`, links not followed) and check the caps (below).
6. Delete the temporary directory in every case, then mark the row `cloned` with the branch, the head SHA, the file
   count and the size. A repository removed meanwhile: nothing is written. A failure marks the row `failed` with its
   code and keeps the last good facts.

## The git process

| Rule | How |
|---|---|
| The token never leaves the environment of the clone process | `GIT_CONFIG_COUNT/KEY/VALUE`: `http.https://github.com/.extraheader = AUTHORIZATION: basic base64(x-access-token:<token>)`; never argv, the URL, `.git/config`, a log line or an error; `rev-parse` and `symbolic-ref` run without it |
| Only github.com over https | the remote is always `https://github.com/{owner}/{name}.git`; `protocol.allow=never`, `protocol.https.allow=always` |
| Nothing of the host or the api | the environment is built from nothing: a fixed `PATH`, an empty private `HOME`/`XDG_CONFIG_HOME`, `GIT_CONFIG_NOSYSTEM=1`, `GIT_CONFIG_GLOBAL=/dev/null`, `LANG=C`; no secret of the api reaches git |
| No prompts, hooks, helpers | `GIT_TERMINAL_PROMPT=0`, empty `GIT_ASKPASS`, `credential.helper=` (empty), `core.hooksPath=/dev/null`, `core.fsmonitor=false` |
| Small and bounded | `clone --depth 1 --single-branch --no-tags --no-recurse-submodules`, `GIT_LFS_SKIP_SMUDGE=1`; own process group, killed whole on the timeout or a cancellation |
| The token in the process environment | the clone process holds it in its environment, readable through `/proc/<pid>/environ` by the same uid while git runs. The check runs inside the api process, so that uid is the api's: **no code of the api may run a subprocess for a request or a tool** without revisiting this rule |
| No GitHub text kept | stderr (at most 64 KiB kept) is read only to pick the code: "not found", "authentication failed", a 401/403/404 and the like are `github_repo_not_accessible`; a DNS, connect, TLS, 429 or 5xx failure is `github_unreachable`; anything else `github_clone_failed`. stderr is never logged or stored |

## Caps

| Cap | Where | Code |
|---|---|---|
| GitHub's `size` over 1 GiB | before the clone (the API lookup) | `github_repo_too_large` |
| The checked-out files over 1 GiB, or over 200,000 files | after the clone (GitHub's `size` lags behind pushes) | `github_repo_too_large` |
| 10 minutes for the clone | `git clone` | `github_clone_timeout` |
| 64 KiB kept of each git pipe | the rest is read and dropped while git runs | - |

The checkout itself is not capped while git writes it: a repository that grew far past its `size` fills `TMPDIR`
until the timeout or the volume limit (on Kubernetes the `emptyDir` `sizeLimit` evicts the pod; the next start then
ends the row `github_clone_failed`).

## Retries, the time limit and recovery

| Case | What happens |
|---|---|
| A closed failure (a code above) | recorded on the row by the check and returned; never tried again |
| An unexpected error | tried once more after 10 seconds (`MAX_ATTEMPTS` 2); on the last attempt `CloneCheck.run` records `github_clone_failed`. The text of the error is never logged: the class name only |
| An attempt over 20 minutes (`ATTEMPT_TIMEOUT_SECONDS`) | cancelled; the runner ends the row `failed` with `github_clone_failed`; not tried again |
| The api stops while a check runs | the task is cancelled. At the next start `CloneCheckRunner.start_recovery` ends every row still `pending` or `cloning` as `failed` with `github_clone_failed` (one api replica is assumed); the member checks again |

A failure to start the task (a closed runner) marks the repository `failed` with `github_clone_failed` (`api.github.snapshot.start_failed`).

## Disk

At most about the 1 GiB cap per running check lives under `TMPDIR`, plus a retry. The api sets `TMPDIR=/var/tmp/specflow`:
a named volume in compose (`specflow-api-tmp`) and a 4 GiB disk `emptyDir` (`clones`) in the chart example; the root
filesystem of the api is read-only. The image has `git` and `ca-certificates` and owns `/var/tmp/specflow` (uid 10001).
A killed api leaves its clone directories behind (both volumes survive a restart): the api removes every
`gh-clone-*` directory under `TMPDIR` when it starts, before any check runs.

## Log events

| Event | Fields |
|---|---|
| `github.clone.started` | `project_id`, `repository_id` |
| `github.clone.finished` | `project_id`, `repository_id`, `file_count`, `size_bytes`, `links_skipped`, `duration_ms` |
| `github.clone.failed` | `project_id`, `repository_id`, `code`, `duration_ms` |
| `github.clone.gone` | `project_id`, `repository_id` (removed before the check started) |
| `github.clone.unconfigured` | `project_id`, `repository_id` |
| `github.clone.error` | `project_id`, `repository_id`, `error_type` (class name only), `last` |
| `api.github_clone.attempt_failed` / `timeout` / `failed` / `settle_failed` | `project_id`, `repository_id`, `attempt`, `error_type` |
| `api.github_clone.interrupted` / `recovery_failed` | `repositories` / `error_type` |

Never the token, the repository name, a GitHub text or git's stderr.
