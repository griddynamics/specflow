# Deploying Specflow with the Helm chart

This guide installs the whole product with the stack chart [`specflow-stack`](../specflow-stack/README.md): one
Secret, one release, one `helm test`. The stack installs four workloads: the `api` (which runs the parser as its child
process), the `frontend`, the `mcp` server and the landing page `site` (optional).

An installation that already runs separate releases of the component chart keeps working: see
[Appendix: separate releases](#appendix-separate-releases). To move it to the stack chart, follow
[Upgrade: fewer services](../../docs/upgrade-fewer-services.md).

## 1. What you need first

| You provide | Notes |
| --- | --- |
| Kubernetes 1.25 or newer and Helm 3 | A default StorageClass, or one you name in your values (the api keeps a 5 GiB volume) |
| PostgreSQL 15 or newer with pgvector 0.8 or newer | It holds the application data, the graph, the parse queue and the bytes of a file until it is parsed |
| An identity provider | Keycloak or any OpenID Connect provider. Only Keycloak has been run against the product |
| A model endpoint | An OpenAI-compatible endpoint (`LLM_GATEWAY_URL`) that serves the three graph models |

Nothing else: no workflow engine, no object storage bucket, no graph server.

## 2. Prepare PostgreSQL

Create the application role, the database, the second role and the extension. Run this once, as an administrator
(`backend/postgres-init/10-specflow-roles.sh` is the reference):

```sql
CREATE ROLE specflow LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS PASSWORD '<database-password>';
CREATE DATABASE specflow OWNER specflow;
CREATE ROLE specflow_agent LOGIN NOSUPERUSER NOBYPASSRLS PASSWORD '<other-password>';
\c specflow
CREATE EXTENSION IF NOT EXISTS vector;
```

The api creates the schema on its first start (`specflow migrate`). The role `specflow_agent` (`DATABASE_AGENT_USER`)
must exist, because the migrations create row-level-security policies for it. Nothing connects as that role.

## 3. Create the Secret

Write the settings into one env file in a secure directory outside the repository, and create the Secret `specflow`
from it:

```dotenv
APP_ENV=prod
DATABASE_HOST=postgres.example.com
DATABASE_NAME=specflow
DATABASE_USER=specflow
DATABASE_PASSWORD=<database-password>
OIDC_ISSUER=https://id.example.com/realms/specflow
AUTH_API_AUDIENCE=specflow-api
AUTH_API_CLIENT_IDS=specflow-web
AUTH_ALLOWED_EMAIL_DOMAINS=example.com
LLM_GATEWAY_URL=https://llm.example.com
LLM_GATEWAY_API_KEY=<gateway-key>
GRAPH_LLM_MODEL=<model name>
GRAPH_SMALL_MODEL=<smaller model name>
GRAPH_EMBEDDING_MODEL=<embedding model name>
GRAPH_EMBEDDING_DIM=<vector size of the embedding model>
MCP_RESOURCE_URL=https://mcp.example.com/mcp
MCP_AUDIENCE=https://mcp.example.com/mcp
MCP_CLIENT_IDS=specflow-mcp
PUBLIC_URL=https://specflow.example.com
OIDC_CLIENT_ID=specflow-web
OIDC_CLIENT_SECRET=<client-secret>
SESSION_SECRET=<at least 32 random bytes>
MCP_PUBLIC_URL=https://mcp.example.com/mcp
MCP_CLIENT_ID=specflow-mcp
```

The list of keys, by component, with the optional integrations, is in the
[stack chart README](../specflow-stack/README.md#the-secret-specflow). A required key that is missing leaves its Pod
in `CreateContainerConfigError`. The stack sets `AUTH_TOKEN_TYPE=keycloak`; for another provider see
[`docs/mcp-server/auth.md`](../../docs/mcp-server/auth.md#provider-recipes).

```shell
: "${SECRET_INPUT_DIR:?set SECRET_INPUT_DIR to a secure directory outside this repository}"

kubectl create namespace specflow
kubectl --namespace specflow create secret generic specflow \
  --from-env-file="$SECRET_INPUT_DIR/specflow.env"
```

Do not commit the env file. ESO or CSI can create the Secret instead; the component chart has examples under
`examples/integrations/`.

## 4. Install

Publish the frontend and the mcp server in your own values file (`my-values.yaml`). The stack publishes nothing by
default. The format of `routing` is that of the [component chart](README.md#routing); for example:

```yaml
frontend:
  routing:
    type: ingress
    hostnames: [specflow.example.com]
    ingress:
      className: nginx
      tls:
        - secretName: specflow-tls
          hosts: [specflow.example.com]
mcp:
  routing:
    type: ingress
    hostnames: [mcp.example.com]
    ingress:
      className: nginx
      tls:
        - secretName: specflow-mcp-tls
          hosts: [mcp.example.com]
```

Then install the chart. The api runs the migration on its start, so allow it time:

```shell
helm install specflow oci://registry-1.docker.io/griddynamics/specflow-stack \
  --version 0.3.0 \
  --namespace specflow \
  --values my-values.yaml \
  --wait --timeout 15m
```

Leave the landing page out with `--set site.enabled=false`. The images are `griddynamics/specflow-api`, `-frontend`,
`-mcp` and `-site`; the tag defaults to the chart's `appVersion`.

## 5. Check the installation

```shell
helm test specflow --namespace specflow --logs
```

`helm test` runs `specflow preflight` in a Pod with the api image and the api's environment. It checks the database,
the graph store (server 15+, pgvector 0.8+), the identity provider and the model endpoint, and names the one that does
not answer. Fix that dependency, then run the test again.

```shell
helm list --namespace specflow
kubectl get deployments,pods,services,pvc --namespace specflow
kubectl logs deployment/specflow-api --namespace specflow
```

## What the api needs to run

- One replica, strategy `Recreate`, and its volume: the chart refuses more. The volume `api.persistence` (5 GiB,
  kept when the release is removed) holds the graph build files.
- 4 CPU and 4 GiB of memory for the container. The parser runs inside that limit: a parse that goes over it restarts the
  whole container, which also stops a graph build or an import that runs in it.
- A termination grace period of at least 30 s (the chart checks it).
- A writable disk volume for `TMPDIR` (the example profile has one, 4 GiB): clone checks of the GitHub integration and
  the parse's temporary files go there.

## Appendix: separate releases

The component chart [`specflow`](README.md) installs one component per release. Use this way for an installation that
runs it today. Install the API first, because it runs the database migration, and use the release names below: the
frontend profile expects the API Service at `http://specflow-api:8000`.

### A1. Prepare the namespace and the Secrets

```shell
NAMESPACE=specflow
CHART=./charts/specflow

kubectl create namespace "$NAMESPACE" \
  --dry-run=client \
  --output yaml |
kubectl apply -f -
```

Each component expects its own Kubernetes Secret:

| Component | Secret |
| --- | --- |
| API | `specflow-api` |
| Frontend | `specflow-frontend` |
| MCP | `specflow-mcp` |

You can print the required keys for a component with:

```shell
sed -n '/^env:/,/^envFrom:/p' \
  "$CHART/examples/components/api.yaml" |
sed -n 's/^  - name: //p'
```

Replace `api.yaml` with the other component filename as needed.

Prepare the env files in a secure directory outside the repository. Set the directory explicitly in your shell; the
guard exits instead of silently using a repository-local path:

```shell
: "${SECRET_INPUT_DIR:?set SECRET_INPUT_DIR to a secure directory outside this repository}"
```

The expected files are `$SECRET_INPUT_DIR/api.env`, `frontend.env` and `mcp.env`. Their format is:

```dotenv
APP_ENV=prod
DATABASE_HOST=postgres.example.com
DATABASE_NAME=specflow
DATABASE_USER=specflow
DATABASE_PASSWORD=<database-password>
```

Include every key referenced by the corresponding component profile. The format above is the API's; `mcp.env` holds
only the keys of `mcp.yaml` (`APP_ENV`, the OIDC and MCP settings; no `DATABASE_*` or `GRAPH_STORE_*` keys: MCP calls the
API at `API_INTERNAL_URL`). When MCP is deployed, `api.env` also carries `MCP_RESOURCE_URL`, `MCP_AUDIENCE` and
`MCP_CLIENT_IDS` with the same values as `mcp.env`, and the same `AUTH_*` claim profile: the API serves the agent routes
MCP reads through only with them (unset, they answer `503 agent_unavailable` and every MCP tool fails with
`internal_error`), and it verifies the MCP token itself. Remove unused optional entries from your copy of the profile.
`PGSSLROOTCERT` is optional and only needed when mounting a PostgreSQL CA.

The api profile keeps the graph in PostgreSQL (`GRAPH_STORE` is `postgres`): the store takes its whole login from
`DATABASE_*`. To use ArcadeDB instead, set `GRAPH_STORE` to `arcadedb` in your copy of the profile and add the entries
`GRAPH_STORE_URI`, `GRAPH_STORE_USER` and `GRAPH_STORE_PASSWORD`, each from the `specflow-api` Secret.

Create or update the Secrets:

```shell
for component in api frontend mcp; do
  kubectl --namespace "$NAMESPACE" create secret generic "specflow-$component" \
    --from-env-file="$SECRET_INPUT_DIR/$component.env" \
    --dry-run=client \
    --output yaml |
  kubectl apply -f -
done
```

Do not commit the environment files.

### A2. Deploy the API first

The API runs database migrations during startup, so install it first and wait until it is ready:

```shell
helm upgrade --install specflow-api "$CHART" \
  --namespace "$NAMESPACE" \
  --values "$CHART/examples/components/api.yaml" \
  --wait \
  --timeout 10m
```

The API profile:

- Runs one replica using `Recreate` when enabled; set `replicaCount: 0` to stop it.
- Gives the container 4 CPU and 4 GiB: the parser runs inside it.
- Creates a retained PVC for `/var/lib/specflow/graph`.
- Mounts a disk volume for `TMPDIR` (`/var/tmp/specflow`).
- Exposes an internal Service on port `8000`.
- Does not create a public route by default.

If the cluster has no default StorageClass, provide one in an environment overlay:

```yaml
persistence:
  storageClass: standard
```

Then deploy with both files:

```shell
helm upgrade --install specflow-api "$CHART" \
  --namespace "$NAMESPACE" \
  --values "$CHART/examples/components/api.yaml" \
  --values ./environments/production/api.yaml \
  --wait \
  --timeout 10m
```

### A3. Deploy the frontend

Ensure the frontend Secret contains:

```dotenv
API_INTERNAL_URL=http://specflow-api:8000
```

Then install:

```shell
helm upgrade --install specflow-frontend "$CHART" \
  --namespace "$NAMESPACE" \
  --values "$CHART/examples/components/frontend.yaml" \
  --wait \
  --timeout 10m
```

The base profile exposes only a cluster-internal Service on port `3000`.

For ingress-nginx:

```shell
helm upgrade --install specflow-frontend "$CHART" \
  --namespace "$NAMESPACE" \
  --values "$CHART/examples/components/frontend.yaml" \
  --values "$CHART/examples/integrations/ingress-nginx.yaml" \
  --wait \
  --timeout 10m
```

Copy the integration file and replace `specflow.example.com` and `specflow-tls` before using it in production.
Equivalent examples exist for Traefik and Gateway API.

### A4. Deploy MCP

Before MCP, check that the API's secret holds `MCP_RESOURCE_URL`, `MCP_AUDIENCE` and `MCP_CLIENT_IDS` (the same values as
MCP's); without them the API's agent routes answer `503 agent_unavailable` and every MCP tool fails.

```shell
helm upgrade --install specflow-mcp "$CHART" \
  --namespace "$NAMESPACE" \
  --values "$CHART/examples/components/mcp.yaml" \
  --wait \
  --timeout 10m
```

MCP has its own image (`griddynamics/specflow-mcp`, the `mcp` extra only, no migration) whose startup command is
`specflow mcp`, so the profile sets `command: []`. The chart refuses the API startup command for this component. It
exposes an internal Service on port `8002`.

For public MCP routing, use an environment overlay that exposes only:

```yaml
routing:
  type: ingress
  hostnames:
    - mcp.example.com
  paths:
    - path: /mcp
      pathType: Prefix
    - path: /.well-known/oauth-protected-resource
      pathType: Prefix
  ingress:
    className: nginx
    annotations: {}
    tls:
      - secretName: specflow-mcp-tls
        hosts:
          - mcp.example.com
  httpRoute:
    parentRefs: []
    annotations: {}
```

Do not expose MCP health endpoints publicly.

### A5. Deploy the landing page (optional)

```shell
helm upgrade --install specflow-site "$CHART" \
  --namespace "$NAMESPACE" \
  --values "$CHART/examples/components/site.yaml" \
  --wait \
  --timeout 5m
```

It needs no Secret.

### A6. Verify the deployment

```shell
helm list --namespace "$NAMESPACE"

kubectl get deployments,pods,services,pvc \
  --namespace "$NAMESPACE"

kubectl rollout status deployment/specflow-api \
  --namespace "$NAMESPACE"

kubectl rollout status deployment/specflow-frontend \
  --namespace "$NAMESPACE"

kubectl rollout status deployment/specflow-mcp \
  --namespace "$NAMESPACE"
```

Inspect logs when a component does not become ready:

```shell
kubectl logs deployment/specflow-api \
  --namespace "$NAMESPACE" \
  --all-containers

kubectl describe pod \
  --namespace "$NAMESPACE" \
  --selector app.kubernetes.io/instance=specflow-api
```

A Pod failing with `CreateContainerConfigError` usually means its component Secret or one of the referenced Secret keys
is missing. The separate releases have no `helm test`; to run the preflight, start a Pod from the api image with the
api's environment and run `specflow preflight`.
