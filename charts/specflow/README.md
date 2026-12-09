# Specflow Helm chart

> To install the whole product, use the stack chart [`specflow-stack`](../specflow-stack/README.md): one Secret,
> one release, one `helm test`. It depends on this chart (same version, 0.3.0). This document is the reference for the
> component chart: what each component needs, and how to install the components as separate releases (the way an
> installation that exists today runs, see the appendix of [chart-guide.md](chart-guide.md)).

This chart deploys exactly one Specflow component. Install the same chart as
four independent Helm releases to run the complete application (the last is optional):

| Release | `component` | Public Service |
| --- | --- | --- |
| `specflow-api` | `api` | Optional, port 8000 |
| `specflow-frontend` | `frontend` | Optional, port 3000 |
| `specflow-mcp` | `mcp` | Optional, port 8002 |
| `specflow-site` | `site` | Optional, port 8080 (the public landing page, no Secret) |

The chart has no subcharts and no Argo CD or Flux assumptions. PostgreSQL, the identity provider, the model endpoint, External Secrets Operator and
Secrets Store CSI Driver are external dependencies.

The graph in PostgreSQL is the default of the stack chart only. The api profile of this chart sets no `GRAPH_STORE`, so
the code default, Neo4j, applies, and the profile requires the keys `GRAPH_STORE_URI`, `GRAPH_STORE_USER` and
`GRAPH_STORE_PASSWORD`. To keep the graph in PostgreSQL, delete those three entries from your copy of the profile and add
`GRAPH_STORE` with the value `postgres` (see the comment in `examples/components/api.yaml`). The `api` component also runs the parser, as a child process in its
own container: there is no separate parser release.

## Prerequisites

- Kubernetes 1.25 or newer
- Helm 3
- The external services required by your Specflow configuration
- Gateway API CRDs and a Gateway only when `routing.type=httpRoute`
- Any optional secret or ingress controllers referenced by your values

The component profiles under `examples/components` refer to one existing
Secret per component. Create those Secrets manually or through a secret
controller before installing. The examples never contain secret values.

### External service prerequisites

The chart does not install or manage PostgreSQL, ArcadeDB, Neo4j or
Langfuse. Provision the required services, databases, accounts,
network access, TLS material, backups, and availability controls before
installing Specflow. PostgreSQL is required. ArcadeDB or Neo4j is required only when it is the selected graph
store; Langfuse is optional.

| Service | Requirement | Used by |
| --- | --- | --- |
| PostgreSQL | Required: application data, the parse queue, a file's bytes until it is parsed; also the graph when `GRAPH_STORE=postgres` | API and its parser (not MCP) |
| Neo4j or ArcadeDB | Required with the shipped api profile, which keeps the graph in Neo4j (`GRAPH_STORE` unset); ArcadeDB when `GRAPH_STORE=arcadedb` | API (not MCP) |
| Langfuse | Optional | API |

#### PostgreSQL

- Provide a reachable PostgreSQL database before installing the API. The API
  image runs the shipped database migration during startup, so the application
  login must be allowed to apply those migrations.
- Create the application database, `DATABASE_USER`, and the separate
  `DATABASE_AGENT_USER` role. The migrations create row-level-security policies for that role;
  nothing connects as it, but it must exist. Grant only the permissions
  required by the application and its row-level-security model.
- Supply `DATABASE_HOST`, `DATABASE_NAME`, `DATABASE_USER`, and
  `DATABASE_PASSWORD` through the API Secret.
  `DATABASE_PORT` defaults to `5432`.
- For TLS, provide `PGSSLMODE` and, when required, mount a CA certificate and
  set `PGSSLROOTCERT` to its container path. See
  `examples/integrations/mounted-ca.yaml`.
- PostgreSQL 15 or newer with pgvector 0.8 or newer is needed when it also holds the graph
  (`GRAPH_STORE=postgres`, the way the stack chart runs). Follow the graph-store preparation in the
  configuration reference. With ArcadeDB or Neo4j as the graph store, pgvector is not needed.
- Size the database for the files that wait for their parse: the bytes of an uploaded file stay in it until the parse ends.

#### ArcadeDB graph store

- Use ArcadeDB 26.10 or newer with the Bolt plugin enabled. The application
  uses Bolt for graph queries and the HTTP admin API for server checks and
  index creation.
- Create the target database before the first Specflow graph build. The
  application login must be allowed to create the required types, constraints,
  and indexes. Size and operate ArcadeDB independently of this chart; the
  application guidance recommends at least 4 GB of memory.
- Set `GRAPH_STORE=arcadedb` and supply `GRAPH_STORE_URI`,
  `GRAPH_STORE_USER`, `GRAPH_STORE_PASSWORD`, and `GRAPH_STORE_NAME` to the
  API release (MCP reads through the API and needs none of them). Set `GRAPH_STORE_ADMIN_URI` when the
  admin API cannot be derived from the Bolt host or uses a different port,
  proxy, or TLS endpoint.
- Ensure the relevant Pods can reach both the Bolt endpoint and the HTTP admin
  endpoint. Keep credentials in Kubernetes Secrets; do not place them in a
  values file.

#### Langfuse (optional)

- No Langfuse setting is required when tracing is disabled. Leave
  `LANGFUSE_BASE_URL`, `LANGFUSE_PUBLIC_KEY`, and `LANGFUSE_SECRET_KEY` unset.
- To enable tracing, provision Langfuse externally and provide those three
  settings to the API release. Store the secret key
  in a Kubernetes Secret. `LANGFUSE_HOST` is supported only as a compatibility
  fallback when `LANGFUSE_BASE_URL` is unset.
- Confirm endpoint reachability and TLS trust from the Specflow namespace.
  Langfuse unavailability must not be addressed by installing Langfuse
  resources through this chart.

Provision PostgreSQL, the selected graph store, and optional
Langfuse first; then create or synchronize the component Secrets before
installing the API and the remaining releases in the order below.

## Install all components

Use the same chart version for all releases. First install the API and wait for
its startup migration and readiness checks:

```shell
helm upgrade --install specflow-api ./charts/specflow \
  --namespace specflow \
  --create-namespace \
  --values ./charts/specflow/examples/components/api.yaml \
  --wait
```

Then install the remaining components. They may be installed in parallel after
the API is ready:

```shell
helm upgrade --install specflow-frontend ./charts/specflow \
  --namespace specflow \
  --values ./charts/specflow/examples/components/frontend.yaml

helm upgrade --install specflow-mcp ./charts/specflow \
  --namespace specflow \
  --values ./charts/specflow/examples/components/mcp.yaml
```

Helm does not order separate releases. Plain Helm, Argo CD, Flux, and other
deployment systems should enforce the API-first sequence in their own workflow.
The chart does not add controller-specific ordering annotations.

Environment overrides are normal Helm layers:

```shell
helm upgrade --install specflow-api ./charts/specflow \
  --namespace specflow \
  --values ./charts/specflow/examples/components/api.yaml \
  --values ./environments/production/api.yaml \
  --wait
```

Helm replaces lists instead of merging their entries. An environment overlay
that changes `env`, `envFrom`, `volumes`, or `volumeMounts` must include the
complete desired list.

## Application configuration

Use the Kubernetes-native `env` and `envFrom` values. The component profiles
list every variable explicitly and read each value from the component Secret:

```yaml
env:
  - name: DATABASE_PASSWORD
    valueFrom:
      secretKeyRef:
        name: specflow-api
        key: DATABASE_PASSWORD
```

A literal `env.value` must be a quoted string, and every entry must contain
exactly one of `value` or `valueFrom`. The chart rejects duplicate names and
settings owned by the images or Kubernetes. `envFrom` remains available for
custom profiles, but the shipped component profiles use explicit
`secretKeyRef` entries so their required keys remain visible.

The primary settings for each component are:

| Component | Required or conditional settings |
| --- | --- |
| API | `APP_ENV`; `DATABASE_HOST`, `DATABASE_NAME`, `DATABASE_USER`, `DATABASE_PASSWORD`; `OIDC_ISSUER`, `AUTH_ALLOWED_EMAIL_DOMAINS`; graph-store settings; `API_PORT=8000`; `GRAPH_STATE_DIR=/var/lib/specflow/graph`; `TMPDIR=/var/tmp/specflow` (the GitHub clone checks and the parse's temporary files); `WORKER_HEALTH_PORT=8001` (the parser's liveness port, inside the Pod only: the api checks it and restarts a parser that stops answering); `MCP_RESOURCE_URL`, `MCP_AUDIENCE` and `MCP_CLIENT_IDS` (equal to MCP's) whenever MCP is deployed: unset, the agent routes MCP reads through answer `503 agent_unavailable` and every MCP tool fails with `internal_error` |
| Frontend | `APP_ENV`, `PUBLIC_URL`, `API_INTERNAL_URL`, `OIDC_ISSUER`, `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET`, `SESSION_SECRET` |
| MCP | `APP_ENV`; `API_INTERNAL_URL`; `OIDC_ISSUER`, `AUTH_ALLOWED_EMAIL_DOMAINS`; `MCP_RESOURCE_URL`; `MCP_PORT=8002` (no database or graph-store settings) |

`DRIVE_IDENTITY_EMAIL` is required by the API when Google
Drive operations are enabled. Graph building also requires
`GRAPH_LLM_MODEL`, `GRAPH_SMALL_MODEL`, `GRAPH_EMBEDDING_MODEL`,
`LLM_GATEWAY_URL`, and `LLM_GATEWAY_API_KEY`. Set `GRAPH_EMBEDDING_DIM` to the
selected embedding model's real dimension.

Common optional pass-through settings are grouped below. They are ordinary
`env` entries; the chart does not reinterpret them:

- Database and TLS: `DATABASE_PORT`, `DATABASE_AGENT_USER`, `PGSSLMODE`, `PGSSLROOTCERT`.
- Jira sync (the API only): `ATLASSIAN_SITE_URL` with either `ATLASSIAN_EMAIL` and
  `ATLASSIAN_API_TOKEN` (one account), or `ATLASSIAN_OAUTH_CLIENT_ID`,
  `ATLASSIAN_OAUTH_CLIENT_SECRET`, `ATLASSIAN_TOKEN_KEY` and `PUBLIC_URL`
  (per-user OAuth, which wins when the client ID is set).
- Notion integration (the API only): `NOTION_OAUTH_CLIENT_ID`, `NOTION_OAUTH_CLIENT_SECRET`,
  `NOTION_TOKEN_KEY` and `PUBLIC_URL`; `NOTION_REQUESTS_PER_MINUTE` is optional.
- GitHub integration (the API only; the clone check runs in the API): `GITHUB_APP_CLIENT_ID`,
  `GITHUB_APP_CLIENT_SECRET`, `GITHUB_APP_SLUG`, `GITHUB_TOKEN_KEY` and `PUBLIC_URL`.
  The api example also sets `TMPDIR=/var/tmp/specflow` on a 4Gi disk
  `emptyDir` (`clones`): a clone check needs room for one repository (1 GiB cap)
  and a retry, and `/tmp` stays a small volume.
- Linear integration (the API only, optional): `LINEAR_OAUTH_CLIENT_ID`, `LINEAR_OAUTH_CLIENT_SECRET`,
  `LINEAR_TOKEN_KEY`, `PUBLIC_URL` and, for gap answers, `LINEAR_WEBHOOK_SECRET`.
- Graph store: `GRAPH_STORE`, `GRAPH_STORE_NAME`, `GRAPH_STORE_ADMIN_URI`,
  `GRAPH_STORE_POOL_SIZE`.
- Authentication: `AUTH_JWKS_URL`, `AUTH_API_AUDIENCE`,
  `AUTH_API_CLIENT_IDS`, `AUTH_SUBJECT_CLAIM`, `AUTH_CLIENT_ID_CLAIM`,
  `AUTH_EMAIL_CLAIM`, `AUTH_EMAIL_VERIFIED_CLAIM`, `AUTH_TOKEN_TYPE`,
  `AUTH_TOKEN_TYPE_CLAIM`, `AUTH_TOKEN_TYPE_VALUE`,
  `AUTH_IGNORED_AUDIENCES`.
- MCP and frontend: `MCP_AUDIENCE`, `MCP_CLIENT_IDS`, `MCP_ALLOWED_HOSTS`,
  `MCP_ALLOWED_ORIGINS`, `OIDC_INTERNAL_URL`, `MCP_PUBLIC_URL`,
  `MCP_CLIENT_ID`, `MCP_SERVER_NAME`.
- Models and tracing: `GRAPH_EMBEDDING_DIM`, `GRAPH_LLM_CONCURRENCY`,
  `LANGFUSE_BASE_URL`, `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, and the
  compatibility fallback `LANGFUSE_HOST`.
- Diagnostics: `LOGS_LEVEL`, `LOGS_STDOUT_LEVEL`, `LOGS_RAISE_EXCEPTIONS`,
  `WORKER_DIAG_STATE`,
  `OPENAI_AGENTS_DISABLE_TRACING`, `OMP_NUM_THREADS`.
- Google credential chain of the Drive import when workload identity is unavailable:
  `GOOGLE_APPLICATION_CREDENTIALS`.

`DATABASE_PORT` defaults to `5432`, and `DATABASE_AGENT_USER` defaults to
`specflow_agent` in the application.

See the
[Specflow configuration reference](https://github.com/griddynamics/specflow/blob/main/docs/configuration.md)
for defaults and optional authentication, graph, model, tracing, and
provider settings. Use `GRAPH_STORE_*`; the transitional graph-backend aliases
are not part of this chart's public contract.

## Images and component contracts

`image.tag` defaults to the chart `appVersion`. Set either a tag or a
`sha256:<64 hexadecimal characters>` digest. Component image defaults are
provided by the four profiles, not selected secretly in a template.

The chart enforces contracts that prevent known unsafe combinations:

- API runs one replica with `Recreate`, without an HPA, because the image runs
  an unlocked database migration before serving traffic and the graph run files are on its volume.
- API needs `terminationGracePeriodSeconds` of at least 30: on SIGTERM it stops its parser first (the parser gets
  15 s to give its job back, then is killed after 20 s). The api profile gives the container 4 CPU and 4 GiB: the parser
  runs inside that limit. A parse that goes over it restarts the whole container.
- API always mounts `/var/lib/specflow/graph`. The default chart uses an
  ephemeral `emptyDir`; the API component profile creates a retained PVC.
- MCP runs its own `specflow-mcp` image (the `mcp` extra only, no migration). Its
  `command` must be empty or `[specflow, mcp]`; the API startup command that
  runs the migration is refused.

## Persistence

The API component profile creates a PVC for graph-build state:

```yaml
persistence:
  enabled: true
  existingClaim: ""
  name: graph-state
  mountPath: /var/lib/specflow/graph
  size: 5Gi
  accessModes: [ReadWriteOnce]
  storageClass: ""
  retain: true
  annotations: {}
```

Set `existingClaim` instead of `enabled` to use a pre-created PVC. The two
options are mutually exclusive. `retain: true` adds Helm's `keep` policy, so
uninstalling the release leaves chart-created data behind; delete such PVCs
explicitly when they are no longer needed. A non-empty `mountPath` with neither
option uses an `emptyDir`, which is suitable for rendering and evaluation but
not durable production API state.

## Routing

`routing.type` is one of `none`, `ingress`, or `httpRoute` and requires an
enabled Service. Paths are explicit and use `Prefix` or `Exact` semantics.

Ingress-nginx and Traefik use the standard Ingress template:

```shell
helm template specflow-frontend ./charts/specflow \
  --values ./charts/specflow/examples/components/frontend.yaml \
  --values ./charts/specflow/examples/integrations/ingress-nginx.yaml
```

The same command works with `ingress-traefik.yaml`. Controller-specific
behavior belongs in annotations or separately owned `extraObjects`.

Envoy Gateway, Traefik Gateway, and other Gateway API implementations use the
standard HTTPRoute template:

```shell
helm template specflow-frontend ./charts/specflow \
  --values ./charts/specflow/examples/components/frontend.yaml \
  --values ./charts/specflow/examples/integrations/gateway-api.yaml
```

The referenced Gateway and its listeners are not created by this chart. The MCP
profile exposes only `/mcp` and `/.well-known/oauth-protected-resource` when a
route overlay is enabled.

## External Secrets Operator

The chart does not install ESO or a secret store. The
`examples/integrations/external-secrets.yaml` overlay shows a component-owned
`ExternalSecret` rendered through `extraObjects` and consumed by the profile's
explicit `secretKeyRef` entries:

```shell
helm template specflow-api ./charts/specflow \
  --values ./charts/specflow/examples/components/api.yaml \
  --values ./charts/specflow/examples/integrations/external-secrets.yaml
```

Install compatible ESO CRDs and create the referenced `SecretStore` or
`ClusterSecretStore` first. The pattern works with any backend supported by
ESO; only the external store configuration changes.

## Secrets Store CSI Driver and mounted files

The `secrets-store-csi.yaml` overlay demonstrates a `SecretProviderClass`, a
CSI volume and mount, and a synced Kubernetes Secret consumed by explicit
`secretKeyRef` entries. Install the driver and provider first. Its `parameters`
block is provider-specific; replace the AWS example for another backend.

The `mounted-ca.yaml` overlay shows the same generic volumes interface for a
PostgreSQL CA stored in a Kubernetes Secret. Set `PGSSLROOTCERT` in the
`specflow-api` Secret to the mounted path. The same interface mounts any other
file the API needs.

The chart never installs a CSI driver or provider and never creates raw Secret
values.

## Extra objects

`extraObjects` accepts YAML objects or trusted templated strings. It is useful
for component-specific `ExternalSecret`, `SecretProviderClass`, `Certificate`,
`ServiceMonitor`, `NetworkPolicy`, or controller middleware resources:

```yaml
extraObjects:
  - apiVersion: monitoring.coreos.com/v1
    kind: ServiceMonitor
    metadata:
      name: '{{ include "specflow.fullname" . }}'
    spec:
      selector:
        matchLabels:
          app.kubernetes.io/instance: '{{ .Release.Name }}'
```

Treat `extraObjects` as trusted Helm input because it is evaluated with `tpl`.
An object must have exactly one owner: do not repeat a shared object in several
Specflow releases. Install cluster-wide controllers, stores, shared
configuration objects, and shared policies separately.

## Scaling and availability

When autoscaling is disabled, set `replicaCount: 0` to stop a component while
leaving its release resources in place. Its Service and route, if configured,
remain but have no ready endpoints. The API may be
set only to `0` or `1`, so bringing it back starts its migration as a singleton.

Set `autoscaling.enabled=true` to render an `autoscaling/v2` HPA. At least one
CPU or memory target is required. API autoscaling is rejected until migrations
gain a distributed lock or move into a reliable migration Job. HPA-controlled
components use `autoscaling.minReplicas`; this chart does not support HPA
scale-to-zero with its CPU and memory metrics.

Set `podDisruptionBudget.enabled=true` and exactly one of `minAvailable` or
`maxUnavailable`; set the other to `null`. Do not configure a PDB that prevents
all voluntary disruptions for a single-replica component.

## Service accounts and workload identity

The chart creates a ServiceAccount by default with token automount disabled.
Use annotations for your cluster's workload identity mechanism, or reference an
existing account:

```yaml
serviceAccount:
  create: false
  name: specflow-api
  annotations: {}
  automountServiceAccountToken: false
```

Enable token automount only when the workload actually calls the Kubernetes
API.

## Validate a change

From this chart directory:

```shell
jq empty values.schema.json
helm lint --strict .

for component in api frontend mcp site; do
  helm template "specflow-${component}" . \
    --namespace specflow \
    --values "examples/components/${component}.yaml" >/dev/null
done

helm unittest .
helm package . --destination /tmp
```

Render integration overlays together with the matching component profile.
Validate built-in and Gateway API resources with `kubeconform` when it is
available, then test the four releases against disposable external services in
a real cluster before publishing.

## Versioning

The chart `version` follows SemVer for its values and Kubernetes-resource
contract. Breaking changes increment the major version, additive features the
minor version, and fixes the patch version. `appVersion` identifies the default
compatible Specflow image release; image tags may be overridden independently
for controlled rollouts.

The chart intentionally excludes databases,
Langfuse, OIDC providers, secret controllers, CSI drivers, ingress controllers,
KEDA, oauth2-proxy, StatefulSets, Argo CD/Flux resources, and cloud-specific
gateway objects.
