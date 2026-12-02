# Relative to backend/. The root Makefile passes an absolute path down.
ENV_FILE ?= ../.env.local

.PHONY: setup models lint unit-test check test-graph-live graph-bench \
	db-upgrade db-revision api worker temporal-check image-test rss-test

# The dev venv installs every extra (api, mcp, worker, gcp, aws, parse): the tests import every role's code. The images
# install only their role's extras. CI (CI=true) skips the model download: its unit job fetches them once into a cached
# folder, and the other jobs never read them.
setup:
	uv sync --extra api --extra mcp --extra worker --extra gcp --extra aws --extra parse
	@if [ -z "$$CI" ]; then $(MAKE) --no-print-directory models; fi

# The Docling models the parser tests read: pinned revisions (scripts/fetch_docling_models.py) into
# .docling-models, which tests/conftest.py uses when DOCLING_ARTIFACTS_PATH is unset. Skips what is there.
models:
	uv run python scripts/fetch_docling_models.py

lint:
	uv run ruff check src examples tests migrations scripts

# Parallel over all CPUs (pytest-xdist); loadfile keeps each test file in one process, so module fixtures load
# once. A plain `uv run pytest <file>` still runs in one process.
unit-test:
	uv run pytest -n auto --dist loadfile

check: lint unit-test

# The live graph suites against one store: `make test-graph-live STORE=neo4j|arcadedb|postgres`. The connection is
# read from the environment and the env file (GRAPH_STORE_URI, _USER, _PASSWORD, _NAME, _ADMIN_URI; for neo4j the
# NEO4J_* names still work); the target never starts a server. Use a database or schema that holds nothing you need:
# the suites create and delete their own test projects, and on ArcadeDB a database that did not exist is dropped
# again at the end. A suite for another store skips with its reason (docs/configuration.md "Live tests").
STORE ?= neo4j
GRAPH_LIVE_TESTS := tests/test_graph_probes.py tests/test_graph_core_live.py tests/test_graph_reader_live.py \
	tests/test_graph_build_live.py tests/test_graph_update_live.py tests/test_graph_verify_live.py \
	tests/test_graph_infer_live.py tests/test_graph_renamed_ontology_live.py tests/test_graph_estimate_live.py \
	tests/test_graph_golden_live.py tests/test_graph_neo4j_live.py tests/test_store_arcadedb_live.py \
	tests/test_store_postgres_integration.py $(sort $(wildcard tests/test_graph_plan_*_live.py)) \
	$(sort $(wildcard tests/test_graph_gap_*_live.py))

test-graph-live:
	@case "$(STORE)" in neo4j|arcadedb|postgres) ;; *) echo "test-graph-live: STORE must be neo4j, arcadedb or postgres, got: $(STORE)" >&2; exit 2;; esac
	SPECFLOW_TEST_GRAPH_STORE=$(STORE) uv run --env-file $(ENV_FILE) pytest $(GRAPH_LIVE_TESTS) -q -rs

# The cross-store benchmark (examples/graph_bench.py): `make graph-bench ARGS="replay --project ..."`. The script reads
# the graph through the store probes of tests/graph_probes, so tests/ is on its import path; its outputs go under
# ../.graph-bench/ (git-ignored).
graph-bench:
	PYTHONPATH=tests uv run --env-file $(ENV_FILE) python examples/graph_bench.py $(ARGS)

db-upgrade:
	uv run --env-file $(ENV_FILE) alembic upgrade head

db-revision:
	@test -n "$(MSG)" || { echo 'MSG is required: make db-revision MSG="describe the change"' >&2; exit 1; }
	uv run --env-file $(ENV_FILE) alembic revision -m "$(MSG)" $(ALEMBIC_ARGS)

# Host processes (settings from the env file: localhost values).
api:
	uv run --env-file $(ENV_FILE) specflow api

worker:
	uv run --env-file $(ENV_FILE) specflow worker

# Reaches TEMPORAL_ADDRESS in TEMPORAL_NAMESPACE and nothing else; exit 0 = reachable.
define TEMPORAL_CHECK
import asyncio, os, sys
from temporalio.api.workflowservice.v1 import DescribeNamespaceRequest
from temporalio.client import Client

address = os.environ.get("TEMPORAL_ADDRESS", "")
namespace = os.environ.get("TEMPORAL_NAMESPACE", "")
if not address or not namespace:
    sys.exit("TEMPORAL_ADDRESS and TEMPORAL_NAMESPACE must be set")

async def probe():
    client = await Client.connect(address, namespace=namespace)
    await client.workflow_service.describe_namespace(DescribeNamespaceRequest(namespace=namespace))

try:
    asyncio.run(asyncio.wait_for(probe(), 10))
except Exception as exc:
    sys.exit("temporal unreachable: " + type(exc).__name__)
endef
export TEMPORAL_CHECK

temporal-check:
	uv run --env-file $(ENV_FILE) python -c "$$TEMPORAL_CHECK"

# Image tests need docker and the built images (root `make images` builds them first).
image-test:
	SPECFLOW_TEST_IMAGES=1 uv run pytest tests/test_specflow_images.py -q -rs

# AC-4.2 on Linux: the upload memory test in a throwaway Python container (no image of
# ours). backend/ is mounted read-only; the virtualenv and caches stay in the container.
rss-test:
	docker run --rm -v "$(CURDIR):/src:ro" -w /src \
		-e UV_PROJECT_ENVIRONMENT=/tmp/venv -e UV_CACHE_DIR=/tmp/uv-cache \
		-e PYTHONDONTWRITEBYTECODE=1 -e SPECFLOW_IMAGE_RSS=1 \
		python:3.12.13-slim-bookworm sh -c \
		"pip install -q uv==0.11.21 && uv sync -q --frozen --no-editable --extra api --extra worker --extra gcp --extra aws && uv run --no-sync pytest -p no:cacheprovider -q -rs tests/test_specflow_images.py -k rss"
