"""The caller's own OAuth connections over the REST app (docs/mission-control/integrations-api.md "Your own
connections"): ``GET /me/connections`` lists the apps where the caller has a stored connection, ``DELETE
/me/connections/{app}`` removes one through that app's service. Every app's service is a recording fake here (the
services' own ``disconnect`` is covered next to each of them); Notion's end to end run is in test_api_notion_routes.

Standings as in test_api_integrations: alice and ben are two members; each only ever reaches their own connection.
"""

from __future__ import annotations

import logging
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio

from api.user_connections import CONNECTION_APPS
from specflow_api_agent_support import agent_env, serve_agent
from test_api_atlassian_routes import call, error_of

ALICE, BEN = "alice@example.com", "ben@example.com"
APPS = ("atlassian", "github", "linear", "box", "dropbox", "notion")
UNAVAILABLE = {
    "atlassian": "atlassian_oauth_unavailable",
    "github": "github_unavailable",
    "linear": "linear_unavailable",
    "box": "box_unavailable",
    "dropbox": "dropbox_unavailable",
    "notion": "notion_unavailable",
}
LEAK_CANARY = "canary-7f3a"


class FakeConnections:
    """One app's connection service: a view per member and the members whose connection was removed."""

    def __init__(self) -> None:
        self.views: dict[uuid.UUID, Any] = {}
        self.disconnected: list[uuid.UUID] = []

    def keep(self, user_id: uuid.UUID, status: str = "active") -> None:
        self.views[user_id] = SimpleNamespace(status=status, grant=LEAK_CANARY, name="Account Name")

    async def get(self, user_id: uuid.UUID) -> Any:
        return self.views.get(user_id)

    async def disconnect(self, user_id: uuid.UUID) -> None:
        self.disconnected.append(user_id)
        self.views.pop(user_id, None)


def install(runtime: Any, app: str, service: Any) -> None:
    if app == "atlassian":
        runtime.jira = None if service is None else SimpleNamespace(connections=service)
    else:
        setattr(runtime, app, service)


@pytest_asyncio.fixture
async def rig(monkeypatch, valid_env):
    async with serve_agent(monkeypatch, agent_env(valid_env)) as served:
        runtime = served.runtime
        before = {app: getattr(runtime, "jira" if app == "atlassian" else app) for app in APPS}
        services = {app: FakeConnections() for app in APPS}
        for app, service in services.items():
            install(runtime, app, service)
        ben = await served.repo.upsert_user(None, SimpleNamespace(subject=f"user:{BEN}", email=BEN, name=None))
        yield SimpleNamespace(
            http=served.client, runtime=runtime, services=services, alice=served.users["alice"].id, ben=ben.id
        )
        for app, service in before.items():
            setattr(runtime, "jira" if app == "atlassian" else app, service)


async def mine(rig: Any, who: str = ALICE) -> list[dict[str, str]]:
    answer = await call(rig, "GET", "me/connections", who)
    assert answer.status_code == 200
    connections: list[dict[str, str]] = answer.json()["connections"]
    return connections


def test_every_per_user_oauth_app_is_in_the_registry() -> None:
    assert tuple(CONNECTION_APPS) == APPS


async def test_the_list_names_the_apps_with_a_stored_connection_and_their_health_only(rig) -> None:
    assert await mine(rig) == []
    rig.services["github"].keep(rig.alice)
    rig.services["notion"].keep(rig.alice, "expired")
    rig.services["linear"].keep(rig.alice, "revoked")
    rig.services["box"].keep(rig.ben)

    answer = await call(rig, "GET", "me/connections")

    assert answer.json() == {
        "connections": [
            {"app": "github", "health": "active"},
            {"app": "linear", "health": "reconnect_required"},
            {"app": "notion", "health": "reconnect_required"},
        ]
    }
    assert LEAK_CANARY not in answer.text and "Account Name" not in answer.text
    assert await mine(rig, BEN) == [{"app": "box", "health": "active"}]


@pytest.mark.parametrize("app", APPS)
async def test_delete_removes_the_callers_connection_through_that_apps_service(rig, app, caplog) -> None:
    rig.services[app].keep(rig.alice)
    rig.services[app].keep(rig.ben)

    with caplog.at_level(logging.INFO):
        answer = await call(rig, "DELETE", f"me/connections/{app}")

    assert answer.status_code == 204
    assert rig.services[app].disconnected == [rig.alice]
    assert all(service.disconnected == [] for name, service in rig.services.items() if name != app)
    assert rig.ben in rig.services[app].views  # another member's connection stays
    assert await mine(rig, BEN) == [{"app": app, "health": "active"}]
    events = [r for r in caplog.records if r.getMessage() == "api.connections.removed"]
    assert len(events) == 1 and LEAK_CANARY not in caplog.text


async def test_delete_is_idempotent_a_repeat_or_no_connection_is_204(rig) -> None:
    rig.services["dropbox"].keep(rig.alice)

    first = await call(rig, "DELETE", "me/connections/dropbox")
    again = await call(rig, "DELETE", "me/connections/dropbox")
    never = await call(rig, "DELETE", "me/connections/github")

    assert [first.status_code, again.status_code, never.status_code] == [204, 204, 204]
    assert await mine(rig) == []


@pytest.mark.parametrize("app", APPS)
async def test_an_app_the_server_does_not_run_is_left_out_and_its_removal_is_its_own_503(rig, app) -> None:
    rig.services[app].keep(rig.alice)
    install(rig.runtime, app, None)

    assert app not in [item["app"] for item in await mine(rig)]
    assert error_of(await call(rig, "DELETE", f"me/connections/{app}")) == (503, UNAVAILABLE[app])
    assert rig.services[app].disconnected == []


async def test_atlassian_in_token_mode_has_no_connections_of_its_own(rig) -> None:
    rig.services["atlassian"].keep(rig.alice)
    rig.runtime.jira = SimpleNamespace(connections=None)

    assert await mine(rig) == []
    assert error_of(await call(rig, "DELETE", "me/connections/atlassian")) == (503, "atlassian_oauth_unavailable")


async def test_an_unknown_app_or_slack_is_a_validation_failure(rig) -> None:
    for app in ("asana", "slack"):
        assert error_of(await call(rig, "DELETE", f"me/connections/{app}")) == (422, "validation_failed")


async def test_the_routes_need_a_signed_in_user(rig) -> None:
    for method, path in (("GET", "me/connections"), ("DELETE", "me/connections/github")):
        assert (await rig.http.request(method, f"/api/v1/{path}")).status_code == 401, path


@pytest.mark.parametrize("app", APPS)
async def test_the_per_app_delete_routes_are_gone(rig, app) -> None:
    rig.services[app].keep(rig.alice)

    answer = await call(rig, "DELETE", f"integrations/{app}")

    assert answer.status_code == 405
    assert rig.services[app].disconnected == []
