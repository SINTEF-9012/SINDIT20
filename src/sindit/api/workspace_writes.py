"""One write request at a time per workspace.

Routes run in FastAPI's thread pool (BE-24), so two requests can now run at
the same time. A route that changes a workspace's graph and the runtimes built
from it (connectors, properties, AI invokers) runs under its workspace's lock,
so the graph write and the runtime change of one request are not interleaved
with another request's: a save and a delete of the same node, or two
overwrites of one value, end as if one ran after the other, as they did when
these routes ran on the event loop. Reads, and writes in other workspaces,
are not held up.

A request waiting for the lock waits on the event loop, not in a worker
thread: writes queued behind a slow one in one workspace leave the thread
pool to everybody else."""

import asyncio
import functools
import threading
from collections import deque

from fastapi import HTTPException
from fastapi.concurrency import run_in_threadpool

from sindit.util.runtime_registry import workspace_closed, workspace_gone


class WorkspaceWriteLock:
    """A first-come lock awaited on an event loop; it may be released from
    any thread and handed to a waiter on any loop."""

    def __init__(self):
        self._mutex = threading.Lock()
        self._held = False
        self._waiters: deque = deque()  # (loop, future), first come first

    async def acquire(self):
        loop = asyncio.get_running_loop()
        with self._mutex:
            if not self._held:
                self._held = True
                return
            future = loop.create_future()
            self._waiters.append((loop, future))
        try:
            await future
        except asyncio.CancelledError:
            with self._mutex:
                if (loop, future) in self._waiters:
                    self._waiters.remove((loop, future))
                    raise
            # The lock was handed over already: pass it on.
            if future.done() and not future.cancelled():
                self.release()
            raise

    def release(self):
        """Hand the lock to the next waiter, or free it."""
        while True:
            with self._mutex:
                if not self._waiters:
                    self._held = False
                    return
                loop, future = self._waiters.popleft()
            try:
                loop.call_soon_threadsafe(self._grant, future)
                return
            except RuntimeError:
                continue  # its loop is closed: the next waiter

    def _grant(self, future):
        if future.cancelled():
            self.release()  # its waiter left
        else:
            future.set_result(None)


_guard = threading.Lock()
_locks: dict[str, WorkspaceWriteLock] = {}


def workspace_write_lock(workspace_uri: str) -> WorkspaceWriteLock:
    """The lock of the workspace graph ``workspace_uri``."""
    with _guard:
        return _locks.setdefault(workspace_uri, WorkspaceWriteLock())


def one_write_per_workspace(route=None, *, refuse_deleted: bool = True):
    """Run the blocking ``route`` (called with a ``workspace:
    RequestWorkspace`` keyword argument, as FastAPI does) in the thread pool
    under its workspace's write lock, waiting for the lock on the event
    loop.

    A request whose workspace was deleted while it waited for the lock
    answers 403, as one naming that workspace afterwards does, and changes
    nothing, also when a workspace with the same graph was created since
    (B10.1); unless ``refuse_deleted`` is false (the delete itself, which
    checks on its own: ``@one_write_per_workspace(refuse_deleted=False)``)."""
    if route is None:
        return functools.partial(one_write_per_workspace, refuse_deleted=refuse_deleted)

    def refuse_if_deleted(workspace) -> None:
        kg = getattr(workspace, "kg", None)
        gone = workspace_gone(kg) if kg is not None else workspace_closed(workspace.uri)
        if refuse_deleted and gone:
            # Imported here: this module needs no app to be imported.
            from sindit.api.authentication_endpoints import UNKNOWN_WORKSPACE

            raise HTTPException(status_code=403, detail=UNKNOWN_WORKSPACE)

    @functools.wraps(route)
    async def locked(*args, **kwargs):
        lock = workspace_write_lock(kwargs["workspace"].uri)
        await lock.acquire()
        # The lock is released by whoever claims the route first: its worker
        # when the route has ended (also if this request is cancelled
        # meanwhile), or this request if it is cancelled before the worker
        # started (the worker then does not run the route).
        claim = threading.Lock()

        def run():
            if not claim.acquire(blocking=False):
                return None
            try:
                refuse_if_deleted(kwargs["workspace"])
                return route(*args, **kwargs)
            finally:
                lock.release()

        try:
            return await run_in_threadpool(run)
        except BaseException:
            if claim.acquire(blocking=False):
                lock.release()
            raise

    locked.one_write_per_workspace = True
    return locked
