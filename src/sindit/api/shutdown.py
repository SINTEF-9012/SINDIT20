"""The server's shutdown, as the responses in progress see it (B11.2).

When it stops (Ctrl+C, SIGTERM), uvicorn first waits for every response in
progress to end, and only then runs the app's shutdown handlers (connectors,
startup loading, token renewal). A ``/kg/stream`` response never ended by
itself, so the server waited for it until a second Ctrl+C forced the exit: the
shutdown handlers did not run, and the cancelled stream and lifespan tasks
logged ``CancelledError`` tracebacks. ``run_sindit.serve`` marks the shutdown
when uvicorn begins it (``begin``). A stream then ends its response, also while
it waits for a GraphDB read (``call_unless_shutting_down``), and one that still
runs ``STALLED_STREAM_GRACE`` seconds later (its client stopped reading, so a
write waits) is cut (``StreamUntilShutdown``); the server drops the
connections of streams that ended during the shutdown and whose data are not
taken, and then stops as without one.
"""

import asyncio
import threading

import anyio
from starlette.responses import StreamingResponse

# Seconds between two looks at the mark while a stream waits.
CHECK_INTERVAL = 0.5

# Seconds a stream may still run after the shutdown has begun before it is cut.
STALLED_STREAM_GRACE = 2.0

# What ``call_unless_shutting_down`` returns when the shutdown came first.
SHUTTING_DOWN = object()

# Reads of streams running at once (as the worker pool's default limit); a
# slot is free again when its read returns, also one no stream waits for.
STREAM_READ_LIMIT = 40

# Scope key of the connection's peer address as the server saw it (before
# proxy headers replace the client), set by ``KeepPeer``.
PEER = "sindit.peer"

_begun = threading.Event()
_read_slots = threading.BoundedSemaphore(STREAM_READ_LIMIT)
# Peer addresses of the connections whose stream ended during the shutdown.
_ended_peers: set[tuple] = set()
_ended_lock = threading.Lock()


def begin() -> None:
    """Mark the shutdown as begun: streams end their responses."""
    _begun.set()


def reset() -> None:
    """Clear the mark (at the app's startup: a server started again in the same
    process, as in the tests, serves streams again)."""
    _begun.clear()
    with _ended_lock:
        _ended_peers.clear()


def begun() -> bool:
    return _begun.is_set()


async def wait_unless_shutting_down(seconds: float) -> bool:
    """Wait up to ``seconds``; return early, with ``True``, once the shutdown
    has begun (at once if it has)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    while not _begun.is_set():
        remaining = deadline - loop.time()
        if remaining <= 0:
            return False
        await asyncio.sleep(min(CHECK_INTERVAL, remaining))
    return True


async def wait_until_begun() -> None:
    while not _begun.is_set():
        await asyncio.sleep(CHECK_INTERVAL)


async def call_unless_shutting_down(func, *args):
    """``func(*args)`` in a thread of its own; once the shutdown has begun,
    stop waiting for it (also for a free slot) and return ``SHUTTING_DOWN``.
    The thread is a daemon thread, so a read still waiting for GraphDB (up to
    ``GRAPHDB_TIMEOUT``) keeps the process from exiting neither now nor after
    the shutdown: a worker thread of the pool would (``run_in_threadpool``).
    At most ``STREAM_READ_LIMIT`` reads run at once. Its exception is raised.
    """
    while not _read_slots.acquire(blocking=False):
        if _begun.is_set():
            return SHUTTING_DOWN
        await asyncio.sleep(CHECK_INTERVAL)
    loop = asyncio.get_running_loop()
    future = loop.create_future()

    def settle(value, error):
        if not future.done():
            if error is None:
                future.set_result(value)
            else:
                future.set_exception(error)

    def run():
        try:
            value, error = func(*args), None
        except BaseException as e:  # noqa: BLE001 - raised by the caller
            value, error = None, e
        finally:
            _read_slots.release()
        try:
            loop.call_soon_threadsafe(settle, value, error)
        except RuntimeError:
            pass  # the loop has closed: nobody waits any more

    try:
        threading.Thread(target=run, name="stream-read", daemon=True).start()
    except BaseException:
        _read_slots.release()
        raise
    try:
        while not future.done():
            if _begun.is_set():
                return SHUTTING_DOWN
            await asyncio.wait({future}, timeout=CHECK_INTERVAL)
        return future.result()
    finally:
        # Given up (shutdown, or the client left): a later outcome is dropped.
        future.cancel()


class StreamUntilShutdown(StreamingResponse):
    """A streaming response that is cut ``STALLED_STREAM_GRACE`` seconds after
    the shutdown has begun if it has not ended by then: its generator ends at
    the shutdown, but a write to a client that stopped reading waits until the
    client reads (uvicorn then logs that the response was not completed).

    uvicorn closes the connection of a response that ended during the shutdown,
    cut or finished, and a closed connection waits until its buffered data are
    sent, which such a client never takes: the connection's peer is noted, and
    ``run_sindit.Server`` drops it (``ended_at_shutdown``)."""

    async def __call__(self, scope, receive, send) -> None:
        outcome = {}
        try:
            async with anyio.create_task_group() as group:

                async def respond():
                    try:
                        await super(StreamUntilShutdown, self).__call__(
                            scope, receive, send
                        )
                    except Exception as e:  # noqa: BLE001 - raised below
                        outcome["error"] = e
                    group.cancel_scope.cancel()

                async def cut_when_stalled():
                    await wait_until_begun()
                    await anyio.sleep(STALLED_STREAM_GRACE)
                    group.cancel_scope.cancel()

                group.start_soon(respond)
                group.start_soon(cut_when_stalled)
        finally:
            peer = scope.get(PEER)
            if _begun.is_set() and peer:
                with _ended_lock:
                    _ended_peers.add(tuple(peer[:2]))
        if "error" in outcome:
            raise outcome["error"]


def ended_at_shutdown(peername) -> bool:
    """Whether a stream of the connection with this peer address (as
    ``transport.get_extra_info("peername")`` gives it) ended, cut or finished,
    after the shutdown had begun."""
    if not isinstance(peername, (tuple, list)) or len(peername) < 2:
        return False
    with _ended_lock:
        return tuple(peername[:2]) in _ended_peers


class KeepPeer:
    """Keeps the connection's peer address in the scope (``PEER``) before
    proxy headers replace ``client``, so the connection of a stream that ended
    during the shutdown can be told apart from the others. The outermost
    middleware (``api/api.py``)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope.get("client"):
            scope[PEER] = tuple(scope["client"])
        await self.app(scope, receive, send)
