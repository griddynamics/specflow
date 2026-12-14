"""``specflow api``: uvicorn on ``0.0.0.0:$API_PORT`` with the central logger only."""

from __future__ import annotations

from ipaddress import IPv4Address

import uvicorn

from api.app import create_app
from settings import RoleSettings

HOST = str(IPv4Address(0))  # 0.0.0.0, every interface of the container
#: Seconds the open requests get at a stop before the lifespan stops the parser: 5 s for the requests + 20 s for the
#: parser's stop (``api.parser_process.STOP_TIMEOUT``) < the 30 s the container gets (compose ``stop_grace_period``,
#: ``terminationGracePeriodSeconds``). An upload cut off here is uploaded again; a parse cut off by a kill spends an
#: attempt.
REQUEST_GRACE_SECONDS = 5


def run(settings: RoleSettings) -> int:
    """Serve until SIGTERM/SIGINT; a failed startup exits uvicorn's non-zero code."""

    config = uvicorn.Config(
        create_app(settings),
        host=HOST,
        port=settings.app.api_port,
        log_config=None,
        access_log=False,
        server_header=False,
        date_header=True,
        timeout_graceful_shutdown=REQUEST_GRACE_SECONDS,
    )
    uvicorn.Server(config).run()
    return 0
