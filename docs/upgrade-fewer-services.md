---
type: Overview
title: "Upgrade: fewer services"
description: "What an existing installation must do for the release without Temporal, bucket and parse workers, and what changed for developers"
status: stable
tags: []
---
# Upgrade: fewer services

This release removes four things from the installation: the workflow engine (Temporal), the object storage bucket,
the containers `worker-parse` and `worker-agents`, and the document summariser. What runs now:

| | Before | Now |
|---|---|---|
| Our containers | `api`, `frontend`, `mcp`, `site`, `worker-parse`, `worker-agents` | `api` (it runs the parser as its child process), `frontend`, `mcp`; optional: `site` |
| Services you provide | PostgreSQL, a graph database, Temporal, a bucket, an identity provider, a model endpoint (`LLM_GATEWAY_URL`) | PostgreSQL, an identity provider, the model endpoint |
| Parse queue | Temporal | The table `parse_jobs` in PostgreSQL |
| Bytes of an uploaded file | The bucket, kept | PostgreSQL, until the parse ends, then deleted |
| Helm | One release per component, one Secret each | The same still works; the new stack chart installs everything with one release and one Secret |

The app keeps the Markdown of a document, never the file. PostgreSQL is the only graph store. An installation that already keeps its graph in PostgreSQL keeps it; the Neo4j and ArcadeDB engines are removed (see
[Installations that ran Neo4j or ArcadeDB](#installations-that-ran-neo4j-or-arcadedb)).

This page lists what you must do, in the order you do it. Each step says what you see when you skip it.

## Before the upgrade

1. **Let running work finish.** Wait until no document has the status `uploaded` or `processing`, no source is in the state
   `listing`, and no repository check is running.
   - Skipped, a document that was waiting for its parse reads Failed (`original_not_found`) after the upgrade: its bytes are in
     the bucket, which the app no longer reads. Upload the file again; the new upload is parsed. For a file of a connected
     source (Box, Dropbox, Drive), add the source again.
   - Skipped, a Drive import that is still listing ends `failed`. Add the source again. An import that is already
     importing resumes by itself when the api starts.
   - Skipped, a repository check that is running reads `failed` (`github_clone_failed`). Press the check again.
2. **Back up the database.** The api runs two migrations when it starts: `0016_pending_originals` (the tables for waiting
   files, and the Failed mark of step 1) and `0017_parse_jobs` (the parse queue). The downgrade of `0016` drops the
   tables and loses every file that waits in them.

Parsed documents are not affected: their text is in PostgreSQL, and nothing but the parser ever read a stored file.

## The upgrade

3. **Roll out the new images**: `api`, `frontend` and `mcp` (and `site`), or the stack chart `specflow-stack` version 0.3.0 (create the Secret `specflow` first; see "Optional" below). The `api` image now holds Docling, PyTorch, the
   models and `git` (about 3.3 GB unpacked); check the free disk of your nodes.
4. **Give the api container what the parser had.** The parser runs inside the api container and shares its limits.
   - Memory 4 GiB and CPU 4 (the request can be 2). The Helm example profile `examples/components/api.yaml` sets this.
   - A writable `TMPDIR` on a disk volume of 4 GiB (the profile's `clones` volume, mounted at `/var/tmp/specflow`), a
     `/tmp` of 1 GiB, and `terminationGracePeriodSeconds` of at least 30.
   - Skipped, a parse that needs more memory than the container has is killed by the platform. On Kubernetes with cgroup v2
     this restarts the whole api container, which also stops a graph build or an import that runs in it (they resume or end
     failed, as after any restart). Without the `TMPDIR` volume the GitHub clone checks fail. With a grace period under
     30 s the chart refuses to render.
5. **Remove the old workers.** Delete the release, the Secret and the values of `worker-parse` and `worker-agents`
   (the example profiles named them `specflow-worker-parse` and `specflow-worker-agent`, or your own names:
   `helm uninstall`, `kubectl delete secret`). No image is built for them any more.
   - Skipped, the old Pods keep running their old image and do nothing the app uses, and they keep their memory.
6. **Remove the settings of the removed services** from the api Secret, your values and your compose files:
   `TEMPORAL_ADDRESS`, `TEMPORAL_NAMESPACE`, `TEMPORAL_API_KEY`, `TEMPORAL_TLS_CERT`, `TEMPORAL_TLS_KEY`,
   `TEMPORAL_QUEUE_PARSE`, `TEMPORAL_QUEUE_AGENTS`, `WORKER_QUEUES`, `AGENT_MODEL`, `AGENT_TRACE_SENSITIVE_DATA`,
   `STORAGE_BACKEND`, `STORAGE_BUCKET`, `STORAGE_PREFIX`, `STORAGE_S3_ADDRESSING`, `AWS_ENDPOINT_URL_S3`, `AWS_REGION`, the other
   `AWS_*` keys, `GOOGLE_CLOUD_PROJECT` and `SPECFLOW_CONFIG_FILE` (with the cloud profile file that it named and its
   mount). `DATABASE_AGENT_PASSWORD` is not read at run time any more; keep the second PostgreSQL role
   (`DATABASE_AGENT_USER`), because the migrations still create policies for it.
   - Skipped, a leftover variable is ignored. A leftover `secretKeyRef` in your own values whose key you deleted from the
     Secret leaves the Pod in `CreateContainerConfigError`.

## After the upgrade

7. **Check the installation.** Run the preflight: `helm test <release>` on the stack chart, or start a Pod from the api image
   with the api's environment and run `specflow preflight`. It checks the database, the graph store, the identity provider
   and, when the graph models are set, the model endpoint, and names the one that fails.
8. **Update monitors that read `/readyz` by name.** The checks `temporal` and `storage` are gone. It has two checks:
   `database` and `graph`. It does not depend on the parser.
   - Skipped, a monitor that waits for `temporal` or `storage` in the answer reports an error.
9. **Repair what step 1 could not protect.** Open the sources of each project. Upload again every file that reads Failed with
    `original_not_found`, and add again every source that reads Failed.
10. **Clean up Temporal.** Terminate its open workflows, or delete the namespace (`specflow-local` by default). Nothing connects to
    it any more. Remove the service when nobody else uses it.
11. **Clean up the bucket.** Remove the app's permissions on it. Delete the bucket when you want to. The upgrade does not touch
    it, and the app has no code that reads it.
12. **Size the database for files that wait.** The bytes of a file stay in PostgreSQL until its parse ends (a parse attempt is limited
    to 120 minutes), then they are deleted. A sweep that runs once a minute deletes leftovers.

The api's volume and the one-replica rule do not change: the run files of a graph build stay on the api's volume.

Optional: move to the stack chart (`specflow-stack`, version 0.3.0). Create the Secret `specflow` first, then it installs the api, frontend, mcp and site with one release and one Secret, and
`helm test` runs the preflight. Each existing installation has one release per component (api, frontend, mcp and site; the worker releases are removed in step 5). Remove those releases first; the api's volume claim is kept when a release is
removed, and `api.persistence.existingClaim` reuses it. See [chart-guide.md](../charts/specflow/chart-guide.md).

### What stays as it is

- A file that reads Failed cannot be read again from bytes the app stored: you upload it again.
- The columns `documents.original_key`, `documents.summarization*` and `project_repositories.snapshot_key` and
  `snapshot_bytes` stay in the schema. After a parse `original_key` names nothing, and nothing fills the others.
- The parser cannot be scaled or placed apart from the api. The parser and the api share one memory limit.
- Only `site` can be left out of the stack chart. The parser and `mcp` are not optional.

## Installations that ran Neo4j or ArcadeDB

The Neo4j and ArcadeDB graph engines are removed from the product. The graph is not migrated: the new graph store starts empty and each
project's graph is built again from its stored documents. Read this section before the upgrade.

### What changes

- **An unset `GRAPH_STORE` used to mean Neo4j. Now it means PostgreSQL.** The graph then lives in the application's
  PostgreSQL database, in the schema `graph` (PostgreSQL 15 or newer with pgvector 0.8 or newer; see
  [PostgreSQL](configuration.md#postgresql)). `GRAPH_STORE=neo4j` and `GRAPH_STORE=arcadedb` are refused at start, like any unknown value, and the
  `NEO4J_*` variables and `GRAPH_STORE_ADMIN_URI` are ignored.
- **A leftover `GRAPH_STORE_URI` is used.** With `GRAPH_STORE` unset, a `GRAPH_STORE_URI` that still holds the `bolt://`
  address of your Neo4j or ArcadeDB server is taken as the PostgreSQL address. A `bolt://` address is not a PostgreSQL address: the api
  refuses to start with `store_uri_invalid`, and the preflight reports the graph check as failed with the same code.
- **What lived only in the graph is lost:** the knowledge graph, the gaps and their status, the plan, the claims and the
  progress of coding agents on plan tasks, the gaps that coding agents raised, and the answers that were placed in the
  generated Clarifications document. Documents, projects, members, sources, the info findings and notes of gap runs, the
  options offered for a gap, dismissed gaps, and applied answers that were inserted into a document stay (they are rows in
  PostgreSQL).
- **Answers that were given but not applied are deleted.** At the first start after the switch the api finds, for every
  project, the answers that wait for "Resolve gaps" and whose Clarification is not in the graph, and deletes them. Apply
  the open answers before the upgrade.
- **The screen keeps showing the old build.** The build records are files on the api's volume, and the volume stays. A
  project still shows its last finished build ("Built" with the old date) and the button reads **Update knowledge**,
  although the graph is empty. Press it anyway: with no graph in the store the build is a first build of the whole corpus.
  The model is called for every document again, as for a new project, because a first build does not read the stored
  extraction results.
- **A build that was unfinished at the upgrade resumes** instead of starting again, and it would persist its changes
  into the empty store. Let every build finish before the upgrade.
- **Gap detection and planning run again.** When the build ends, a gap run starts by itself (`GAP_ENABLED` and
  `GAP_AUTO_RUN_AFTER_BUILD`, both on by default). It is an update run, because the run records on the volume exist; it
  reads the whole graph, so the gaps are found again. Dismissed gaps stay dismissed. The plan is not built by itself: press
  **Create PLAN** in the project; with no plan in the store it is a first plan run, and it waits for the gap run.
- **Tracker links point at old ids.** Rows that link gaps and plan items to Jira, Linear, Notion and GitHub Projects stay in
  PostgreSQL, keyed by the ids of the old graph. Plan story and task ids come from names the model chooses, so after the
  rebuild they may not match. For an id that does not match, the plan sync of Jira, Linear, Notion and GitHub Projects
  marks the old item as removed (Jira, Linear and GitHub Projects add a comment; Linear and GitHub Projects also a
  removal label; Notion sets its "Removed" box and adds a comment) and creates a new one. A gap with a new id is posted
  again as a new issue. Every one of these plan syncs is skipped while the project has no plan, so nothing changes in the
  tracker between the switch and the first plan run.

### What to do, in this order

Before the upgrade:

1. Let every graph build finish, for every project.
2. For every project, apply the open answers with **Resolve gaps** and let the update build end. Re-enter later any answer
   you placed in the Clarifications document that you need again.
3. Decide about the tracker syncs. To keep the trackers unchanged until the new plan exists, nothing needs doing: the
   syncs skip a project without a plan. If you want no new items at all, turn the sync of the project off before the
   plan run.

The switch:

4. Remove `GRAPH_STORE_URI`, `GRAPH_STORE_USER`, `GRAPH_STORE_PASSWORD`, `GRAPH_STORE_NAME`, `GRAPH_STORE_ADMIN_URI` and every `NEO4J_*` name from
   the api Secret, your values and your compose files, and leave `GRAPH_STORE` unset or set it to `postgres`. On
   Kubernetes remove also the `secretKeyRef` entries of those keys in your own values: a reference to a key that is no
   longer in the Secret leaves the Pod in `CreateContainerConfigError`. The example profile
   `charts/specflow/examples/components/api.yaml` already sets `GRAPH_STORE=postgres` and has no such entries.
5. Make sure PostgreSQL has the pgvector extension (`CREATE EXTENSION vector;`, once per database) and that the application's
   database role has `CREATE` on the database, so that the first graph build can create the schema `graph` (see
   [PostgreSQL](configuration.md#postgresql)). Then start the api. Keep the api's volume.

After the upgrade:

6. For each project press **Update knowledge** (or call `POST /projects/{pid}/graph_build`; `GET` on the same path gives the
   state). It needs the graph models (`GRAPH_LLM_MODEL`, `GRAPH_SMALL_MODEL`, `GRAPH_EMBEDDING_MODEL`,
   `GRAPH_EMBEDDING_DIM`): without them the call answers `503 graph_build_unavailable`, and a project with no processed
   document answers `409 no_processed_documents`.
7. Wait for the gap run, then press **Create PLAN**.
8. Clean up: remove the Neo4j or ArcadeDB container or Pod, its volume and the Secret values that held its address and password. On a
   developer machine remove the containers first, then the volumes: `docker rm -f specflow-neo4j specflow-arcadedb specflow-arcadedb-init` (those that still exist), then `docker volume rm specflow-neo4j-data` or `docker volume rm specflow-arcadedb-data`: `make down-volumes` does not know these volumes any more.

## What changed for a developer

| Area | Now |
|---|---|
| Local graph engine | `make up` keeps the graph in the `postgres` service (schema `graph`, over the `DATABASE_*` login). `WITH` accepts `langfuse` and `tls`: `make` refuses `WITH=neo4j`, `WITH=arcadedb` and `WITH=postgres` like any unknown value. Delete the old graph lines from `.env.local`: `GRAPH_STORE=arcadedb` or `=neo4j`, `GRAPH_STORE_URI=bolt://...`, `GRAPH_STORE_USER`, `GRAPH_STORE_PASSWORD`, `GRAPH_STORE_NAME`, `GRAPH_STORE_ADMIN_URI` and `NEO4J_*`. The host targets (`make api`, `make worker` and the others) read that file, and a refused `GRAPH_STORE` value or a `bolt://` address stops the start. A project whose graph was built on Neo4j or ArcadeDB keeps its old build record, so the screen still says it is built: press **Update knowledge** to build the graph again. Remove the old volume with `docker volume rm specflow-neo4j-data` or `docker volume rm specflow-arcadedb-data`. `GRAPH_STORE_PASSWORD` in `.env.local` is not needed by the stack. On a data volume that is older than the pgvector image, run `make postgres-vector` once. |
| Services to start | `make up` starts postgres, keycloak, api, mcp, frontend and site. There is no RustFS and no Temporal, and `WITH=temporal` does not exist. `WITH=langfuse` and `WITH=tls` work as before. |
| Parser | `specflow worker` is a child process of `specflow api` (`make api` starts both). Run `make worker` only to run the parser alone. If you kill `specflow api` with SIGKILL on your machine, its parser keeps running until you kill it by hand (in a container this cannot happen). |
| Python extras | `api`, `mcp`, `worker`, `parse` and `tigergraph`. There is no `gcp` and no `aws`. Set up with `make -C backend setup` (or `uv sync --extra api --extra mcp --extra worker --extra parse`). |
| Live tests | The gates `SPECFLOW_TEST_S3`, `SPECFLOW_TEST_GCS` and `SPECFLOW_TEST_TEMPORAL` are gone. CI runs the PostgreSQL live suites in the job `live-postgres`. |
| Preflight | `make preflight` runs `specflow preflight` in a throwaway api container. |
| Log events | `api.document.parse_started` is now `api.document.parse_queued`. New: `api.parser.started`, `api.parser.exited`, `api.parser.restarting`, `api.parser.start_failed`, `api.parser.unresponsive`, `api.parser.health_unknown`, `api.parser.stopped`, `worker.attempt.overrun`, `preflight.passed` and `preflight.failed`. A dashboard or alert that names the old event must change. |

The settings are listed in [configuration.md](configuration.md); the parser is described in
[file-parsers/runtime.md](file-parsers/runtime.md).
