"""The temporary directories a killed process left: removed at the next start.

A process that is killed (SIGKILL, out of memory, a restart) leaves its ``tempfile.TemporaryDirectory`` behind: a
GitHub clone (``github.clone_check.CLONE_PREFIX``, up to 1 GiB) or a parse's downloaded file
(``file_parsers.convert.PARSE_TEMP_PREFIX``). The temporary directory survives a container restart (an ``emptyDir``,
a compose volume), so the api's clone recovery and the parser remove their own leftovers at start, while none of
theirs runs.

``remove_leftovers(prefix)`` removes every directory whose name starts with ``prefix`` directly under
``tempfile.gettempdir()``, off the event loop. A symlink or a file is never removed and never followed. It never
raises: a failure is logged with its count and the class of the last error.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
from pathlib import Path

from logger.containment import Contain
from logger.logger import INFO, WARNING, get_logger, log_event

logger = get_logger("file_parsers.leftovers")


def _remove(root: Path, prefix: str) -> tuple[int, int, str | None]:
    """``(removed, failed, class of the last error)``."""

    removed, failed, error_type = 0, 0, None
    with os.scandir(root) as entries:
        for entry in entries:
            if not entry.name.startswith(prefix) or not entry.is_dir(follow_symlinks=False):
                continue
            try:
                shutil.rmtree(entry.path)
            except OSError as error:
                failed, error_type = failed + 1, type(error).__name__
            else:
                removed += 1
    return removed, failed, error_type


async def remove_leftovers(prefix: str) -> int:
    """Remove the directories named ``prefix*`` under the temporary directory; returns how many went."""

    removed, failed, error_type = 0, 0, None
    with Contain() as contained:
        removed, failed, error_type = await asyncio.to_thread(_remove, Path(tempfile.gettempdir()), prefix)
    if contained.error is not None:
        error_type = contained.error_type
    if removed:
        log_event(logger, INFO, "temp.leftovers.removed", prefix=prefix, count=removed)
    if error_type is not None:
        log_event(logger, WARNING, "temp.leftovers.failed", prefix=prefix, count=failed, error_type=error_type)
    return removed
