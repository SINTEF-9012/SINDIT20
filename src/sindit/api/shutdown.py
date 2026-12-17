"""The server's shutdown, as the responses in progress see it (B11.2).

When it stops (Ctrl+C, SIGTERM), uvicorn first waits for every response in
progress to end, and only then runs the app's shutdown handlers (connectors,
startup loading, token renewal). A ``/kg/stream`` response never ends by
itself, so the server waited for it until a second Ctrl+C forced the exit: the
shutdown handlers did not run, and the cancelled stream and lifespan tasks
logged ``CancelledError`` tracebacks. ``run_sindit.serve`` marks the shutdown
when uvicorn begins it (``begin``); a stream then ends its response, and the
server stops as without one.
"""

import asyncio
import threading

# Seconds between two looks at the mark while a stream waits for its next read.
CHECK_INTERVAL = 0.5

_begun = threading.Event()


def begin() -> None:
    """Mark the shutdown as begun: streams end their responses."""
    _begun.set()


def reset() -> None:
    """Clear the mark (at the app's startup: a server started again in the same
    process, as in the tests, serves streams again)."""
    _begun.clear()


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
