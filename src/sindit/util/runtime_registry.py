"""Helpers for the runtime registries of connectors, properties and AI
invokers: their key (BE-12), and background work per key where the newest
request wins (BE-42)."""

import threading
from typing import Callable, Hashable

from sindit.util.log import logger


def registry_key(kg_connector, uri) -> tuple[str, str]:
    """The registry key of node ``uri`` in the workspace ``kg_connector``
    (a ``SINDITKGConnector`` bound with ``for_graph``) is bound to: the same
    URI in two workspaces has two keys."""
    return (kg_connector.get_graph_uri(), str(uri))


class LatestOnly:
    """Runs work in the background one at a time per key.

    Work asked for while earlier work for the same key is queued or running
    runs after it; if several such requests arrive, only the newest runs. So
    no request is dropped in favour of an older one, and the last request
    made is the last one run.

    ``submit`` hands a callable to a thread pool; it is called for every new
    run, so a caller can pass ``lambda fn: <module>._pool.submit(fn)`` and
    tests can replace the pool.
    """

    def __init__(self, submit: Callable[[Callable[[], None]], object]):
        self._submit = submit
        self._lock = threading.Lock()
        # key -> the next work to run after the current one (None: nothing
        # waiting). A key is present while its work is queued or running.
        self._waiting: dict = {}

    def run(self, key: Hashable, work: Callable[[], None]) -> None:
        with self._lock:
            if key in self._waiting:
                self._waiting[key] = work
                return
            self._waiting[key] = None
        try:
            self._submit(lambda: self._drain(key, work))
        except BaseException:
            with self._lock:
                self._waiting.pop(key, None)
            raise

    def _drain(self, key: Hashable, work: Callable[[], None]) -> None:
        while work is not None:
            try:
                work()
            except Exception as e:
                logger.error(f"Background work for {key} failed: {type(e).__name__}")
            with self._lock:
                work = self._waiting[key]
                if work is None:
                    del self._waiting[key]
                else:
                    self._waiting[key] = None
