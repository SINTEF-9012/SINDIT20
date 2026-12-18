"""Helpers for the runtime registries of connectors, properties and AI
invokers: their key (BE-12), and the order of the requests that change a
key's runtime (BE-42)."""

import contextlib
import threading
from typing import Hashable


def registry_key(kg_connector, uri) -> tuple[str, str]:
    """The registry key of node ``uri`` in the workspace ``kg_connector``
    (a ``SINDITKGConnector`` bound with ``for_graph``) is bound to: the same
    URI in two workspaces has two keys."""
    return (kg_connector.get_graph_uri(), str(uri))


class Tickets:
    """Orders the requests that change the runtime of a registry key.

    Each request (save, refresh, delete, queued start) takes a ticket when it
    is made and releases it when it is done; only the request holding the
    newest ticket of a key may install, replace or tear down that key's
    runtime or write its status. So a request made later always wins over
    one still queued or running, whatever order they run in. A key is kept
    only while one of its requests is in progress.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._last = 0
        # key -> [newest ticket, requests in progress, the key's lock]
        self._keys: dict = {}

    def take(self, key: Hashable, supersede: bool = True) -> int | None:
        """A new ticket for ``key``. With ``supersede`` false (a request
        that only makes sure a runtime exists), None while another request
        for ``key`` is in progress: that one decides."""
        with self._lock:
            entry = self._keys.get(key)
            if entry is not None and not supersede:
                return None
            if entry is None:
                entry = self._keys[key] = [0, 0, threading.RLock()]
            self._last += 1
            entry[0] = self._last
            entry[1] += 1
            return self._last

    def lock(self, key: Hashable):
        """A lock of ``key``, for requests that must not overlap; only while
        holding a ticket of ``key`` (it lives as long as the key's
        requests)."""
        with self._lock:
            return self._keys[key][2]

    def is_current(self, key: Hashable, ticket: int) -> bool:
        with self._lock:
            entry = self._keys.get(key)
            return entry is not None and entry[0] == ticket

    def release(self, key: Hashable, ticket: int) -> None:
        with self._lock:
            entry = self._keys[key]
            entry[1] -= 1
            if entry[1] == 0:
                del self._keys[key]


class KeyLocks:
    """One lock per key, for requests of a key that must not overlap; a key
    is kept only while its lock is held or waited for."""

    def __init__(self):
        self._lock = threading.Lock()
        # key -> [the key's lock, requests holding or waiting for it]
        self._keys: dict = {}

    @contextlib.contextmanager
    def hold(self, key: Hashable):
        with self._lock:
            entry = self._keys.setdefault(key, [threading.RLock(), 0])
            entry[1] += 1
        try:
            with entry[0]:
                yield
        finally:
            with self._lock:
                entry[1] -= 1
                if entry[1] == 0:
                    del self._keys[key]


# Workspace graphs being deleted or deleted (B10.1): no runtime of theirs may
# be installed. Marked before a workspace's runtimes are stopped, so a start,
# refresh or startup loading under way installs nothing afterwards (each
# registry checks under its own lock, where it installs); cleared when the
# delete fails, or when a workspace with that graph is created again.
_closed_lock = threading.Lock()
_closed_workspaces: set[str] = set()


def close_workspace(graph_uri: str) -> None:
    """Refuse every runtime of workspace ``graph_uri`` from now on."""
    with _closed_lock:
        _closed_workspaces.add(str(graph_uri))


def reopen_workspace(graph_uri: str) -> None:
    """Let runtimes of workspace ``graph_uri`` be installed again."""
    with _closed_lock:
        _closed_workspaces.discard(str(graph_uri))


def workspace_closed(graph_uri: str) -> bool:
    """Whether workspace ``graph_uri`` is being deleted or was deleted."""
    with _closed_lock:
        return str(graph_uri) in _closed_workspaces
