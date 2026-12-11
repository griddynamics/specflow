"""The ``specflow`` command: one entrypoint per deployment role.

``specflow api [--check-config]`` (also checks the settings of the parser role: the api runs the parser as its child) ·
``specflow parser [--check] [--check-config]`` ·
``specflow migrate`` · ``specflow mcp [--check-config]`` · ``specflow preflight`` (probes every dependency).
A role's work lives in a module that is imported only when its command runs, so ``--check-config`` and
``--help`` never depend on it.
Each work module exposes ``run(settings: RoleSettings)`` returning an exit
code, ``None`` (success) or ``bool``.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import inspect
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Final

from logger.correlation import new_request_context
from logger.logger import ERROR, get_logger, log_event
from logger.logger import close as close_logger
from settings import (
    ConfigurationError,
    McpRoleSettings,
    Role,
    RoleSettings,
    load_settings,
)

logger = get_logger("cli")

EXIT_OK: Final = 0
EXIT_FAILED: Final = 1
EXIT_CONFIGURATION: Final = 2

_API_MODULE: Final = "api.server"
_PARSER_MODULE: Final = "parser.run"
_MCP_MODULE: Final = "mcp_server.server"
_MIGRATE_MODULE: Final = "db.migrate"
_HEALTH_MODULE: Final = "health"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="specflow", description="Run a specflow role.")
    roles = parser.add_subparsers(dest="role", metavar="{api,parser,migrate,mcp,preflight}", required=True)
    api = roles.add_parser("api", help="serve the HTTP API")
    api.add_argument("--check-config", action="store_true", help="validate settings and exit")
    parser_role = roles.add_parser("parser", help="parse the queued documents")
    parser_role.add_argument("--check", action="store_true", help="probe dependencies and exit 0 or 1")
    parser_role.add_argument("--check-config", action="store_true", help="validate settings and exit")
    roles.add_parser("migrate", help="apply database migrations")
    mcp = roles.add_parser("mcp", help="serve the MCP endpoint")
    mcp.add_argument("--check-config", action="store_true", help="validate settings and exit")
    roles.add_parser("preflight", help="probe every dependency of an installation, exit 0 or 1")
    return parser


def _load(role: Role) -> RoleSettings | McpRoleSettings | None:
    """Load the role's settings; log and return ``None`` when they are refused."""

    try:
        return load_settings("mcp") if role == "mcp" else load_settings(role)
    except ConfigurationError as error:
        log_event(
            logger,
            ERROR,
            "config.validation.failed",
            error.hint or None,
            role=role,
            variables=list(error.variables),
        )
        return None


def _exit_code(result: Any) -> int:
    if result is None or result is True:
        return EXIT_OK
    if result is False:
        return EXIT_FAILED
    if isinstance(result, Mapping):
        # Health checks: every entry is a bool or has a boolean `.ok`; none is not healthy.
        healthy = bool(result) and all(getattr(check, "ok", check) is True for check in result.values())
        return EXIT_OK if healthy else EXIT_FAILED
    return int(result)


def _run(module_name: str, attribute: str, *args: Any, **kwargs: Any) -> int:
    """Import ``module_name`` now and call ``attribute``; a missing module is a clear error."""

    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError as error:
        parts = module_name.split(".")
        if error.name not in {".".join(parts[: i + 1]) for i in range(len(parts))}:
            raise
        log_event(
            logger,
            ERROR,
            "cli.module.unavailable",
            f"{module_name} is not available in this build.",
            target_module=module_name,
        )
        return EXIT_FAILED
    function: Callable[..., Any] = getattr(module, attribute)
    result = function(*args, **kwargs)
    if inspect.isawaitable(result):
        result = asyncio.run(_await(result))
    return _exit_code(result)


async def _await(awaitable: Any) -> Any:
    return await awaitable


def _api(args: argparse.Namespace) -> int:
    settings = _load("api")
    # The api starts the parser (``specflow parser``, api.parser_process) on the same environment: a setting the
    # parser role refuses fails the api's start, not the first upload.
    if settings is None or _load("parser") is None:
        return EXIT_CONFIGURATION
    if args.check_config:
        return EXIT_OK
    return _run(_API_MODULE, "run", settings)


def _mcp(args: argparse.Namespace) -> int:
    settings = _load("mcp")
    if settings is None:
        return EXIT_CONFIGURATION
    if args.check_config:
        return EXIT_OK
    return _run(_MCP_MODULE, "run", settings)


def _parser_role(args: argparse.Namespace) -> int:
    settings = _load("parser")
    if settings is None:
        return EXIT_CONFIGURATION
    if args.check_config:
        return EXIT_OK
    if args.check:
        return _run(_HEALTH_MODULE, "run_checks", "parser", settings=settings)
    return _run(_PARSER_MODULE, "run", settings)


def _preflight(_args: argparse.Namespace) -> int:
    settings = _load("api")
    if settings is None:
        return EXIT_CONFIGURATION
    return _run(_HEALTH_MODULE, "run_preflight", settings)


def _migrate(_args: argparse.Namespace) -> int:
    settings = _load("migrate")
    if settings is None:
        return EXIT_CONFIGURATION
    return _run(_MIGRATE_MODULE, "run", settings)


_COMMANDS: Final[dict[str, Callable[[argparse.Namespace], int]]] = {
    "api": _api,
    "parser": _parser_role,
    "migrate": _migrate,
    "mcp": _mcp,
    "preflight": _preflight,
}


def main(argv: Sequence[str] | None = None) -> int:
    """Run one command; the process exit code is the return value."""

    with new_request_context():
        try:
            args = _parser().parse_args(argv)
            return _COMMANDS[args.role](args)
        finally:
            close_logger()
