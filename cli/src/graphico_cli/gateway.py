"""The LLM gateway as the engine calls it: ``LLM_GATEWAY_URL`` is the OpenAI SDK ``base_url`` (no ``/v1`` added).

One embeddings request (the engine's own preflight, ``backend/src/health.py``) proves the URL, the key and the
embedding model at once, and its vector length is the ``GRAPH_EMBEDDING_DIM`` the graph store must be created with.
"""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass
from typing import Final

import httpx

DEFAULT_DIM: Final = 1536  # the engine's value when GRAPH_EMBEDDING_DIM is unset (.env.example)
TIMEOUT: Final = 15.0
# Dimensions of common embedding models, by the name after the provider prefix ("openai/...").
KNOWN_DIMENSIONS: Final = {
    "text-embedding-3-small": 1536,
    "text-embedding-3-large": 3072,
    "text-embedding-ada-002": 1536,
}


@dataclass(frozen=True, slots=True)
class Probe:
    """The answer to one embeddings request: ``status`` is None when the gateway was not reached."""

    status: int | None
    dimension: int | None = None
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.status == httpx.codes.OK and self.dimension is not None


def known_dimension(model: str) -> int | None:
    return KNOWN_DIMENSIONS.get(model.strip().rsplit("/", 1)[-1].lower())


def parse_dimension(value: str) -> int | None:
    """A positive whole number, else None."""

    text = value.strip()
    return int(text) if text.isdigit() and int(text) > 0 else None


def probe(url: str, key: str, model: str, client: httpx.Client | None = None) -> Probe:
    """POST ``{url}/embeddings`` as the engine does; a non-JSON or vector-less answer counts as unreadable."""

    try:
        with nullcontext(client) if client else httpx.Client(timeout=TIMEOUT) as http:
            response = http.post(
                f"{url.rstrip('/')}/embeddings",
                headers={"Authorization": f"Bearer {key}"},
                json={"model": model, "input": "preflight", "encoding_format": "float"},
            )
    except httpx.HTTPError as error:
        return Probe(None, error=type(error).__name__)
    if response.status_code != httpx.codes.OK:
        return Probe(response.status_code)
    try:
        vector = response.json()["data"][0]["embedding"]
    except (ValueError, KeyError, IndexError, TypeError):
        return Probe(response.status_code, error="unreadable answer")
    return Probe(response.status_code, len(vector) if isinstance(vector, list) and vector else None)


def hint(result: Probe, url: str) -> str:
    """What to check for a failed probe, by its HTTP status."""

    if result.status is None:
        return "check LLM_GATEWAY_URL and the network or VPN"
    if result.status in (httpx.codes.UNAUTHORIZED, httpx.codes.FORBIDDEN):
        return "check LLM_GATEWAY_API_KEY"
    if result.status == httpx.codes.NOT_FOUND:
        return f"check LLM_GATEWAY_URL: the engine calls {url.rstrip('/')}/embeddings and /chat/completions"
    if result.status in (httpx.codes.BAD_REQUEST, httpx.codes.UNPROCESSABLE_ENTITY):
        return "check GRAPH_EMBEDDING_MODEL: the gateway refused it"
    return "check the gateway's status page, then try again"


def embedding_dimension(values: dict[str, str], client: httpx.Client | None = None) -> int | None:
    """The dimension to configure for ``values``' embedding model: a known model's, else what the gateway returns."""

    model = values.get("GRAPH_EMBEDDING_MODEL", "")
    if not model:
        return None
    known = known_dimension(model)
    if known is not None:
        return known
    url, key = values.get("LLM_GATEWAY_URL", ""), values.get("LLM_GATEWAY_API_KEY", "")
    if not url or not key:
        return None
    return probe(url, key, model, client).dimension
