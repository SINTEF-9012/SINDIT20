"""One write request at a time per workspace.

Routes run in FastAPI's thread pool (BE-24), so two requests can now run at
the same time. A route that changes a workspace's graph and the runtimes built
from it (connectors, properties, AI invokers) runs under its workspace's lock,
so the graph write and the runtime change of one request are not interleaved
with another request's: a save and a delete of the same node, or two
overwrites of one value, end as if one ran after the other, as they did when
these routes ran on the event loop. Reads, and writes in other workspaces,
are not held up."""

import functools
import threading

_guard = threading.Lock()
_locks: dict[str, threading.RLock] = {}


def workspace_write_lock(workspace_uri: str) -> threading.RLock:
    """The lock of the workspace graph ``workspace_uri``."""
    with _guard:
        return _locks.setdefault(workspace_uri, threading.RLock())


def one_write_per_workspace(route):
    """Run ``route`` (called with a ``workspace: RequestWorkspace`` keyword
    argument, as FastAPI does) under its workspace's write lock."""

    @functools.wraps(route)
    def locked(*args, **kwargs):
        with workspace_write_lock(kwargs["workspace"].uri):
            return route(*args, **kwargs)

    locked.one_write_per_workspace = True
    return locked
