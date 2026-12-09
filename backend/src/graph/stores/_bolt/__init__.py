"""Shared Bolt machinery: executor, Cypher dialect and Cypher schema objects.

Used by every store that speaks Bolt and Cypher; a backend folder (``graph.stores.arcadedb``) adds its
dialect, schema manager, error codes and defaults on top. ArcadeDB is reached over Bolt with the ``neo4j``
Python driver (Apache 2.0).
"""

from __future__ import annotations
