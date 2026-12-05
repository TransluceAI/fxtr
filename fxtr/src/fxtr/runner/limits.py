"""Defaults for how much of a job runs at once, and in how many processes.

This module imports nothing from the database layer. So the command line can show a default
without the runner extra, and without the cost of importing the Postgres runner.
:class:`~fxtr.runner.postgres.runner.RunLimits` takes its defaults from here.
"""

DEFAULT_STEP_LIMIT = 32
"""How many of a job's steps run at once when the launch does not say. It is the default of
:attr:`~fxtr.runner.postgres.runner.RunLimits.steps`, ``max_concurrency``, and
``--max-concurrency``."""

DEFAULT_WORKERS = 1
"""How many processes run a job's step bodies when the launch does not say. It is the default of
:attr:`~fxtr.runner.postgres.runner.RunLimits.workers`, ``workers``, and ``--workers``."""
