"""The backend's logger, and how errors and URLs are logged (BE-31, BE-32).

An exception's text can quote a value (a presigned S3 URL, an MQTT payload),
a query, a connection string or a model endpoint's key: the log has the
exception types, the status an S3 or HTTP error carries and where they were
raised (frames at DEBUG), never the texts, except of an exception marked
``LogSafe``. URLs are logged without user info, query and fragment
(``redact_url``).
"""

import hashlib
import logging
import traceback
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

FORMAT = "%(asctime)s %(levelname)s: [%(filename)s - %(funcName)s] %(message)s"
logging.basicConfig(format=FORMAT)
logger = logging.getLogger("sindit")
logger.setLevel(logging.DEBUG)


class AccessLogWithoutQuery(logging.Filter):
    """Drops the query string from uvicorn's access-log lines (B8.4): a query
    can name a workspace (whose graph name derives from the username) or node
    URIs. uvicorn logs ``(client address, method, path with query, HTTP
    version, status)``; the path keeps everything before the first ``?``
    (uvicorn percent-encodes a ``?`` in the path itself)."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) == 5 and isinstance(args[2], str):
            record.args = args[:2] + (args[2].split("?", 1)[0],) + args[3:]
        return True


def install_access_log_filter() -> None:
    """Puts ``AccessLogWithoutQuery`` on the ``uvicorn.access`` logger once.
    A logger's filters outlive uvicorn's logging config (``dictConfig`` keeps
    them), so it holds however the app is served."""
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, AccessLogWithoutQuery) for f in access.filters):
        access.addFilter(AccessLogWithoutQuery())


# Installed on import, with the logging set-up above: the app's modules
# import this one, so it holds when the app is imported (run_sindit.py, or
# ``uvicorn sindit.api.api:app``).
install_access_log_filter()


class LogSafe:
    """Marks an exception class whose texts are made for the log: they say
    what is wrong and quote no value, query, URL or secret. ``error_summary``
    quotes them."""


# S3 error codes logged as they are; any other code is response data an
# S3-compatible service may fill with anything, logged as "other".
_S3_CODES = frozenset(
    {
        "400",
        "403",
        "404",
        "AccessDenied",
        "AuthorizationHeaderMalformed",
        "BucketAlreadyExists",
        "BucketAlreadyOwnedByYou",
        "BucketNotEmpty",
        "EntityTooLarge",
        "ExpiredToken",
        "InternalError",
        "InvalidAccessKeyId",
        "InvalidArgument",
        "InvalidBucketName",
        "InvalidRequest",
        "InvalidToken",
        "MethodNotAllowed",
        "NoSuchBucket",
        "NoSuchKey",
        "NoSuchUpload",
        "NotFound",
        "NotImplemented",
        "PreconditionFailed",
        "RequestTimeTooSkewed",
        "ServiceUnavailable",
        "SignatureDoesNotMatch",
        "SlowDown",
    }
)

# Causes followed at most (a loop of causes ends there too).
_MAX_CAUSES = 8


def error_causes(error: BaseException):
    """``error`` and the exceptions it was raised from or while handling,
    outermost first; not past ``raise ... from None``."""
    for _ in range(_MAX_CAUSES):
        if error is None:
            return
        yield error
        if error.__cause__ is not None:
            error = error.__cause__
        elif error.__suppress_context__:
            return
        else:
            error = error.__context__


def _status(error: BaseException) -> str:
    """The code and HTTP status of an S3 (botocore) error, the HTTP status
    of a ``requests`` error with a response, the SQLSTATE of a PostgreSQL
    (psycopg2) error; else nothing."""
    pgcode = getattr(error, "pgcode", None)
    if isinstance(pgcode, str):
        return f" (SQLSTATE {pgcode})"
    response = getattr(error, "response", None)
    if isinstance(response, dict):
        error_info = response.get("Error")
        metadata = response.get("ResponseMetadata")
        code = error_info.get("Code") if isinstance(error_info, dict) else None
        if code is not None and (not isinstance(code, str) or code not in _S3_CODES):
            code = "other"
        status = metadata.get("HTTPStatusCode") if isinstance(metadata, dict) else None
        if not isinstance(status, int):
            status = None
        return f" (code {code}, HTTP status {status})"
    status = getattr(response, "status_code", None)
    if isinstance(status, int):
        return f" (HTTP status {status})"
    return ""


def _described(error: BaseException) -> str:
    if isinstance(error, LogSafe):
        return f"{type(error).__name__}({str(error)!r})"
    return type(error).__name__ + _status(error)


def error_summary(error: BaseException) -> str:
    """What the log says about ``error``: the types of its chain (with the
    status of an S3, HTTP or PostgreSQL error) and where the innermost one
    was raised, not their texts (only those of ``LogSafe`` exceptions)."""
    chain = list(error_causes(error))
    summary = " <- ".join(_described(e) for e in chain)
    frames = traceback.extract_tb(chain[-1].__traceback__)
    if frames:
        last = frames[-1]
        summary += f" at {Path(last.filename).name}:{last.lineno} in {last.name}"
    return summary


def error_frames(error: BaseException) -> str:
    """The traceback frames of ``error``'s chain (file, line, function and
    source line), each under its exception's type, without the texts."""
    parts = []
    for cause in error_causes(error):
        frames = traceback.format_list(traceback.extract_tb(cause.__traceback__))
        parts.append(type(cause).__name__ + ":\n" + "".join(frames))
    return "".join(parts)


def log_error(
    message: str, error: BaseException, *args, level: int = logging.ERROR
) -> None:
    """Log ``message % args`` at ``level`` followed by ``error_summary``,
    and at DEBUG ``error_frames``. ``message`` is a fixed text: values go
    into ``args`` (a URI can hold ``%``)."""
    logger.log(level, message + ": %s", *args, error_summary(error), stacklevel=2)
    if logger.isEnabledFor(logging.DEBUG):
        logger.debug(message + ", where:\n%s", *args, error_frames(error), stacklevel=2)


def redact_url(url) -> str:
    """``url`` without user info, query and fragment, which can hold a key
    or a signature (a presigned URL's). Anything but an HTTP(S) URL with a
    host (``user:password@host/path`` without a scheme, say) is not logged
    at all."""
    try:
        parts = urlsplit(str(url))
        hostname = parts.hostname
    except ValueError:
        return "<not an HTTP URL>"
    if parts.scheme.lower() not in ("http", "https") or not hostname:
        return "<not an HTTP URL>"
    host = parts.netloc.rpartition("@")[2]
    return urlunsplit((parts.scheme, host, parts.path, "", ""))


def account_ref(username: str) -> str:
    """A short reference to *username* for the log, which may be shared: the
    first 12 hex digits of its SHA-256 (docs/api.md: 'Usernames and workspace
    graphs'). Logs name an account by it, never by its username."""
    return hashlib.sha256(username.encode("utf-8")).hexdigest()[:12]


def node_ref(uri) -> str:
    """A short reference to the node *uri* for the log (a connection, a
    property, an AI node, a dataspace): the first 12 hex digits of the
    SHA-256 of the URI as text, as ``account_ref`` (docs/api.md: 'Usernames
    and workspace graphs'). Clients build node URIs from their workspace's
    prefix, which holds the username and the workspace name, so logs name a
    node by it, never by its URI (B12.1); the same URI gives the same
    reference in every line."""
    if uri is None:
        return "<none>"
    return hashlib.sha256(str(uri).encode("utf-8")).hexdigest()[:12]
