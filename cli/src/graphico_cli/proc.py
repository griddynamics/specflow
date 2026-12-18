"""The one place that starts other programs (docker, claude, sh): argv lists only, never a shell."""

from __future__ import annotations

import subprocess
import threading
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

_ACTIVE: set[subprocess.Popen[str]] = set()
_LOCK = threading.Lock()


def _track(child: subprocess.Popen[str]) -> None:
    with _LOCK:
        _ACTIVE.add(child)


def _untrack(child: subprocess.Popen[str]) -> None:
    with _LOCK:
        _ACTIVE.discard(child)


def terminate_all() -> None:
    """Stop every program still running for us (the full-screen UI calls this on quit, so it can exit at once)."""

    with _LOCK:
        children = list(_ACTIVE)
    for child in children:
        if child.poll() is None:
            child.terminate()


def run(
    argv: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
    capture: bool = False,
    timeout: float | None = None,
    detached: bool = False,
    stdin_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run ``argv``; output is captured as text when ``capture``, else it goes to the terminal.

    ``stdin_text`` is written to the program's stdin.

    ``capture`` and ``detached`` close stdin, so the program can never ask a question or read the terminal. Under
    the full-screen UI a captured program that kept the terminal as stdin (``claude mcp list`` while the
    Integrations screen opens) could take the keys meant for the UI: esc was sometimes lost.
    """

    pipe = subprocess.PIPE if capture or detached else None
    with subprocess.Popen(
        list(argv),
        env=None if env is None else dict(env),
        cwd=cwd,
        stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL if capture or detached else None,
        stdout=pipe,
        stderr=pipe,
        text=True,
    ) as child:
        _track(child)
        try:
            stdout, stderr = child.communicate(input=stdin_text, timeout=timeout)
        except subprocess.TimeoutExpired:
            child.kill()
            child.communicate()
            raise
        finally:
            _untrack(child)
        return subprocess.CompletedProcess(list(argv), child.returncode, stdout, stderr)


def stream(
    argv: Sequence[str],
    on_line: Callable[[str], None],
    *,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> int:
    """Run ``argv`` with stdin closed, hand each output line (stderr merged) to ``on_line``; the exit code."""

    with subprocess.Popen(
        list(argv),
        env=None if env is None else dict(env),
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    ) as child:
        _track(child)
        try:
            if child.stdout is not None:
                for line in child.stdout:
                    on_line(line.rstrip("\n"))
            return child.wait()
        finally:
            _untrack(child)
