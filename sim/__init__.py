"""Local incident-remediation drill: a rehearsal of preserve / contain / restart
choices on a small simulated fleet.

Quick start::

    python -m sim night-shift --mode guard
    python -m sim night-shift --mode naive
    python -m sim night-shift --compare
"""

from .engine import Engine
from .scenarios import available, builtin, load

__all__ = ["Engine", "available", "builtin", "load"]
