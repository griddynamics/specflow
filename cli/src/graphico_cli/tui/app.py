"""The Textual app: startup flow (splash, first run), screen navigation, the command palette, background jobs."""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar, Final, cast

from textual import events, work
from textual.app import App
from textual.command import DiscoveryHit, Hit, Hits, Provider
from textual.screen import Screen

from graphico_cli import clipboard, doctor, proc
from graphico_cli.tui import wizard
from graphico_cli.tui.agent_screen import AgentScreen
from graphico_cli.tui.base import Answer, ConfirmScreen
from graphico_cli.tui.graph_screen import GraphScreen
from graphico_cli.tui.home import HomeScreen
from graphico_cli.tui.integrations_screen import IntegrationsScreen
from graphico_cli.tui.services import RECOVERABLE, Services
from graphico_cli.tui.settings_screen import SettingsScreen
from graphico_cli.tui.sources_screen import SourcesScreen
from graphico_cli.tui.splash import SplashScreen
from graphico_cli.tui.stack_screen import LogScreen, StackScreen

BASE_DEPTH: Final = 2  # the default screen and Home
STACK_JOBS = {
    "restart": ("restarting (recreating the services)…", "restarted", "restart_stack"),
    "stop": ("stopping…", "stopped", "stop_stack"),
    "update": ("pulling images and rebuilding api and mcp…", "updated", "update_images"),
}


class GraphicoCommands(Provider):
    """Every command of the launcher (screens.md, section 9)."""

    def commands(self) -> list[tuple[str, str, Callable[[], object]]]:
        return cast("GraphicoApp", self.app).palette_commands()

    async def discover(self) -> Hits:
        for name, help_text, callback in self.commands():
            yield DiscoveryHit(name, callback, help=help_text)

    async def search(self, query: str) -> Hits:
        matcher = self.matcher(query)
        for name, help_text, callback in self.commands():
            score = matcher.match(name)
            if score > 0:
                yield Hit(score, matcher.highlight(name), callback, help=help_text)


DEBUG_LOG: Final = os.environ.get("GRAPHICO_DEBUG_LOG", "")


def debug(line: str) -> None:
    """One line to ``$GRAPHICO_DEBUG_LOG`` when set (startup and key events, for terminal-specific issues)."""

    if DEBUG_LOG:
        with Path(DEBUG_LOG).open("a", encoding="utf-8") as log:
            log.write(f"{time.monotonic():.2f} {line}\n")


@dataclass(frozen=True)
class Startup:
    first_run: bool
    report: dict[str, Any] | None
    agent: bool
    checks: list[doctor.Check] | None = None

    def setup_step(self) -> str | None:
        """Where the wizard must open, or None for Home: a folder with no project opens on the first step it lacks."""

        if self.first_run:
            return "check"
        report = self.report or {}
        if report.get("project"):
            return None
        stack = report.get("stack") or {}
        if not (stack.get("api") and stack.get("mcp")):
            return "start"
        return "project" if self.agent else "agent"


class GraphicoApp(App[None]):
    CSS_PATH = "graphico.tcss"
    COMMANDS: ClassVar = {GraphicoCommands}
    ENABLE_COMMAND_PALETTE = True

    def __init__(self, services: Services | None = None, *, splash: bool = True) -> None:
        super().__init__()
        self.services = services or Services()
        self.splash = splash
        self.startup: Startup | None = None

    async def on_event(self, event: events.Event) -> None:
        if DEBUG_LOG and isinstance(event, events.Key | events.ScreenResume):
            debug(f"{type(event).__name__} {getattr(event, 'key', '')} stack={self.stack_names()}")
        await super().on_event(event)

    def stack_names(self) -> list[str]:
        return [type(screen).__name__ for screen in self.screen_stack]

    def copy_to_clipboard(self, text: str) -> None:
        """OSC 52 (reaches the local clipboard over SSH) plus the platform tool (Terminal.app ignores OSC 52)."""

        super().copy_to_clipboard(text)
        clipboard.copy(text)

    async def action_quit(self) -> None:
        proc.terminate_all()
        self.exit()

    # Startup
    def on_mount(self) -> None:
        self.push_screen(HomeScreen())
        if self.splash:
            self.push_screen(SplashScreen(), self.after_splash)
        self.run_startup_checks()

    @work(thread=True, group="first-run", exclusive=True)
    def run_startup_checks(self) -> None:
        """All startup work while the splash plays: first run; then environment checks, or stack status and agent."""
        try:
            first = self.services.first_run()
        except RECOVERABLE:
            first = True
        report: dict[str, Any] | None = None
        agent = False
        checks: list[doctor.Check] | None = None
        if first:
            try:
                checks = self.services.environment_checks()
            except RECOVERABLE:
                checks = None
        else:
            try:
                report = self.services.status()
            except RECOVERABLE:
                report = None
            try:
                agent = self.services.agent_connected()
            except RECOVERABLE:
                agent = False
        self.call_from_thread(self.startup_done, Startup(first_run=first, report=report, agent=agent, checks=checks))

    def startup_done(self, startup: Startup) -> None:
        self.startup = startup
        if isinstance(self.screen, SplashScreen):
            self.screen.mark_ready()
        else:
            self.apply_startup()

    def after_splash(self, _result: None) -> None:
        self.apply_startup()

    def apply_startup(self) -> None:
        debug(f"apply_startup startup={self.startup} stack={self.stack_names()}")
        startup = self.startup
        if startup is None:
            return
        home = next((screen for screen in self.screen_stack if isinstance(screen, HomeScreen)), None)
        if home is None or not home.painted or isinstance(self.screen, SplashScreen):
            return  # Home calls this again once it has painted; the splash calls it when it ends
        self.startup = None
        if isinstance(home, HomeScreen):
            if startup.report is not None:
                home.apply_report(startup.report)
            if startup.agent:
                home.set_agent(connected=True)
        step = startup.setup_step()
        if step is not None:
            while len(self.screen_stack) > BASE_DEPTH:
                self.pop_screen()
            self.push_screen(wizard.SetupScreen(startup.checks, start=step))

    def agent_connected(self) -> None:
        """An agent was just connected (Agent screen or wizard): Home shows it at once (BUG-21)."""

        home = next((screen for screen in self.screen_stack if isinstance(screen, HomeScreen)), None)
        if home is not None:
            home.set_agent(connected=True)

    # Navigation
    def make_screen(self, name: str) -> Screen[None] | None:
        factories: dict[str, Callable[[], Screen[None]]] = {
            "stack": StackScreen,
            "sources": SourcesScreen,
            "graph": GraphScreen,
            "integrations": IntegrationsScreen,
            "settings": SettingsScreen,
            "setup": wizard.SetupScreen,
            "doctor": wizard.doctor_screen,
            "start": wizard.start_screen,
            "agent": AgentScreen,
            "project": wizard.project_screen,
            "logs": lambda: LogScreen(None),
        }
        factory = factories.get(name)
        return factory() if factory else None

    def open_screen(self, name: str) -> None:
        """Show a screen directly above Home (``esc`` always returns there)."""

        screen = self.make_screen(name)
        if screen is None:
            return
        while len(self.screen_stack) > BASE_DEPTH:
            self.pop_screen()
        self.push_screen(screen)

    def open_agent(self, step: int) -> None:
        """The agent screen with step ``step`` (0-based) of "How Graphico works" selected."""

        while len(self.screen_stack) > BASE_DEPTH:
            self.pop_screen()
        self.push_screen(AgentScreen(step))

    def open_setup(self, step: str) -> None:
        """The wizard opened on ``step`` (``esc`` still returns to Home)."""

        while len(self.screen_stack) > BASE_DEPTH:
            self.pop_screen()
        self.push_screen(wizard.SetupScreen(None, start=step))

    def open_log(self, service: str | None, *, push: bool = False) -> None:
        if not push:
            while len(self.screen_stack) > BASE_DEPTH:
                self.pop_screen()
        self.push_screen(LogScreen(service))

    # Jobs
    @work(thread=True, group="job")
    def run_job(self, kind: str) -> None:
        try:
            if self.services.binding() is None:
                self.call_from_thread(self.notify, "no project in this folder: Switch project", severity="warning")
                return
            self.call_from_thread(self.notify, f"starting {kind}…", timeout=2)
            (self.services.start_build if kind == "build" else self.services.start_plan)()
        except RECOVERABLE as error:
            self.call_from_thread(self.notify, str(error), severity="error", timeout=6)
            return
        self.call_from_thread(self.notify, f"{kind} started", timeout=3)

    @work(thread=True, group="stack-action")
    def stack_action(self, kind: str) -> None:
        start, done, method = STACK_JOBS[kind]
        self.call_from_thread(self.notify, start, timeout=2)
        try:
            code, detail = getattr(self.services, method)()
        except RECOVERABLE as error:
            self.call_from_thread(self.notify, str(error), severity="error", timeout=6)
            return
        if code == 0:
            self.call_from_thread(self.notify, done, severity="information")
        else:
            message = f"{kind} failed: {detail}" if detail else f"{kind} failed"
            self.call_from_thread(self.notify, message, severity="error", timeout=10)

    @work(thread=True, group="snippet")
    def copy_snippet(self) -> None:
        text = self.services.snippet()
        self.call_from_thread(self.copy_to_clipboard, text)
        self.call_from_thread(self.notify, "MCP snippet copied", timeout=2)

    def confirm(self, question: str, then: Callable[[], object]) -> None:
        def answered(answer: Answer | None) -> None:
            if answer is Answer.YES:
                then()

        self.push_screen(ConfirmScreen(question), answered)

    # Palette
    def palette_commands(self) -> list[tuple[str, str, Callable[[], object]]]:
        def go(name: str) -> Callable[[], object]:
            return lambda: self.open_screen(name)

        return [
            ("Setup", "Check, keys, start, agent, project", go("setup")),
            ("Doctor", "Run every check", go("doctor")),
            ("Start stack", "Start postgres, issuer, api, mcp", go("start")),
            (
                "Stop stack",
                "Stop all services",
                lambda: self.confirm("Stop all services?", lambda: self.stack_action("stop")),
            ),
            (
                "Update images",
                "Pull newer images and rebuild api and mcp",
                lambda: self.confirm(
                    "Pull newer images, rebuild api and mcp, and restart?", lambda: self.stack_action("update")
                ),
            ),
            ("Agent", "Connect, skills and the steps", go("agent")),
            ("Add files", "Pick files from this folder", go("sources")),
            ("Switch project", "Bind this folder to a project", go("project")),
            ("Copy MCP snippet", "For agents not listed", self.copy_snippet),
            ("Open logs", "Log of all services", go("logs")),
            ("Build graph", "Start a graph build", lambda: self.run_job("build")),
            ("Rebuild graph", "Build the graph again", lambda: self.run_job("build")),
            ("Generate plan", "Start the plan", lambda: self.run_job("plan")),
            ("Stack", "Services and logs", go("stack")),
            ("Sources", "Project files and this folder", go("sources")),
            ("Graph", "Build stages and counts", go("graph")),
            ("Integrations", "Other tools through your agent", go("integrations")),
            ("Settings", ".env.local", go("settings")),
        ]


def run_tui(folder: Path | None = None) -> int:
    GraphicoApp(Services(folder)).run()
    return 0
