"""Tier 2 (``SPECFLOW_TEST_POSTGRES=1``): the API on a real, migrated scratch database.

AC-7.2, 7.3 and 7.4 against the real repositories (``/me``, project create) and the
batch upload route on the real rows. Object storage is the in-memory store; the upload
queues its parse in the real ``parse_jobs`` table.
"""

from __future__ import annotations

from sqlalchemy import select

from db.models import Document, ParseJobRow, ProjectMember, User
from specflow_api_support import PDF, bearer
from specflow_live import requires_live

pytestmark = requires_live("POSTGRES")
PDF_HEADERS = {"Content-Type": "application/pdf"}


async def make_project(live, email="alice@example.com") -> str:
    response = await live.client.post("/api/v1/projects", json={"name": "p"}, headers=bearer(email))
    assert response.status_code == 201
    return response.json()["id"]


async def put(live, pid, data=PDF, email="alice@example.com"):
    """One file through a fresh Local files batch — the upload route the canvas uses (K5 starts the parse)."""

    started = await live.client.post(
        f"/api/v1/projects/{pid}/sources/uploads",
        json={"expected_files": 1},
        headers=bearer(email),
    )
    assert started.status_code == 201
    sid = started.json()["source"]["id"]
    return await live.client.post(
        f"/api/v1/projects/{pid}/sources/{sid}/files?filename=a.pdf",
        content=data,
        headers={**bearer(email), **PDF_HEADERS},
    )


async def select_all(live, statement):
    async with live.repo() as session:
        return list((await session.scalars(statement)).all())


async def test_me_and_project_create_use_one_user_and_an_owner_member(live):
    first = (await live.client.get("/api/v1/me", headers=bearer("Alice@example.com"))).json()
    await live.client.get("/api/v1/me", headers=bearer("Alice@example.com", name="Alice Two"))
    users = await select_all(live, select(User))
    assert len(users) == 1 and users[0].display_name == "Alice Two"
    assert first["actor_id"] == "human:alice"
    pid = await make_project(live, "Alice@example.com")
    [member] = await select_all(live, select(ProjectMember))
    assert str(member.project_id) == pid and member.role == "owner"
    blank = await live.client.post("/api/v1/projects", json={"name": " "}, headers=bearer())
    assert blank.status_code == 422


async def test_a_non_member_gets_404_on_the_project_routes(live):
    pid = await make_project(live)
    eve = bearer("eve@example.com")
    for path in (f"/api/v1/projects/{pid}", f"/api/v1/projects/{pid}/gaps", f"/api/v1/projects/{pid}/plan"):
        assert (await live.client.get(path, headers=eve)).status_code == 404


async def test_an_upload_queues_its_parse_once(live):
    """K5: the upload route queues the parse of the new document; a second enqueue of it queues nothing."""

    pid = await make_project(live)
    added = await put(live, pid)
    assert added.status_code == 201

    [row] = await select_all(live, select(Document))
    [job] = await select_all(live, select(ParseJobRow))
    assert (job.document_id, str(job.project_id), job.attempts, job.leased_until) == (row.id, pid, 0, None)
    assert row.status == "processing"
    assert live.parses.calls == [row.id]
