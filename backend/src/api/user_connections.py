"""The members' own OAuth connections, one entry per app (docs/mission-control/integrations-api.md, "Your own
connections").

Every app keeps one connection per member in its own service on the runtime; each service reads it (``get``: a view
with a ``status``, or none) and removes it (``disconnect``: deletes the row and revokes the grant at the app, best
effort). A new per-user OAuth app joins by adding one entry to ``CONNECTION_APPS`` and its name to ``ConnectionApp``.
An app the server does not run has no service: the list leaves it out and a removal answers that app's own 503.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Final, Literal, Protocol

from api.box import box_unavailable
from api.dropbox import dropbox_unavailable
from api.errors import ApiError
from api.github import github_unavailable
from api.linear.errors import linear_unavailable
from api.notion import notion_unavailable
from api.routers.atlassian import atlassian_oauth_unavailable
from api.runtime import Runtime

ConnectionApp = Literal["atlassian", "github", "linear", "box", "dropbox", "notion"]


class UserConnections(Protocol):
    """What every app's connection service offers for the member's own connection."""

    async def get(self, user_id: uuid.UUID) -> Any:
        """The member's connection (no token): a view with ``status``, or ``None``."""

    async def disconnect(self, user_id: uuid.UUID) -> None:
        """Delete the member's connection and revoke it at the app (best effort); no connection is no error."""


@dataclass(frozen=True)
class ConnectionEntry:
    service: Callable[[Runtime], UserConnections | None]
    unavailable: Callable[[], ApiError]


def _atlassian(runtime: Runtime) -> UserConnections | None:
    jira = runtime.jira
    return None if jira is None else jira.connections  # token mode has no per-user connections


CONNECTION_APPS: Final[dict[ConnectionApp, ConnectionEntry]] = {
    "atlassian": ConnectionEntry(_atlassian, atlassian_oauth_unavailable),
    "github": ConnectionEntry(lambda runtime: runtime.github, github_unavailable),
    "linear": ConnectionEntry(lambda runtime: runtime.linear, linear_unavailable),
    "box": ConnectionEntry(lambda runtime: runtime.box, box_unavailable),
    "dropbox": ConnectionEntry(lambda runtime: runtime.dropbox, dropbox_unavailable),
    "notion": ConnectionEntry(lambda runtime: runtime.notion, notion_unavailable),
}
