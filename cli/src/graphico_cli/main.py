"""`graphico` command line."""

from __future__ import annotations

import argparse
import importlib
import os
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Final

from graphico_cli import (
    __version__,
    activity,
    connect,
    doctor,
    envfile,
    integrations,
    issuer,
    out,
    paths,
    pipeline,
    project,
    setup,
    skills,
    sources,
    stack,
    state,
    status,
)
from graphico_cli.api import Api, ApiError

EXIT_FAIL: Final = 1
EXIT_USAGE: Final = 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="graphico", description="Run Graphico locally.")
    parser.add_argument("--version", action="version", version=f"graphico {__version__}")
    sub = parser.add_subparsers(dest="command")

    cmd = sub.add_parser("doctor", help="check Docker, ports, keys and the LLM gateway")
    cmd.add_argument("--json", action="store_true")

    cmd = sub.add_parser("setup", help="generate secrets, set the LLM gateway, create the issuer key")
    cmd.add_argument("--non-interactive", action="store_true", help="read flags or GRAPHICO_* env, never prompt")
    cmd.add_argument("--email", default="")
    for name in setup.SETTINGS:
        cmd.add_argument("--" + name.lower().replace("_", "-"), dest=name, default=None)

    cmd = sub.add_parser("up", help="start postgres, issuer, api and mcp")
    cmd.add_argument("--build", action="store_true", help="rebuild the images first")
    cmd.add_argument("-v", "--verbose", action="store_true", help="show compose's progress while starting")
    sub.add_parser("down", help="stop and remove the containers (volumes stay)")
    reset_parser = sub.add_parser("reset", help="stop the stack and delete its local data (graphico-* volumes only)")
    reset_parser.add_argument("--yes", action="store_true", help="do not ask")
    cmd = sub.add_parser("status", help="stack, project, sources, graph, gaps, plan")
    cmd.add_argument("--json", action="store_true")
    cmd = sub.add_parser("logs", help="container logs")
    cmd.add_argument("service", nargs="?", choices=stack.SERVICES)
    cmd.add_argument("-f", "--follow", action="store_true")

    cmd = sub.add_parser("token", help="mint a 1 h token with the local key")
    cmd.add_argument("--audience", choices=("api", "mcp"), default="api")
    cmd.add_argument("--headers", action="store_true", help='print {"Authorization": "Bearer ..."}')
    cmd.add_argument("--json", action="store_true", help='print {"token": "..."}')

    cmd = sub.add_parser("connect", help="register the MCP server with Claude Code or Codex")
    cmd.add_argument("target", nargs="?", choices=("claude", "codex", "print"), default="print")
    cmd.add_argument("--scope", choices=("user", "project", "local"), default="user", help="Claude Code scope")

    cmd = sub.add_parser("project", help="show, create or select the project of this folder")
    cmd.add_argument("action", nargs="?", choices=("new", "use"))
    cmd.add_argument("value", nargs="?")
    cmd.add_argument("--json", action="store_true")

    cmd = sub.add_parser("add", help="upload files or folders to the project")
    cmd.add_argument("paths", nargs="+", type=Path)
    cmd.add_argument("--name", default=None, help="name of the upload batch")
    cmd.add_argument("--json", action="store_true")

    for name in ("build", "plan"):
        cmd = sub.add_parser(name, help=f"start the {name} and optionally follow it")
        cmd.add_argument("--wait", action="store_true")
        cmd.add_argument("--json", action="store_true")

    cmd = sub.add_parser("skills", help="install the agent skills here, or list tool MCPs")
    cmd.add_argument("action", nargs="?", choices=("install", "list"), default="list")
    cmd.add_argument("--json", action="store_true")
    return parser


def _confirm(question: str) -> bool:
    """Yes only when a person at a terminal types y; without a TTY, ``--yes`` is the only way."""

    if not out.is_tty():
        out.warn("no terminal to ask: pass --yes")
        return False
    return input(f"{question} [y/N] ").strip().lower() in {"y", "yes"}


def _root() -> Path:
    return state.load().root()


def cmd_doctor(args: argparse.Namespace) -> int:
    checks = doctor.run_checks()
    if args.json:
        out.as_json(doctor.to_json(checks))
    else:
        for check in checks:
            line = f"{check.status.upper():5} {check.name}: {check.detail}"
            out.say(line + (f"  -> {check.fix}" if check.fix and check.status != doctor.OK else ""))
    return EXIT_FAIL if any(c.status == doctor.FAIL for c in checks) else 0


def cmd_setup(args: argparse.Namespace) -> int:
    root = paths.find_repo_root(state.load().repo_root or None)
    if root is None:
        out.warn("Graphico checkout not found: run this inside it, or install with `uv tool install --editable ./cli`")
        return EXIT_FAIL
    flags = {name: getattr(args, name) for name in setup.SETTINGS}
    interactive = out.is_tty() and not args.non_interactive
    email = args.email or os.environ.get("GRAPHICO_EMAIL", "")
    result = setup.run_setup(root, flags, interactive=interactive, email=email)
    out.say(f"env file: {result.env_path} (values are never printed)")
    out.say(f"sign-in email: {result.email} ({result.email_source})")
    if result.dimension is not None:
        out.say(f"embedding dimension: GRAPH_EMBEDDING_DIM={result.dimension} (from the embedding model)")
    if result.missing:
        out.warn("still missing: " + ", ".join(result.missing))
        out.warn("pass the flags, set GRAPHICO_* env vars, or run `graphico setup` in a terminal")
        return EXIT_FAIL
    out.say("next: " + status.next_step(status.collect(Path.cwd())))
    return 0


def cmd_up(args: argparse.Namespace) -> int:
    root = _root()
    values = envfile.read(paths.env_file(root))
    if not paths.private_key_path().is_file() or envfile.missing(
        values, ("POSTGRES_ADMIN_PASSWORD", "DATABASE_PASSWORD")
    ):
        out.warn("not set up yet: run `graphico setup`")
        return EXIT_FAIL
    was_running = stack.health().running
    if not was_running:
        blocked = [c for c in doctor.check_ports() if c.status == doctor.FAIL]
        for check in blocked:
            out.warn(f"{check.name}: {check.detail} -> {check.fix}")
        if blocked:
            return EXIT_FAIL
    problem = stack.prepare(root)
    if problem:
        out.warn(problem)
        return EXIT_FAIL
    tail: list[str] = []
    if args.verbose:
        code = stack.up(root, build=args.build)
    else:
        out.say("starting the stack (first start pulls images; -v shows progress)")
        code, tail = stack.up_quiet(root, build=args.build)
    if code == 0:
        out.say("stack is up: api http://127.0.0.1:8100, mcp http://127.0.0.1:8102/mcp")
        return 0
    # compose says only "container graphico-api exited (2)": add why, from the stopped service's log
    for line in filter(None, [*tail, stack.stopped_reasons(root), "stack failed to start"]):
        out.warn(line)
    if not was_running:
        out.warn("stopping what was started (`graphico down`)")
        stack.down(root)
    return EXIT_FAIL


def cmd_status(args: argparse.Namespace) -> int:
    report = status.collect(Path.cwd())
    out.as_json(report) if args.json else out.say(status.render(report))
    return 0


def cmd_token(args: argparse.Namespace) -> int:
    config = state.load()
    try:
        token = issuer.mint_token(args.audience, user_id=config.user_id, email=config.email)
    except issuer.KeysMissingError as error:
        out.warn(str(error))
        return EXIT_FAIL
    if args.headers:
        out.as_json({"Authorization": f"Bearer {token}"})
    elif args.json:
        out.as_json({"token": token})
    else:
        out.say(token)
    return 0


def cmd_connect(args: argparse.Namespace) -> int:
    if args.target == "print":
        out.say(connect.snippets())
        return 0
    ok, message = connect.connect_claude(args.scope) if args.target == "claude" else connect.write_codex()
    (out.say if ok else out.warn)(message)
    if ok and (warning := connect.path_warning()):
        out.warn(warning)
    return 0 if ok else EXIT_FAIL


def _bound(folder: Path) -> project.Binding | None:
    binding = project.read(folder)
    if binding is None:
        out.warn("no project in this folder: run `graphico project new NAME`")
    return binding


def cmd_project(args: argparse.Namespace) -> int:
    folder = Path.cwd()
    if args.action is None:
        binding = project.read(folder)
        if args.json:
            out.as_json(binding and {"id": binding.project_id, "name": binding.project_name})
        else:
            out.say(f"{binding.project_name} ({binding.project_id})" if binding else "no project in this folder")
        return 0
    if not args.value:
        out.warn(f"usage: graphico project {args.action} {'NAME' if args.action == 'new' else 'ID'}")
        return EXIT_USAGE
    api = Api()
    chosen = api.create_project(project.clean_name(args.value)) if args.action == "new" else api.get_project(args.value)
    project.write(folder, str(chosen["id"]), str(chosen["name"]))
    written = skills.install(folder)
    out.say(f"project: {chosen['name']} ({chosen['id']})")
    out.say(f"bound {project.config_file(folder)}; installed {len(written)} skill files")
    return 0


def cmd_add(args: argparse.Namespace) -> int:
    binding = _bound(Path.cwd())
    if binding is None:
        return EXIT_FAIL
    found = sources.collect(args.paths)
    for item in found.skipped:
        out.warn(f"skipped {item.path}: {item.reason}")
    if not found.files:
        out.warn("nothing to add")
        return EXIT_FAIL
    result = sources.upload(Api(), binding.project_id, found.files, name=args.name, folder=Path.cwd())
    left_out = sum(found.unsupported.values())
    kinds = ", ".join(sorted(found.unsupported))
    if args.json:
        out.as_json(
            {
                "added": result.added,
                "already": result.already,
                "failed": [{"path": str(i.path), "reason": i.reason} for i in result.failed],
                "skipped": [{"path": str(i.path), "reason": i.reason} for i in found.skipped],
                "unsupported": found.unsupported,
            }
        )
        return EXIT_FAIL if result.failed else 0
    counts = f"added {result.added}, already there {result.already}, failed {len(result.failed)}"
    out.say(f"{counts}, skipped {len(found.skipped) + left_out}")
    if left_out:
        out.warn(f"skipped {left_out} unsupported ({kinds})")
    for item in result.failed:
        out.warn(f"failed {item.path}: {item.reason}")
    return EXIT_FAIL if result.failed else 0


def cmd_run(args: argparse.Namespace) -> int:
    binding = _bound(Path.cwd())
    if binding is None:
        return EXIT_FAIL
    emit = out.warn if args.json else out.say
    api = Api()
    if args.command == "plan":
        final = pipeline.plan(api, binding.project_id, emit, wait=args.wait)
    else:
        final = _build(api, binding.project_id, emit, wait=args.wait)
    if args.json:
        out.as_json(final)
    return EXIT_FAIL if final.get("status") == "failed" else 0


def _build(api: Api, project_id: str, emit: Callable[[str], None], *, wait: bool) -> dict[str, Any]:
    """Start the build; with ``wait`` print the api's activity lines meanwhile and, on failure, why and the fix."""

    if not wait:
        return pipeline.build(api, project_id, emit, wait=False)
    tail = activity.Tail(project_id)
    try:
        root = state.load().root()
    except RuntimeError:
        return pipeline.build(api, project_id, emit, wait=True)

    def read() -> list[str]:
        return stack.log_tail(root, "api", stack.API_LOG_LINES)

    tail.prime(read())
    show = activity.printer(emit, tail, read)
    final = pipeline.build(api, project_id, emit, wait=True, tick=show)
    if final.get("status") in ("failed", "partially_succeeded"):
        events: list[activity.Event] = []
        for _ in range(4):  # the failure line is written a moment after the status flips
            show()
            events = activity.parse_lines(read(), project_id)
            if activity.last_failure(events) or final.get("status") != "failed":
                break
            pipeline.pause(0.5)
        why = activity.failure(final.get("error_code"), events)
        emit(why.sentence)
        emit(f"Fix: {why.fix}")
    return final


def cmd_skills(args: argparse.Namespace) -> int:
    if args.action == "install":
        written = skills.install(Path.cwd())
        out.say(f"installed {len(written)} skill files in .claude/skills and .agents/skills")
        return 0
    found = integrations.detect_installed()
    if args.json:
        out.as_json(found)
        return 0
    for tool in integrations.TOOLS:
        out.say(f"{tool.name:13} {found[tool.key]:7} {'/'.join(tool.kinds):14} {tool.add_line or tool.docs_url}")
    return 0


def cmd_stack(args: argparse.Namespace) -> int:
    root = _root()
    if args.command == "down":
        return stack.down(root)
    if args.command == "reset":
        if not args.yes and not _confirm("delete all local Graphico data (projects, sources, graph)?"):
            out.say("nothing deleted")
            return EXIT_FAIL
        code = stack.reset(root)
        out.say("local data deleted; next: graphico up" if code == 0 else "reset failed")
        return code
    return stack.logs(root, args.service, follow=args.follow)


HANDLERS: Final = {
    "doctor": cmd_doctor,
    "setup": cmd_setup,
    "up": cmd_up,
    "down": cmd_stack,
    "reset": cmd_stack,
    "logs": cmd_stack,
    "status": cmd_status,
    "token": cmd_token,
    "connect": cmd_connect,
    "project": cmd_project,
    "add": cmd_add,
    "build": cmd_run,
    "plan": cmd_run,
    "skills": cmd_skills,
}


def _tui() -> int:
    try:
        module = importlib.import_module("graphico_cli.tui")
    except ImportError as error:
        if (error.name or "").split(".")[0] != "textual":
            raise
        out.warn("The `textual` dependency is missing: reinstall with `uv tool install --reinstall --editable ./cli`")
        return EXIT_FAIL
    return int(module.run_tui())


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command is None:
        return _tui() if out.is_tty() else cmd_status(argparse.Namespace(json=False))
    try:
        return HANDLERS[args.command](args)
    except (ApiError, state.SetupMissingError, ValueError, RuntimeError, OSError) as error:
        out.warn(f"graphico: {error}")
        return EXIT_FAIL


if __name__ == "__main__":
    sys.exit(main())
