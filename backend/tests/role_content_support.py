"""What each role image holds: entrypoint modules, distributions present and absent (one source).

Read by the docker-gated image test (``test_specflow_images.py``) and by the offline role tests
(``test_specflow_role_imports.py``, ``test_specflow_role_packaging.py``).
"""

from __future__ import annotations

# Role -> (entrypoint modules that import, distributions that must be installed, distributions that must be absent).
# Absence is checked by DISTRIBUTION name, not by module: `opentelemetry`, `httpx2`, `anyio` and the module `dotenv`
# (distribution `python-dotenv`, pulled in by pydantic-settings) are legitimately present in mcp.
# `dotenv` below is the separate PyPI distribution of that name, which only the parse extra installs; Docling's
# distribution is `docling-slim`. `mcp` and `uvicorn` are not in the absent sets of the other roles: openai-agents
# requires `mcp`, which requires `uvicorn`.
# The api image also runs the parser (`specflow worker`, a child process of the api: api.parser_process), so it carries
# the `parse` extra; that the api process itself imports none of it is test_specflow_role_imports.py's check.
ROLE_IMAGE_CONTENT = {
    "api": (
        ("api.server", "api.app", "api.parser_process", "db.migrate", "health", "worker.run", "worker.parse"),
        (
            "fastapi",
            "uvicorn",
            "sqlalchemy",
            "alembic",
            "asyncpg",
            "openai-agents",
            "numpy",
            "neo4j",
            "anthropic",
            "claude-agent-sdk",
            "langfuse",
            "dotenv",
            "docling-slim",
            "docling-core",
        ),
        ("pytigergraph",),  # the tigergraph extra is not installed
    ),
    "mcp": (
        ("mcp_server.server", "mcp_server.app"),
        ("mcp", "starlette", "uvicorn", "httpx", "pyjwt", "pydantic", "pydantic-settings", "pyyaml"),
        (
            "openai",
            "openai-agents",
            "sqlalchemy",
            "asyncpg",
            "alembic",
            "fastapi",
            "neo4j",
            "google-api-core",
            "anthropic",
            "claude-agent-sdk",
            "langfuse",
            "docling-slim",
            "docling-core",
            "numpy",
            "google-api-python-client",
        ),
    ),
}
