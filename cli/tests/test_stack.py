from __future__ import annotations

from pathlib import Path

import httpx

from graphico_cli import stack


def test_compose_argv_uses_project_both_files_and_env_file() -> None:
    root = Path("/repo")
    argv = stack.compose_argv(root, "ps")
    assert argv[:4] == ["docker", "compose", "-p", "graphico"]
    assert argv[argv.index("--env-file") + 1] == "/repo/.env.local"
    files = [argv[i + 1] for i, a in enumerate(argv) if a == "-f"]
    assert files == ["/repo/docker-compose.yml", "/repo/config/compose.local-issuer.yaml"]
    assert argv[-1] == "ps"


def test_up_starts_only_the_four_services_and_waits() -> None:
    argv = stack.up_argv(Path("/repo"), build=True)
    tail = argv[argv.index("up") :]
    assert tail[:3] == ["up", "-d", "--wait"]
    assert "--build" in tail
    assert tail[-4:] == ["postgres", "issuer", "api", "mcp"]
    assert "keycloak" not in argv


def test_override_isolates_the_stack() -> None:
    text = (Path(__file__).resolve().parents[2] / "config" / "compose.local-issuer.yaml").read_text()
    for needle in (
        "graphico-postgres",
        "graphico-api:local",
        "127.0.0.1:8100:8000",
        "127.0.0.1:8102:8102",
        "!reset []",
    ):
        assert needle in text
    assert "keycloak" not in text.replace("Keycloak", "")


def test_health_reads_both_readyz() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200 if request.url.port == stack.API_PORT else 503)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        beat = stack.health(client)
    assert (beat.api, beat.mcp, beat.running) == (True, False, False)
