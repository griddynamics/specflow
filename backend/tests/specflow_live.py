"""Gating helpers for the live test tiers.

``requires_live("POSTGRES")`` skips a test unless ``SPECFLOW_TEST_POSTGRES=1``.
"""

from __future__ import annotations

import os
from typing import Final

import pytest

LIVE_NAMES: Final = ("POSTGRES", "NEO4J", "LLM_GATEWAY", "MCP_E2E", "MCP_CLAUDE")


def live_enabled(name: str) -> bool:
    """True when ``SPECFLOW_TEST_<name>=1`` is set."""

    if name not in LIVE_NAMES:
        raise ValueError(f"Unknown live tier {name!r}; expected one of {LIVE_NAMES}")
    return os.environ.get(f"SPECFLOW_TEST_{name}") == "1"


def requires_live(name: str) -> pytest.MarkDecorator:
    """Skip unless ``SPECFLOW_TEST_<name>=1``; use as a decorator or ``pytestmark``."""

    if name not in LIVE_NAMES:
        raise ValueError(f"Unknown live tier {name!r}; expected one of {LIVE_NAMES}")
    return pytest.mark.skipif(
        not live_enabled(name),
        reason=f"set SPECFLOW_TEST_{name}=1 (run with `--env-file ../.env.local`) to run this live test",
    )
