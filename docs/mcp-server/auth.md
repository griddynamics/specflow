---
type: Design
title: "MCP server authentication"
description: "OAuth resource server design: discovery, client registration, token validation (also on the API agent routes), the claim profile for any OIDC provider, provider recipes, revocation and threats"
status: stable
tags: [mcp, auth]
---
# auth.md: OAuth resource server, discovery, client registration, token validation, claim profile, revocation and threats

## Model

The MCP service is an OAuth 2.1 resource server. The organization's OIDC provider (the IdP the web app already uses) is
the authorization server. The MCP client signs the developer in at the IdP with the authorization code flow and PKCE,
and calls `/mcp` with the access token. The MCP service verifies it and forwards it unchanged to the API's agent routes
([architecture.md](architecture.md#api-agent-routes)), which verify it again with the same MCP policy (decision AA9).
SpecFlow issues no tokens, stores no tokens and holds no client secret. Locally the IdP is the bundled Keycloak
([below](#local-mode)).

A deployment has exactly one IdP: tokens must come from `OIDC_ISSUER`, the issuer the web app signs people in with.
Users are keyed by the token subject alone, so the same person reaches the same user row from the web app and from MCP.
The web app and the MCP server therefore change providers together; an MCP-only provider would split each person
into two users ([later.md](later.md), several IdPs).

Standards in play: OAuth Protected Resource Metadata (RFC 9728), bearer tokens (RFC 6750), resource indicators
(RFC 8707, sent by the client), JWT access tokens (RFC 9068 where the IdP supports it), PKCE (RFC 7636), loopback
redirects for native apps (RFC 8252), the MCP authorization specification.

## Sign-in flow

```mermaid
sequenceDiagram
    participant C as MCP client
    participant M as MCP service
    participant I as IdP
    C->>M: POST /mcp (no token)
    M-->>C: 401, WWW-Authenticate: Bearer resource_metadata=".../.well-known/oauth-protected-resource/mcp"
    C->>M: GET PRM
    M-->>C: resource, authorization_servers=[OIDC_ISSUER]
    C->>I: discovery (OIDC or RFC 8414 metadata)
    C->>I: authorize: code, PKCE S256, client_id=specflow-mcp, resource=<resource URL>, loopback redirect
    I-->>C: code (developer signs in once)
    C->>I: token request with code_verifier
    I-->>C: access token (aud = MCP audience) and refresh token
    C->>M: POST /mcp, Authorization: Bearer <token>
    M->>M: verify signature, issuer, audience, client, type, email
    M-->>C: tool result
```

Observed with Claude Code against Keycloak: the authorize request carries `offline_access` in `scope` (plus any scope the PRM
advertises), `prompt=consent`, `resource=<MCP_RESOURCE_URL>`, PKCE S256 and `redirect_uri=http://localhost:<callbackPort>/callback`.

## Protected resource metadata

Served at `/.well-known/oauth-protected-resource/mcp` (the RFC 9728 location for a resource whose path is `/mcp`) and,
identically, at `/.well-known/oauth-protected-resource`.

```json
{
  "resource": "https://specflow.example.com/mcp",
  "authorization_servers": ["https://idp.example.com/realms/specflow"],
  "bearer_methods_supported": ["header"],
  "resource_name": "SpecFlow"
}
```

`resource` is `MCP_RESOURCE_URL` and `authorization_servers` is `[OIDC_ISSUER]`; the document advertises no scopes.
Both values come from configuration, never from request headers. The document is public.

## Client registration

One pre-registered public client per deployment, `specflow-mcp` by default, shared by every developer:

| Property | Value |
|---|---|
| Type | public (no secret), authorization code flow only, PKCE S256 required |
| Redirect URIs | `http://localhost:8765/callback`, `http://127.0.0.1:8765/callback` |
| Access token audience | `MCP_AUDIENCE` ([architecture.md](architecture.md#settings)), or the client id itself when the provider's code flow issues no other audience and `AUTH_TOKEN_TYPE` is not `none` (decision AA8); never the SpecFlow API audience |
| Scopes | none of its own; `offline_access` per the revocation policy below |
| Not allowed | implicit flow, password grant, client credentials, device flow |

Claude Code takes the client id and fixed callback port at registration:
`claude mcp add --transport http --client-id specflow-mcp --callback-port 8765 specflow https://specflow.example.com/mcp`,
or the same in a committed `.mcp.json` (`"oauth": {"clientId": "specflow-mcp", "callbackPort": 8765}`). Another MCP
client works when it supports a pre-registered public client with a fixed loopback redirect.

## Token validation

The guard runs on every request to `/mcp`, in this order; the first failure decides the answer. There is one mode: OIDC
tokens from `OIDC_ISSUER`, locally and in production.

| # | Check | Failure |
|---|---|---|
| 1 | `Authorization: Bearer <token>`; at most 16 KiB; token68 characters | 401 |
| 2 | JOSE header: `alg` is `RS256` or `ES256`; `kid` present | 401 |
| 3 | Signature against the issuer's JWKS (`AUTH_JWKS_URL`, or `jwks_uri` from `OIDC_ISSUER` discovery on the issuer's host) | 401 |
| 4 | `iss` equals `OIDC_ISSUER` exactly | 401 |
| 5 | `aud` (string or list), minus `AUTH_IGNORED_AUDIENCES`, is exactly `[MCP_AUDIENCE]` | 401 |
| 6 | `exp`, `iat`, `nbf` within 60 s leeway | 401 |
| 7 | Subject: the `AUTH_SUBJECT_CLAIM` claim is a non-blank string | 401 |
| 8 | Client: the first claim of `AUTH_CLIENT_ID_CLAIM` present in the token is in `MCP_CLIENT_IDS` | 401 |
| 9 | Token type per `AUTH_TOKEN_TYPE` | 401 |
| 10 | Email: the `AUTH_EMAIL_VERIFIED_CLAIM` claim is `true` (skipped when that setting is empty), then the `AUTH_EMAIL_CLAIM` claim is a valid address, then its domain is in `AUTH_ALLOWED_EMAIL_DOMAINS` | 403 |

The email also decides who adopts a project invite: an owner can invite an address that has not signed in yet, and the first
sign-in whose email claim matches it gets the project ([../projects/data-model.md](../projects/data-model.md)). Use an email
claim your organisation controls; with a provider where users choose their own address and `AUTH_EMAIL_VERIFIED_CLAIM` is
empty, anyone could sign in with an address they do not own and take its invite.

Checks 1 to 10 run in this order through the `auth` package (`bearer_token`, `OidcJwtVerifier`, `JwksCache`,
`claims.validate`) with an MCP `ClaimPolicy`, the same path the REST API uses with its own policy. Scopes are not
checked: the audience decides whether a token is for the MCP server, and project membership decides what its holder
may read ([access-control.md](access-control.md)). `bearer_token` is in a framework-free module of `auth` (for example
`auth.bearer`); `auth.dependencies`, which imports FastAPI, re-exports it for the REST API, and the role never imports
`auth.dependencies`, so it never loads FastAPI. The result is a `Principal` on the request.

The API runs the same checks 1 to 10 with the same MCP `ClaimPolicy` on its agent routes (`/api/v1/agent/*`), through
its agent verifier (`current_agent_principal` in `auth.dependencies`, `AgentUserDep` in `api.deps`); every other
`/api/v1` route keeps the API policy. The API builds the MCP policy only when `MCP_RESOURCE_URL` is set in the api role;
then its startup also refuses the `mcp` rows of the table below. The two roles must hold the same issuer, claim
profile, `MCP_AUDIENCE` and `MCP_CLIENT_IDS`: with any difference the guard accepts a token that the API refuses, and
every tool answers `internal_error` ([deployment.md](deployment.md#troubleshooting)). The MCP role reads the user id
for its audit from the API's `X-SpecFlow-User-Id` response header.

Audience matrix, which holds in both audience modes (a resource-URL audience; a client-id audience with
`AUTH_TOKEN_TYPE=claim`):

| Token | REST route (`/api/v1`) | Agent route (`/api/v1/agent/*`) |
|---|---|---|
| web/API token (`specflow-web`, aud `specflow-api`) | 200 | 401/403 |
| MCP token | 401/403 | 200 |
| smoke-client token | per the existing REST rule | 401/403 |
| ID token, tampered type claim, expired or missing token | 401 | 401 |

The audience rule (check 5) is the REST API's rule with the MCP audience: a token is valid on exactly one surface. A
provider that adds an audience of its own lists it in `AUTH_IGNORED_AUDIENCES`, as Keycloak's `account` is by default.
A provider whose code flow gives the client a token with the client id as audience sets `MCP_AUDIENCE` to that client id;
the audience rule then no longer separates ID tokens from access tokens, and the token-type check (check 9) does.

Startup refuses these audience mix-ups, each of which would let one token pass where it must not:

| Refused | Role | Why |
|---|---|---|
| `MCP_AUDIENCE` equal to one of `MCP_CLIENT_IDS`, when `AUTH_TOKEN_TYPE=none` | `mcp`; `api` with `MCP_RESOURCE_URL` | an ID token's audience is its client id, and with no token-type check nothing else would keep ID tokens out |
| `AUTH_API_AUDIENCE` equal to one of `AUTH_API_CLIENT_IDS`, when `AUTH_TOKEN_TYPE=none` | `api` | the same ID-token rule for the REST surface |
| `MCP_AUDIENCE` equal to one of `AUTH_API_CLIENT_IDS` | `m`mcp`; `api` with `MCP_RESOURCE_URL` | an API client's token would pass on `/mcp` |
| a value of `MCP_CLIENT_IDS` that is also in `AUTH_API_CLIENT_IDS`, when `MCP_AUDIENCE` is one of `MCP_CLIENT_IDS` | `m`mcp`; `api` with `MCP_RESOURCE_URL` | one client's token would carry the audience of both surfaces |
| `MCP_AUDIENCE` equal to `AUTH_API_AUDIENCE` | `m`mcp`; `api` with `MCP_RESOURCE_URL` | REST and MCP tokens would be interchangeable (rule S5) |
| `AUTH_IGNORED_AUDIENCES` holding `MCP_AUDIENCE` or `AUTH_API_AUDIENCE` | `m`mcp`; `api` with `MCP_RESOURCE_URL` | a token for `[MCP URL, specflow-api]` would pass on both surfaces |
| `AUTH_IGNORED_AUDIENCES` holding `AUTH_API_AUDIENCE` | `api` | the REST audience rule would be emptied |

The first two rows guard only the default `AUTH_TOKEN_TYPE=none`, where they are what keeps ID tokens off each surface.
Under `claim`, `keycloak` or `rfc9068` an audience equal to the client id starts, because the token-type check refuses
ID tokens. The other rows hold under every mode. The MCP-audience rows bind the `mcp` role and also the `api` role when `MCP_RESOURCE_URL` is set, because its agent routes
verify MCP tokens. The `mcp` role checks against the `AUTH_API_*` values it is given, so those must match
the API role's.

## Claim profile for any OIDC provider

The claim profile names the claims that carry each part of the identity, so the same checks fit any OIDC provider. The
settings are shared by the `api` and `mcp` roles, because the subject must be read the same way on both surfaces (one
person, one user row). The defaults follow the OIDC and JWT access-token standards rather than one provider's habits:
Keycloak works with them unchanged, and a provider with other claim names is configured, not coded for.

| Variable | Default | Meaning |
|---|---|---|
| `AUTH_SUBJECT_CLAIM` | `sub` | Claim holding the stable user id stored in `users.auth_subject` |
| `AUTH_CLIENT_ID_CLAIM` | `azp,client_id` | Comma-separated claims that may hold the OAuth client id; the first one present in the token is used (`azp`: OIDC, Keycloak, Auth0, Entra ID; `client_id`: RFC 9068) |
| `AUTH_EMAIL_CLAIM` | `email` | Claim holding the email address |
| `AUTH_EMAIL_VERIFIED_CLAIM` | `email_verified` | Claim that must be `true`; empty = not checked (directory-managed emails) |
| `AUTH_TOKEN_TYPE` | `none` | `none`: no type check, because the audience rule already keeps ID tokens out (startup of both roles refuses an audience equal to one of that surface's client ids); `keycloak`: claim `typ` is `Bearer`, an optional extra check for Keycloak; `rfc9068`: JOSE header `typ` is `at+jwt` or `application/at+jwt`; `claim`: the claim named by `AUTH_TOKEN_TYPE_CLAIM` is exactly the string `AUTH_TOKEN_TYPE_VALUE` |
| `AUTH_TOKEN_TYPE_CLAIM` | unset | Name of the claim that marks an access token; required and non-blank under `claim`, refused under any other mode. Startup also refuses a registered or identity claim: `iss`, `sub`, `aud`, `exp`, `nbf`, `iat`, `jti`, `azp`, `client_id`, `email`, `email_verified`, `acr`, `amr`, `sid`, `auth_time`, `nonce`, `at_hash`, `c_hash`, `s_hash` and the configured subject, client and email claim names (`typ` is allowed) |
| `AUTH_TOKEN_TYPE_VALUE` | unset | The string value that claim must hold; required and non-blank under `claim`, refused under any other mode |
| `AUTH_IGNORED_AUDIENCES` | `account` | Comma-separated audiences removed before the audience rule |

The `claim` check fails closed: a missing claim, a value that is not a string and any other string all answer 401. Startup
refuses `AUTH_TOKEN_TYPE_CLAIM` or `AUTH_TOKEN_TYPE_VALUE` set under another mode, naming the variable. Unknown claims are
ignored and never reach logs. The marker must be a claim that only access tokens carry, with that value: a claim that ID
tokens also carry would let them through. A claim such as `x_token_kind` with the value `access` qualifies only if the
provider puts it in access tokens and never in ID tokens.

The subject claim is chosen once per deployment, before the first sign-in: changing it later re-keys every user and
needs a data migration (not provided).

## Provider recipes

Only the Keycloak recipe has been run (Keycloak 26.4, this repository's QA realm). The Entra ID, Okta and Auth0 recipes
are untested: they follow the providers' documentation and are checked at deployment time with the QA harness of [testing.md](testing.md).

| Provider | Audience | Client claim | Subject claim | Email | Token type | Scopes to request | Run here |
|---|---|---|---|---|---|---|---|
| Keycloak (reference) | audience mapper on `specflow-mcp` with the value of `MCP_AUDIENCE` ([architecture.md](architecture.md#settings)) | `azp` | `sub` | `email`, `email_verified` (the `email` scope) | `none` (default) or `keycloak` | none | yes |
| Auth0 | an API whose identifier is `MCP_RESOURCE_URL`; tenant default audience if the tenant ignores `resource`; `https://<tenant>/userinfo` (added when `openid` is requested) in `AUTH_IGNORED_AUDIENCES` | `azp` | `sub` | `email`, `email_verified` added by a post-login Action | `rfc9068` when the API uses that profile, else `none` | none | no |
| Okta (custom authorization server) | authorization server audience `MCP_RESOURCE_URL` | `cid` | `uid` | custom claim `email`; a custom verified claim where available, else empty (see below) | `none` | none | no |
| Microsoft Entra ID | two app registrations (the API and the public client); v2 tokens carry the API registration's application id in `aud`: set `MCP_AUDIENCE` to that id | `azp` | `oid` (`sub` differs per application) | optional claim `email`; verified claim `xms_edov` (optional claim) | `none` | `api://<API app id URI>/.default`, advertised by the PRM: not usable in version 1, whose PRM advertises no scopes (the advertised-scopes setting of [later.md](later.md)) | no |
| Provider whose code flow issues tokens for the client (resource-server tokens only through token exchange) | the MCP client id: `MCP_AUDIENCE` equals the client id | `azp` | the user's email when there is no separate stable id; `AUTH_EMAIL_CLAIM` names the same claim | the same claim; verified claim empty | `claim`, with the claim and value the provider puts in access tokens only | none | no |
| Amazon Cognito | not supported: access tokens carry no `aud` and no email | | | | | | no |
| Google, GitHub sign-in | not supported: no JWT access token for a third-party API | | | | | | no |

When the subject is the email, a changed email creates a new user, and merging the two users needs a data migration, which
is not provided.

Logins brokered through Keycloak are supported: Google, GitHub or a corporate SAML or OIDC provider can authenticate
the person while Keycloak issues the tokens, so the server sees only the Keycloak recipe. The unsupported rows mean
using those providers directly as `OIDC_ISSUER`. When brokering, the upstream email must reach Keycloak as verified
(the identity provider's "Trust Email" setting), or check 10 answers 403.

With `AUTH_EMAIL_VERIFIED_CLAIM` empty, the email domain allowlist trusts whatever address the IdP puts in the token.
Leave it empty only when the IdP issues nothing but verified addresses on domains the organization owns; otherwise a
user who can set their own email could claim an allowed domain.

The same claim profile applies to the web app's tokens; a non-Keycloak web deployment may also need the frontend to
request the API audience or scope (outside this design, see [later.md](later.md)).

## Token lifetimes and revocation

| Event | Effect on MCP access | Latency |
|---|---|---|
| Developer removed from a project, or project deleted | that project answers `project_not_found` | next tool call |
| Developer disabled at the IdP | refresh fails; the current access token works until it expires | access token lifetime (set 5 to 10 minutes where the provider allows; a provider with a fixed lifetime of about one hour makes it about one hour) |
| Email domain removed from `AUTH_ALLOWED_EMAIL_DOMAINS` | 403 | next call after the role restarts |
| Client id removed from `MCP_CLIENT_IDS` | 401 | next call after the role restarts |
| Offline refresh token (`offline_access`) | lives at most 30 days; ends at once when the user is disabled or the session is revoked | 30 days at most |

Claude Code always asks for `offline_access`, and the `specflow-mcp` client grants it with offline sessions limited to
30 days: developers sign in about once a month, and a lost laptop's refresh token stops working when the user is
disabled or the session is revoked. The limit is IdP configuration, not SpecFlow code; an IdP used directly (without
Keycloak) is set up to the same 30 days. The local QA realm keeps the same setting. Keycloak may answer
`refresh_expires_in: 0` for offline tokens; the server never sees refresh tokens, so this is a client concern only.

## Failure responses

| Case | Status | `WWW-Authenticate` | Body `error.code` |
|---|---|---|---|
| No token | 401 | `Bearer resource_metadata="<PRM URL>"` | `invalid_token` |
| Invalid token (checks 1 to 9) | 401 | `Bearer error="invalid_token", resource_metadata="<PRM URL>"` | `invalid_token` |
| Email policy (check 10) | 403 | none | `email_not_verified`, `email_invalid` or `domain_not_allowed` |

The email-policy 403 carries no challenge, so a client does not loop through sign-in for a person who will never
be allowed. Every rejection logs `mcp.auth.rejected` with the fixed reason and no token content.

## Local mode

Locally the role validates tokens exactly as in production, with the same code and the same checks. Only the
configuration differs: `make up` always starts the bundled Keycloak and gives `mcp` `OIDC_ISSUER=http://localhost:8180/realms/specflow`
and an `AUTH_JWKS_URL` on the compose network name ([deployment.md](deployment.md#local-stack)). The web app and the API use the same
Keycloak, so the local UI, the REST API and Claude Code know the same user: the token subject is the Keycloak user id,
which `make env-local` fixes in `.env.local` (`LOCAL_TEST_USER_ID`). The role publishes the protected resource metadata
and its 401 carries `resource_metadata`, as in production. There are no dev tokens, no dev issuer and no
`AUTH_MODE`: a stale `AUTH_MODE=dev` stops the role with a hint ([configuration.md](../configuration.md#removed-names)).

A web token (audience `specflow-api`) fails on MCP and on the agent routes, and an MCP token fails on the other REST
routes, as rule S5 says. Compose gives the `api` service the same MCP variables as `mcp`. Claude Code
signs in through the browser with the same Keycloak account as the web app. An `http` issuer and resource URL are accepted
only when `APP_ENV=local`. Keycloak keeps no data between container creations: sessions end, so sign in again in the
browser and in Claude Code.

## Security rules

| # | Rule |
|---|---|
| S1 (revised) | The MCP token goes to one place only: unchanged, as the single `Authorization` header of a tool call, to the API's agent routes at `API_INTERNAL_URL`, which verify it again with the MCP policy (AA9). It is never sent to any other host, never sent with probes, never followed through a redirect (`follow_redirects=False`) and never sent through an environment proxy (`trust_env=False`). The MCP role holds no data-store credentials; the API reaches Postgres and the graph store with its service credentials after the membership check. Revised when MCP became a router over the API (AA9): the forwarded token is bound to the MCP audience, which only `/mcp` and the agent routes accept, so it is not a passthrough to another resource. The original rule follows as history: no token passthrough, the MCP token is never sent anywhere; Postgres and the graph store are reached with service credentials after the membership check. |
| S2 | Tokens, `Authorization` headers, emails and claims other than ids never reach logs or error bodies. |
| S3 | JWKS only from the issuer's host (enforced outside local). |
| S4 | Issuer, resource URL and audience are configuration, never derived from `Host` or `X-Forwarded-*`. |
| S5 (revised) | One audience per token: a REST token fails on `/mcp` and on `/api/v1/agent/*`; an MCP token is valid only on `/mcp` and `/api/v1/agent/*` and fails on every other `/api/v1` route. Narrowed for the agent route group (AA9), which accepts MCP tokens only. The original rule follows as history: a REST token fails on `/mcp`, an MCP token fails on `/api/v1`. |
| S6 | The MCP client is public: no MCP client secret exists anywhere (SpecFlow, IdP or developer machines). |

## Threats (STRIDE)

| Threat | Vector | Mitigation |
|---|---|---|
| Spoofing | forged or foreign tokens; an ID token used as an access token | the MCP guard and the API both verify the signature, `iss`, `aud`, the `azp`/client claim and the type claim (AA8); dual-policy config refused at startup (the audience mix-ups of [Token validation](#token-validation)) |
| Tampering | query parameters, cursors, the user-id header | the API validates the parameters and canonical cursors; `X-SpecFlow-User-Id` goes only from the API to MCP on the internal network, and MCP never forwards a caller's copy |
| Repudiation | untraceable calls | `mcp.tool.completed` with the user id and the request id; the API's log lines carry the same request id ([architecture.md](architecture.md#logging-and-audit)) |
| Information disclosure | logs, proxies, error text, sniffing the internal hop | S2 (no token, claim or email text; a malformed `project_id` is never logged); `trust_env=False`; `follow_redirects=False`; API message text never reaches a tool result; plain HTTP inside the cluster as for the web app, with the token bound to the MCP audience (`/mcp` and the agent routes, read and write); a NetworkPolicy limits who reaches the API |
| Denial of service | heavy agent traffic on the one API replica | the edge rate limit (P6 of [deployment.md](deployment.md#public-endpoint)), the MCP body cap, the 25 s call timeout; the shared replica is an accepted cost ([architecture.md](architecture.md#operations)) |
| Elevation of privilege | an MCP token on REST writes; a web token on the agent routes; other pods calling the API | one verifier per route group and the audience matrix of [Token validation](#token-validation); the API stays non-public (P7); a NetworkPolicy lets only the frontend and mcp pods reach the API ([deployment.md](deployment.md#role-and-process)) |

## Decisions

| # | Decision | Rejected alternatives and why |
|---|---|---|
| AA1 | Resource server only; the IdP is the authorization server | OAuth proxy (the Rosetta pattern: the server registers clients, shows consent, issues its own tokens and keeps upstream tokens encrypted in Redis): token storage, signing keys, consent UI, registration endpoint hardening and refresh-token edge cases (Rosetta patched Keycloak's `refresh_expires_in: 0`), all to support IdPs the web app cannot use anyway; logins brokered through Keycloak (Google, GitHub, corporate SAML or OIDC) need none of it. Built only if a confirmed need appears (constraint C6 of [overview.md](overview.md); [later.md](later.md)) |
| AA2 | One pre-registered public client | Dynamic client registration at the IdP: a policy decision of the IdP owner, often unavailable, and registered clients would bypass the client allowlist. Client ID Metadata Documents: support across clients and IdPs is uneven; can be enabled at the IdP later with only an allowlist change here |
| AA3 | Own guard on top of the shared `auth` package (re-evaluated when the local dev login went away; the decision stands) | The SDK's `TokenVerifier` and auth middleware: a verifier can only return a token or nothing, so every refusal becomes a 401, and a domain refusal makes Claude Code sign in again in a loop; tools get no `Principal`; and it would be a second validation path beside `auth`, which the REST API also uses. The first reason, that a dev issuer had no issuer URL for the SDK, no longer applies and is not part of the decision. What stays: the 401/403 split, the `Principal`, one validation path for the API and MCP (the production path, also locally), and a bounded JWKS fetch (size cap, deadline, single flight, negative cache) that the SDK does not give. A single external JWT library for both surfaces is a separate change |
| AA4 | A separate MCP audience | Reusing `specflow-api`: a token stolen from one surface would work on the other; least privilege |
| AA5 (superseded) | Locally, dev tokens on MCP as on the web app | Superseded by a later change: locally the bundled Keycloak signs in every service, there are no dev tokens and no dev login, and the web app, the API and MCP see the same Keycloak user ([Local mode](#local-mode)). The original reasoning follows as history. Keycloak for MCP only: the local UI (dev login) and MCP would know the same person as two users, and projects made in the UI would be invisible to Claude Code. Keycloak for every local service: a separate change that also reworks the frontend's test sign-in. The real sign-in flow was exercised locally by the QA tiers against the bundled Keycloak |
| AA6 | Claim profile as shared `AUTH_*` settings with provider-neutral defaults | MCP-only claim settings: the subject must be read the same way on both surfaces or users split. Keycloak-shaped defaults (a required `typ: Bearer` claim, `azp` only): the first non-Keycloak provider, likely the production one, would fail on them |
| AA7 | No scopes: the audience and project membership decide, and every member of a project has the same access | Read and write scopes (`specflow:read`, `specflow:write`): every provider would need a custom scope, and they add nothing while all members have equal access; the Rosetta MCP server likewise checks no permission scope |
| AA8 | Client-audience access tokens accepted under a token-type check: `MCP_AUDIENCE` may equal the client id when `AUTH_TOKEN_TYPE` is not `none`, and `claim` tells access tokens from ID tokens by a configured claim | A token exchange in an OAuth proxy ([later.md](later.md)): the proxy work of AA1 for one provider. A developer-side helper that exchanges tokens through `headersHelper`: a tool to ship and maintain on every laptop. Resource-server tokens only: Claude Code cannot get them from such a provider. Rule S5 then depends on each surface having its own client, which startup enforces for the values it is given |
| AA9 | MCP forwards the caller's MCP token unchanged to the API's agent route group, and the API verifies it with the MCP policy on those routes only, in both audience modes; the API returns the provisioned user id in `X-SpecFlow-User-Id` | A token exchange (RFC 8693) to an API token: a confidential client and its secret in the public process, against S6, and production IdP support is unverified. A service token plus an asserted user header: a leaked MCP credential acts as any user. Accepting MCP tokens on every `/api/v1` route: an MCP token could call REST writes (least privilege, S5) |
