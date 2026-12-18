"""`graphico status`: stack health, the bound project, sources, graph, gaps, plan, and the next step."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Final

from graphico_cli import envfile, paths, project, state
from graphico_cli.api import Api, ApiError
from graphico_cli.stack import Health, health

GAP_RUN_BUSY: Final = ("queued", "running")


def next_step(report: dict[str, Any]) -> str:
    stack, graph, plan = report["stack"], report["graph"]["status"], report["plan"]
    steps = (
        (not report["setup"], "graphico setup"),
        (not (stack["api"] and stack["mcp"]), "graphico up"),
        (not report["project"], "graphico project new NAME"),
        (not report["sources"]["files"], "graphico add PATH"),
        (graph in (None, "idle", "failed"), "graphico build --wait"),
        (graph == "running", "graphico build --wait (follow progress)"),
        (bool(report["gaps_open"]), 'ask your agent: "answer gaps"'),
        (plan["status"] in (None, "idle", "failed") and not plan["has_plan"], "graphico plan --wait"),
    )
    return next((text for due, text in steps if due), "ask your agent to work the plan (list_tasks)")


def unique_files(source: dict[str, Any]) -> int:
    """Files a source holds that are not copies of files already in the project."""

    counts = source.get("counts") or {}
    return int(source.get("total", 0)) - int(counts.get("already_in_project", 0))


def collect(folder: Path, api: Api | None = None, stack: Health | None = None) -> dict[str, Any]:
    config = state.load()
    root = paths.find_repo_root(config.repo_root or None)
    setup_done = bool(
        config.user_id
        and root
        and paths.private_key_path().is_file()
        and not envfile.missing(envfile.read(paths.env_file(root)), ("POSTGRES_ADMIN_PASSWORD", "DATABASE_PASSWORD"))
    )
    beat = stack if stack is not None else health()
    binding = project.read(folder)
    report: dict[str, Any] = {
        "setup": setup_done,
        "stack": {"api": beat.api, "mcp": beat.mcp},
        "project": {"id": binding.project_id, "name": binding.project_name} if binding else None,
        "sources": {"files": 0, "processed": 0},
        "graph": {"status": None, "changes": {}, "error_code": None},
        "gaps_open": 0,
        "gaps_running": False,  # a gap run is queued or running: the open count is not final yet
        "plan": {"status": None, "has_plan": False},
    }
    if setup_done and beat.api and binding:
        _fill(report, api or Api(), binding.project_id)
    report["next"] = next_step(report)
    return report


def _fill(report: dict[str, Any], api: Api, project_id: str) -> None:
    try:
        sources = api.sources_status(project_id)
        report["sources"] = {
            "files": sum(unique_files(item) for item in sources.get("sources", [])),
            "processed": int(sources.get("processed_documents", 0)),
        }
        build = api.build_status(project_id)
        report["graph"] = {
            "status": build.get("status"),
            "changes": build.get("spec_changes") or {},
            "error_code": build.get("error_code"),
        }
        report["gaps_open"] = api.open_gaps(project_id)
        report["gaps_running"] = _gaps_running(api, project_id)
        plan = api.plan_status(project_id)
        report["plan"] = {"status": plan.get("status"), "has_plan": bool(plan.get("has_plan"))}
    except ApiError as error:
        if error.code == "project_not_found":  # the bound project was deleted: the folder is unbound for now
            report["project"] = None
            report["project_stale"] = True
        else:
            report["error"] = str(error)
    except (OSError, RuntimeError, ValueError) as error:
        report["error"] = str(error)


def _gaps_running(api: Api, project_id: str) -> bool:
    """A gap run is queued or running; False when the api cannot say (an older api without the endpoint)."""

    try:
        return api.gap_run_status(project_id) in GAP_RUN_BUSY
    except ApiError:
        return False


def render(report: dict[str, Any]) -> str:
    stack = report["stack"]
    word = {True: "UP", False: "DOWN"}
    proj = report["project"]
    graph = report["graph"]
    lines = [
        f"Setup     {'DONE' if report['setup'] else 'NEEDED'}",
        f"Stack     api {word[stack['api']]}, mcp {word[stack['mcp']]}",
        f"Project   {proj['name'] + ' (' + proj['id'] + ')' if proj else 'none in this folder'}",
        f"Sources   {report['sources']['files']} files, {report['sources']['processed']} processed",
        f"Graph     {(graph['status'] or '-').upper()}"
        + (" " + ", ".join(f"{v} {k}" for k, v in sorted(graph["changes"].items())) if graph["changes"] else ""),
        f"Gaps      {report['gaps_open']} open" + (" (checking for more)" if report.get("gaps_running") else ""),
        f"Plan      {(report['plan']['status'] or '-').upper()}{' (has plan)' if report['plan']['has_plan'] else ''}",
    ]
    if report.get("error"):
        lines.append(f"Error     {report['error']}")
    lines.append(f"Next      {report['next']}")
    return "\n".join(lines)
