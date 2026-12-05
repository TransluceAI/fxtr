"""Run step attempts in worker processes, each with its own interpreter.

One Python process runs one thread of Python at a time, so a job whose steps spend CPU (reading
model responses, parsing, building results) stops scaling at one core. A
:class:`~fxtr.runner.worker_pool.pool.WorkerPool` runs the step bodies in several worker processes
and keeps everything else in the host process: the runner, the database, and every workflow body.

- :mod:`~fxtr.runner.worker_pool.pool`: the host side, :class:`WorkerPool`, whose executor sends
  step runs to the workers.
- :mod:`~fxtr.runner.worker_pool.process`: the worker process, and the run session that a step
  talks to there.
- :mod:`~fxtr.runner.worker_pool.frames`: the frames that the two sides send each other.
"""

from fxtr.runner.worker_pool.pool import WorkerExitedError, WorkerPool, WorkerSetupError

__all__ = ["WorkerExitedError", "WorkerPool", "WorkerSetupError"]
