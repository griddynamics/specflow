"""The caller's own OAuth connections (docs/mission-control/integrations-api.md "Your own connections").

``GET`` lists the apps where the caller has a stored connection; ``DELETE`` removes one: the row is deleted and the
grant revoked at the app (best effort), so every project that acts through that account stops using the app until a
member connects it again. An app the server does not run is left out of the list, and its removal answers the app's
own ``503 <app>_unavailable``. No token, account or workspace name is answered or logged: events carry the user id,
the app and the outcome only.
"""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Path, Response
from pydantic import BaseModel

from api.deps import RuntimeDep, UserDep
from api.user_connections import CONNECTION_APPS, ConnectionApp
from logger.logger import INFO, get_logger, log_event

logger = get_logger("api.routers.connections")
router = APIRouter(prefix="/me/connections", tags=["connections"])


class MyConnectionOut(BaseModel):
    """``health``: ``active`` when the connection works, ``reconnect_required`` when it expired or was revoked."""

    app: ConnectionApp
    health: Literal["active", "reconnect_required"]


class MyConnectionsOut(BaseModel):
    connections: list[MyConnectionOut]


@router.get("", response_model=MyConnectionsOut)
async def list_my_connections(runtime: RuntimeDep, user: UserDep) -> MyConnectionsOut:
    """The apps where the caller has a stored connection, in the order of the registry."""

    found: list[MyConnectionOut] = []
    for app, entry in CONNECTION_APPS.items():
        service = entry.service(runtime)
        view = None if service is None else await service.get(user.id)
        if view is not None:
            found.append(MyConnectionOut(app=app, health="active" if view.status == "active" else "reconnect_required"))
    return MyConnectionsOut(connections=found)


@router.delete("/{app}", status_code=204)
async def delete_my_connection(app: Annotated[ConnectionApp, Path()], runtime: RuntimeDep, user: UserDep) -> Response:
    """Delete the caller's connection to ``app`` and revoke it at the app (best effort); none stored is 204 too."""

    entry = CONNECTION_APPS[app]
    service = entry.service(runtime)
    if service is None:
        log_event(logger, INFO, "api.connections.removed", user_id=str(user.id), app=app, outcome="unavailable")
        raise entry.unavailable()
    stored = await service.get(user.id) is not None
    await service.disconnect(user.id)
    outcome = "removed" if stored else "none"
    log_event(logger, INFO, "api.connections.removed", user_id=str(user.id), app=app, outcome=outcome)
    return Response(status_code=204)
