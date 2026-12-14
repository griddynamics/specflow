"""The one place that starts other programs (docker, claude, sh): argv lists only, never a shell."""

from __future__ import annotations

import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path


def run(
    argv: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
    capture: bool = False,
    timeout: float | None = None,
    detached: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run ``argv``; output is captured as text when ``capture``, else it goes to the terminal.

    ``detached`` also closes stdin, so the program can never ask a question (needed under a full-screen UI).
    """

    return subprocess.run(
        list(argv),
        env=None if env is None else dict(env),
        cwd=cwd,
        capture_output=capture or detached,
        stdin=subprocess.DEVNULL if detached else None,
        text=True,
        timeout=timeout,
        check=False,
    )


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
        if child.stdout is not None:
            for line in child.stdout:
                on_line(line.rstrip("\n"))
        return child.wait()
