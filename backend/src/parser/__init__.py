"""The parser process (``specflow parser``): it works off the parse queue in PostgreSQL (``db.parse_jobs``).

``parser.run`` is the loop, ``parser.parse`` one job, ``parser.conversion`` the blocking conversion step;
``parser.health_server`` serves the liveness port.
"""
