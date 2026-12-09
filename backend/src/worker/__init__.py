"""The parser process (``specflow worker``): it works off the parse queue in PostgreSQL (``db.parse_jobs``).

``worker.run`` is the loop, ``worker.parse`` one job, ``worker.conversion`` the blocking conversion step;
``worker.health_server`` serves the liveness port.
"""
