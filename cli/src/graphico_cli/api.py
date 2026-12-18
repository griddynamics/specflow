"""REST client of the local api (port 8100). It mints its own short-lived API token."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, Final

import httpx

from graphico_cli import issuer, state
from graphico_cli.stack import API_PORT

BASE_URL: Final = f"http://127.0.0.1:{API_PORT}"
V1: Final = "/api/v1"
CHUNK: Final = 1024 * 1024


class ApiError(RuntimeError):
    """The api answered with an error (``code`` is its error code when it sent one)."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(f"{message} ({code}, HTTP {status})" if code else f"{message} (HTTP {status})")
        self.status = status
        self.code = code


class StackUnreachableError(ApiError):
    """The api could not be reached at all (no HTTP answer): the stack is down or still starting."""

    def __init__(self, message: str) -> None:
        RuntimeError.__init__(self, message)
        self.status = 0
        self.code = "stack_unreachable"


NOT_RUNNING: Final = "the stack is not running: start it with `graphico up` (or u on the Home screen)"


def _unreachable(error: httpx.TransportError) -> StackUnreachableError:
    if isinstance(error, httpx.ConnectError):
        return StackUnreachableError(NOT_RUNNING)
    return StackUnreachableError(f"the api did not answer ({type(error).__name__}): check `graphico status`")


def _error(response: httpx.Response) -> ApiError:
    code, message = "", response.reason_phrase
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        inner = body.get("error", body)
        if isinstance(inner, dict):
            code = str(inner.get("code", ""))
            message = str(inner.get("message", message))
    return ApiError(response.status_code, code, message)


def default_token() -> str:
    config = state.load()
    return issuer.mint_token("api", user_id=config.user_id, email=config.email)


def _chunks(path: Path) -> Iterator[bytes]:
    with path.open("rb") as handle:
        while block := handle.read(CHUNK):
            yield block


class Api:
    """Thin calls over ``/api/v1``; every method raises ``ApiError`` on a non-2xx answer."""

    def __init__(
        self,
        *,
        token: Callable[[], str] = default_token,
        transport: httpx.BaseTransport | None = None,
        base_url: str = BASE_URL,
    ) -> None:
        self._token = token
        self._http = httpx.Client(base_url=base_url, transport=transport, timeout=httpx.Timeout(30.0, read=600.0))

    def close(self) -> None:
        self._http.close()

    def _call(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        headers = {"Authorization": f"Bearer {self._token()}", **kwargs.pop("headers", {})}
        try:
            response = self._http.request(method, V1 + path, headers=headers, **kwargs)
        except httpx.TransportError as error:
            raise _unreachable(error) from error
        if response.status_code >= httpx.codes.BAD_REQUEST:
            raise _error(response)
        return response

    def _json(self, method: str, path: str, **kwargs: Any) -> Any:
        response = self._call(method, path, **kwargs)
        return response.json() if response.content else None

    # Projects
    def list_projects(self) -> list[dict[str, Any]]:
        return list(self._json("GET", "/projects", params={"limit": 100})["items"])

    def create_project(self, name: str) -> dict[str, Any]:
        return dict(self._json("POST", "/projects", json={"name": name}))

    def get_project(self, project_id: str) -> dict[str, Any]:
        return dict(self._json("GET", f"/projects/{project_id}"))

    # Sources
    def sources_status(self, project_id: str) -> dict[str, Any]:
        return dict(self._json("GET", f"/projects/{project_id}/sources", params={"batches": "1"}))

    def start_upload(self, project_id: str, expected_files: int, name: str | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"expected_files": expected_files}
        if name:
            body["name"] = name
        return dict(self._json("POST", f"/projects/{project_id}/sources/uploads", json=body))

    def upload_file(self, project_id: str, source_id: str, path: Path, media_type: str) -> dict[str, Any]:
        headers = {"Content-Type": media_type, "Content-Length": str(path.stat().st_size)}
        return dict(
            self._json(
                "POST",
                f"/projects/{project_id}/sources/{source_id}/files",
                params={"filename": path.name},
                content=_chunks(path),
                headers=headers,
            )
        )

    def end_upload(self, project_id: str, source_id: str) -> dict[str, Any] | None:
        response = self._call("POST", f"/projects/{project_id}/sources/{source_id}/end")
        return response.json() if response.status_code != httpx.codes.NO_CONTENT else None

    # Graph build, plan, gaps
    def start_build(self, project_id: str) -> dict[str, Any]:
        return dict(self._json("POST", f"/projects/{project_id}/graph_build"))

    def build_status(self, project_id: str) -> dict[str, Any]:
        return dict(self._json("GET", f"/projects/{project_id}/graph_build"))

    def start_plan(self, project_id: str) -> dict[str, Any]:
        return dict(self._json("POST", f"/projects/{project_id}/plan"))

    def plan_status(self, project_id: str) -> dict[str, Any]:
        return dict(self._json("GET", f"/projects/{project_id}/plan"))

    def open_gaps(self, project_id: str, limit: int = 100) -> int:
        page = self._json("GET", f"/projects/{project_id}/gaps", params={"status": "open", "limit": limit})
        return len(page.get("gaps", []))

    def gap_run_status(self, project_id: str) -> str:
        """The latest gap run: ``idle``, ``queued``, ``running``, ``completed``, ``degraded`` or ``failed``."""

        return str(self._json("GET", f"/projects/{project_id}/gap/runs/latest").get("status") or "idle")

    def source_files(self, project_id: str, source_id: str) -> list[dict[str, Any]]:
        """Every file of one source, all pages."""

        items: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            params: dict[str, Any] = {"limit": 200, **({"cursor": cursor} if cursor else {})}
            page = self._json("GET", f"/projects/{project_id}/sources/{source_id}/files", params=params)
            items.extend(page.get("items", []))
            cursor = page.get("next_cursor")
            if not cursor:
                return items

    def remove_source(self, project_id: str, source_id: str) -> None:
        self._call("DELETE", f"/projects/{project_id}/sources/{source_id}")
