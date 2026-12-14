# specflow-stack

One Helm release that installs the whole Specflow product: the `api` (which runs the parser as its child process),
the `frontend`, the `mcp` server and the landing page `site`. It is the component chart [`specflow`](../specflow)
four times over (aliased subcharts), with the values of each component's example profile already set, and one Secret
named `specflow` that every component reads.

## What the chart does not create

| You provide | Notes |
|---|---|
| PostgreSQL 15+ | The database, its roles and the `vector` extension (pgvector 0.8+). The graph is kept in the same database (`GRAPH_STORE: postgres`; the store takes its whole login from `DATABASE_*`). |
| An identity provider | Keycloak or any OIDC provider; its issuer goes in `OIDC_ISSUER`. Keycloak is not part of this chart. |
| A model endpoint | An OpenAI-compatible gateway (`LLM_GATEWAY_URL`) that serves the three graph models. |
| The Secret `specflow` | Created by you before `helm install` (below). |

The chart creates the four Deployments and Services, one ServiceAccount per component, the api's
PersistentVolumeClaim and the `helm test` Pod. It publishes nothing: set `<component>.routing` (see the
[component chart](../specflow/README.md)) to expose the frontend, the mcp server or the site.

The api is one replica (the chart refuses more) and needs its volume: `api.persistence` keeps the graph build state
at `/var/lib/specflow/graph` (a 5 GiB ReadWriteOnce claim by default, kept when the release is removed). The api
container also runs the parser, hence its 4 CPU and 4 GiB limits.

## Install

```bash
kubectl create namespace specflow
kubectl --namespace specflow create secret generic specflow --from-env-file=specflow.env

helm dependency build charts/specflow-stack      # only from a checkout; the published chart has it vendored
helm upgrade --install specflow charts/specflow-stack --namespace specflow --values my-values.yaml --wait

helm test specflow --namespace specflow --logs
```

`helm test` runs `specflow preflight` in a Pod with the api image and the api's environment: it checks the database,
the graph store, the identity provider and (when the graph models are configured) the model endpoint, and fails
naming the dependency that does not answer.

The landing page is the only optional component: `--set site.enabled=false` leaves it out. To turn on tracing, add
`LANGFUSE_BASE_URL`, `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY` entries to `api.env` (they are not set here).

The images are `griddynamics/specflow-api`, `-frontend`, `-mcp` and `-site`; the tag defaults to the chart's
`appVersion`. Set `<component>.image.tag` (or `.digest`) in your values to pin another.

## The Secret `specflow`

A key marked "required" is read by a component that does not start without it (the Pod stays in
`CreateContainerConfigError`). A key of an optional integration may be left out; the integration is then off.
Keys shared by several components (`APP_ENV`, `OIDC_ISSUER`, `PUBLIC_URL`, `AUTH_*`, `MCP_*`) are set once.

**api**

| Keys | Purpose |
|---|---|
| `APP_ENV` (required) | Deployment environment name |
| `DATABASE_HOST`, `DATABASE_NAME`, `DATABASE_USER`, `DATABASE_PASSWORD` (required) | PostgreSQL, also the graph store |
| `PGSSLROOTCERT` (optional) | CA certificate of the database, when it is verified |
| `OIDC_ISSUER`, `AUTH_API_AUDIENCE`, `AUTH_API_CLIENT_IDS`, `AUTH_ALLOWED_EMAIL_DOMAINS` (required) | Token validation against your identity provider |
| `AUTH_JWKS_URL` (optional) | Where to read the provider's keys; without it the issuer's discovery document is used |
| `LLM_GATEWAY_URL`, `LLM_GATEWAY_API_KEY`, `GRAPH_LLM_MODEL`, `GRAPH_SMALL_MODEL`, `GRAPH_EMBEDDING_MODEL`, `GRAPH_EMBEDDING_DIM` (required) | Model endpoint and the graph models |
| `MCP_RESOURCE_URL`, `MCP_AUDIENCE`, `MCP_CLIENT_IDS` (optional here, required by mcp) | The same values as mcp's: without them the agent routes the MCP server reads answer `503 agent_unavailable` |

Optional integrations of the api (each is on when its first key is present):

| Integration | Keys |
|---|---|
| Public address | `PUBLIC_URL` (the web app's address; the OAuth callbacks and Slack links are built from it) |
| Google Drive import | `DRIVE_IDENTITY_EMAIL` |
| Jira / Atlassian | `ATLASSIAN_SITE_URL`, `ATLASSIAN_EMAIL`, `ATLASSIAN_API_TOKEN` (one shared account), or per-user OAuth: `ATLASSIAN_OAUTH_CLIENT_ID`, `ATLASSIAN_OAUTH_CLIENT_SECRET`, `ATLASSIAN_TOKEN_KEY` (a Fernet key; needs `PUBLIC_URL`) |
| GitHub | `GITHUB_APP_CLIENT_ID`, `GITHUB_APP_CLIENT_SECRET`, `GITHUB_APP_SLUG`, `GITHUB_TOKEN_KEY` (a Fernet key; needs `PUBLIC_URL`) |
| Linear | `LINEAR_OAUTH_CLIENT_ID`, `LINEAR_OAUTH_CLIENT_SECRET`, `LINEAR_TOKEN_KEY` (a Fernet key; needs `PUBLIC_URL`), `LINEAR_WEBHOOK_SECRET` (optional) |
| Slack app | `SLACK_BOT_TOKEN`, `SLACK_APP_TOKEN` (both) |
| Slack gap notice | `SLACK_WORKFLOW_WEBHOOK_URL`, `SLACK_WORKFLOW_PROJECTS` (both) |

**frontend** (all required): `APP_ENV`, `PUBLIC_URL`, `OIDC_ISSUER`, `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET`,
`SESSION_SECRET`, `MCP_PUBLIC_URL`, `MCP_CLIENT_ID`. It reaches the api at `http://specflow-api:8000`.

**mcp**: `APP_ENV`, `OIDC_ISSUER`, `AUTH_API_AUDIENCE`, `AUTH_API_CLIENT_IDS`, `AUTH_ALLOWED_EMAIL_DOMAINS`,
`MCP_RESOURCE_URL`, `MCP_AUDIENCE`, `MCP_CLIENT_IDS` (all required), `AUTH_JWKS_URL` (optional). It reaches the api at
`http://specflow-api:8000` and needs no database.

**site**: no Secret.

## Resource names

Each component keeps its own name so that nothing collides and the Services answer at fixed addresses:
`specflow-api`, `specflow-frontend`, `specflow-mcp`, `specflow-site` (set by `<alias>.fullnameOverride`), and the
claim `specflow-api-graph-state`. Do not install this chart next to separate component releases of the same names in
one namespace; move to it by removing those releases first (the api's claim is kept when a release is removed, and
`api.persistence.existingClaim` reuses it).

## Versions

`specflow-stack` and `specflow` (the component chart) are released together: this chart depends on the component
chart of the same version, and the publish workflow packages it with that dependency vendored, so it installs from
the registry alone. The separate component releases of the `specflow` chart (one per component: api, frontend, mcp, site) keep working.
