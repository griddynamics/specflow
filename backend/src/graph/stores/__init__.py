"""Graph stores: the PostgreSQL store behind the ``GraphStore`` port (``graph.core.store``).

``build_store(config)`` is the one place that turns settings into a concrete store. It imports the
PostgreSQL adapter (and with it SQLAlchemy and asyncpg) only when called, so a process that reads the
store settings alone (``graph.stores.config``) does not load the SQL SDKs.
"""

from __future__ import annotations

import importlib
from typing import cast

# graph.core first: importing it loads the store port in an order that works whichever module of this
# package a process imports first (test_graph_stores.py runs each as the first import).
from graph.core.store import GraphStore
from graph.stores.config import BACKENDS, StoreConfig

__all__ = ["BACKENDS", "StoreConfig", "build_store"]


def build_store(config: StoreConfig) -> GraphStore:
    """The PostgreSQL store for ``config``. No connection is opened until first use."""

    adapter = importlib.import_module("graph.stores.postgres")
    return cast(GraphStore, adapter.PostgresStore.from_config(config))
