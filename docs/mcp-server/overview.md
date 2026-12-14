---
type: Overview
title: "MCP server overview"
description: "Purpose, scope, goals, non-goals, actors, boundaries, constraints and key terms of the SpecFlow MCP server"
status: stable
tags: [mcp]
---
# overview.md: purpose, scope, goals, non-goals, actors, boundaries, constraints and key terms of the MCP server

## Purpose

Developers work in coding agents. The MCP server gives those agents read access to what SpecFlow knows about a
project: which projects the developer belongs to, and which features the project's specification graph holds. It is
an OAuth-protected remote MCP endpoint (Streamable HTTP) served by a dedicated backend role.

Developers work in their own product repositories, not in SpecFlow. A repository remembers its SpecFlow project in a
small file, `.specflow/config.json`, so the agent knows which project to read in every session
([tools.md](tools.md#workspace-binding)).

The MCP server is an integral part of SpecFlow, not an add-on: it is how coding agents reach a project's
specification, and later its implementation plan. Every deployment and every local stack runs it.

| Version | Tools | Status |
|---|---|---|
| 1 | `list_projects`, `list_features`, the plan tools `list_tasks`, `list_feature_tasks`, `get_task_path` and `get_task_brief`, and the prompt `select_project` | specified here |
| story and spec tools | people: `list_areas`, `list_stories`, `preview_story`, `claim_story`, `release_story`, `force_release_story`; agent reads: `get_story_brief`, `trace`, `get_node`, `search_spec`, `similar`, `get_evidence`, `path`, `expand_brief`, `list_gaps`; agent writes: `add_finding`, `report_task`, `complete_story`; gaps: `start_gap_run`; the prompt `start` | [tools.md](tools.md#story-and-spec-tools) |
| later | leases, a merge reported by CI, an MCP Apps view and the rest of [later.md](later.md) | [later.md](later.md) |

## Goals

| # | Goal |
|---|---|
| G1 | No shared secret on a developer machine: a public OAuth client with PKCE, tokens from the organization's IdP. |
| G2 | One identity: the MCP caller is the same user row the web app creates for that person. |
| G3 | A caller sees only projects they are a member of, and only those projects' graph data. |
| G4 | Works with any OIDC provider that issues signed JWT access tokens with a configurable audience that it puts into the token without a requested scope. |
| G5 | The public endpoint is its own process with its own image: it holds no data-store credentials and reads through the internal API, which stays off the public network. |
| G6 | Proven end to end with a real client (Claude Code and the MCP Python SDK) against a real OIDC provider. |
| G7 | A product repository is bound to one SpecFlow project by a file the agent reads, so a new session needs no project list and no question; the server stays stateless and every call keeps an explicit `project_id`. |

## Non-goals

- Tools that change the specification: the write tools change plan state and findings only ([access-control.md](access-control.md#write-tools)).
- Acting as an OAuth authorization server: no dynamic client registration, consent screen or token issuance here.
- More than one identity provider at a time.
- Providers whose access tokens are opaque or not OIDC (Google sign-in, GitHub); see [later.md](later.md).
- The stdio transport; the local MCP server of earlier SpecFlow releases stays removed.
- Browser clients (cross-origin requests are refused).

## Actors

| Actor | Role |
|---|---|
| Developer | A SpecFlow user who is a member of zero or more projects |
| MCP client | Claude Code, or another MCP client that supports a pre-registered public OAuth client |
| Identity provider (IdP) | The OIDC provider the web app already uses; the OAuth authorization server for MCP tokens. Keycloak is the reference |
| MCP service | The backend role `mcp`: resource server and MCP tools; forwards each tool call to the API's agent routes |
| API | The backend role `api`: membership checks, Postgres and graph reads for the agent routes, as for the web app |
| Postgres | Users, projects, project members |
| Graph store | The project graphs (`group_id` = project id, [../graph/data-model.md](../graph/data-model.md#partition)) |
| Operator | Deploys the role, registers the client at the IdP, routes the public endpoint |

## Boundaries

```mermaid
flowchart LR
    dev[Developer] --> cc[MCP client]
    cc -- "authorization code + PKCE" --> idp[OIDC provider]
    cc -- "Bearer token, MCP over HTTPS" --> mcp[MCP service: role mcp]
    mcp -- "JWKS" --> idp
    mcp -- "agent routes, same token" --> api[API: role api, internal]
    web[Web app] --> api
    api -- "users, members" --> pg[(Postgres)]
    api -- "project graph reads" --> graph[(Graph store)]
    classDef svc fill:#dbeafe,stroke:#1e3a8a,color:#0f172a
    classDef store fill:#fef3c7,stroke:#92400e,color:#0f172a
    classDef ext fill:#e5e7eb,stroke:#374151,color:#0f172a
    class mcp,api,web svc
    class pg,graph store
    class dev,cc,idp ext
    linkStyle default stroke:#64748b
```

The API and the MCP service share the `auth` package, including the claim profile of [auth.md](auth.md), and the tool
models of `agent_contracts`. The paged graph read that `list_features` uses belongs to the graph library ([../graph/api.md](../graph/api.md#read-and-search)).

## Constraints

| # | Constraint | Source |
|---|---|---|
| C1 | Users are keyed by the token subject alone, without the issuer: MCP tokens must come from the web app's issuer and carry the same subject for the same person. | `users.auth_subject` |
| C2 | The API is internal (the browser talks only to the web app's server); it is never exposed for MCP. | API design |
| C3 | Graph store access and query text stay in the graph library; FastAPI stays in `api` and `auth`, while `mcp_server` uses only Starlette and uvicorn (AD6, revised); the ORM stays in `api`, `db` and `parser`, out of `mcp_server`. | `backend/importlinter.toml`, [../graph/architecture.md](../graph/architecture.md#import-rules) |
| C4 | Settings are environment variables validated per role at startup; secrets are never logged. | [../configuration.md](../configuration.md) |
| C5 | The MCP Python SDK is already a transitive dependency of the agent SDKs; the server declares it directly in the range that [architecture.md](architecture.md#transport) defines, and `uv.lock` fixes the exact version. | `backend/uv.lock` |
| C6 | Only confirmed needs are built. A capability that only a possible future tool needs is listed in [later.md](later.md) with what it would take, not built ahead. | product direction |

## Assumed numbers

| Quantity | Assumption | Effect |
|---|---|---|
| Developers per deployment | up to a few hundred | one or two replicas suffice |
| Tool calls | bursts at the rate NFR-MCP-01 assumes ([requirements.md](requirements.md#non-functional)) while an agent works | stateless requests, short transactions |
| Projects per developer | under 100 | one page in the common case |
| Features per project | tens to a few hundred | pages of the default size in [tools.md](tools.md#conventions), two graph queries per page |
| Access token lifetime | set at the IdP ([auth.md](auth.md#token-lifetimes-and-revocation)) | bounds revocation latency for disabled users |
| Tool call latency | the target of NFR-MCP-01 ([requirements.md](requirements.md#non-functional)) | one internal HTTP call to the API, which runs one Postgres transaction and two indexed graph reads |

## Key terms

| Term | Meaning |
|---|---|
| Resource URL | The canonical public URL of the MCP endpoint, for example `https://specflow.example.com/mcp`; the token audience by default |
| PRM | OAuth Protected Resource Metadata (RFC 9728): the document that tells a client which authorization server to use |
| Public client | An OAuth client without a secret (a CLI on a laptop); it proves possession with PKCE |
| Claim profile | The settings that say which token claims carry the subject, client, email and token type for a given IdP |
| Member project | A project with a `project_members` row for the caller |
| Feature | A graph node of the ontology node type `feature` (label `Feature`, id `FEAT::...`, [../graph/ontology.md](../graph/ontology.md#shipped-ontology)) |
| Spec node, `spec_id` | A graph node extracted from project documents, and its stable external id ([../graph/overview.md](../graph/overview.md#key-terms)) |
| Product repository | The developer's own repository (for example `ecommerce-platform`), where the code is written; it is not the SpecFlow repository |
| Workspace binding | The link between a product repository and one SpecFlow project, held in the binding file and applied by the agent ([tools.md](tools.md#workspace-binding)) |
| Binding file | `.specflow/config.json` in the product repository: format version 1 with `server`, `project_id` and `project_name` ([tools.md](tools.md#the-binding-file)) |
| Rosetta | An open-source MCP server ([github.com/griddynamics/rosetta](https://github.com/griddynamics/rosetta)) this design was compared with; it uses FastMCP 3 and an OAuth proxy |
