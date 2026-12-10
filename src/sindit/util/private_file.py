"""Owner-only files that are replaced atomically (BE-28, BE-30).

The file vault and the workspace registry hold secrets and every user's
workspace mapping. They are written to a temporary file in the same folder,
flushed to disk and renamed over the old file, so a crash or a full disk
leaves either the old or the new content, never a torn file. The files are
created with mode 0600 (owner read and write only), and a file that is
readable by others is tightened to 0600 when it is read or written.

Permissions and ownership are handled on POSIX systems only. On Windows the
files are written atomically, but who may read them is decided by the
folder's access control list (ACL), which the new file inherits.
"""

import errno
import os
import stat
import tempfile

from sindit.util.log import logger

PRIVATE_FILE_MODE = 0o600

# Temporary files: ".sindit-<random>.tmp" in the target's folder. The prefix
# is short so that any file name that fits the file system leaves room.
TEMP_PREFIX = ".sindit-"
TEMP_SUFFIX = ".tmp"

# Errors of a folder fsync that mean "not supported here", not a failure.
_FSYNC_UNSUPPORTED = {errno.EINVAL, errno.EBADF, errno.ENOTSUP}
_FSYNC_UNSUPPORTED.add(getattr(errno, "EOPNOTSUPP", errno.ENOTSUP))

_POSIX_MODES = os.name == "posix"


class NotDurableError(OSError):
    """The new content replaced the file, but the rename could not be
    flushed to disk: after a crash the old content may come back.

    Raised after the rename, so the new content is what the file holds now;
    callers keep it in memory as well."""


def _tighten(fd: int, name: str) -> None:
    """Remove group and other permissions from the open file *fd*.

    The open descriptor is changed, not the path, so a file swapped in after
    opening is never touched. A file SINDIT does not own (or a read-only
    mount) is left as it is, with a warning naming the file *name*."""
    if not _POSIX_MODES:
        return
    mode = stat.S_IMODE(os.fstat(fd).st_mode)
    if not mode & 0o077:
        return
    try:
        os.fchmod(fd, mode & 0o700)
    except OSError as exc:
        logger.warning(
            "Could not restrict the permissions of %s to its owner (%s); "
            "restrict them by hand (chmod 600)",
            name,
            type(exc).__name__,
        )


def read_private_file(path: str, log_name: str | None = None) -> bytes:
    """Return the content of *path*, after restricting its permissions to the
    owner if it is readable or writable by others. Raises ``OSError`` (for
    example ``FileNotFoundError``) if it cannot be read.

    A warning names the file by *log_name* if given, else by *path*: pass it
    for a path that holds a username (B6.2)."""
    with open(path, "rb") as f:
        _tighten(f.fileno(), log_name or path)
        return f.read()


def _fsync_folder(folder: str, target: str) -> None:
    """Make the rename in *folder* durable.

    Only a platform without folder descriptors (not POSIX) or a file system
    that cannot sync a folder (``EINVAL``, ``ENOTSUP``, ...) is skipped; any
    other failure to open, sync or close the folder raises
    :class:`NotDurableError`."""
    if not _POSIX_MODES:
        return
    try:
        fd = os.open(folder, os.O_RDONLY)
    except OSError as exc:
        raise NotDurableError(exc.errno, "Folder sync failed", target) from exc
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.errno not in _FSYNC_UNSUPPORTED:
            _close_quietly(fd)
            raise NotDurableError(exc.errno, "Folder sync failed", target) from exc
    except BaseException:
        _close_quietly(fd)
        raise
    try:
        os.close(fd)
    except OSError as exc:
        raise NotDurableError(exc.errno, "Folder sync failed", target) from exc


def _close_quietly(fd: int) -> None:
    """Close *fd* while another error is being raised."""
    try:
        os.close(fd)
    except OSError:
        pass


def _check_existing(target: str, fd: int) -> None:
    """Keep what writing the file in place used to keep: a file the backend
    may not write is not replaced, and the file keeps its owner and group.

    *fd* is the temporary file; it gets the existing file's owner and group.
    Raises ``PermissionError`` (nothing replaced) if the existing file is not
    writable, or its owner or group cannot be kept.
    """
    try:
        existing = os.stat(target)
    except FileNotFoundError:
        return
    if not os.access(target, os.W_OK):
        raise PermissionError(errno.EACCES, "The file is not writable", target)
    if not hasattr(os, "fchown"):
        return
    temp = os.fstat(fd)
    if (temp.st_uid, temp.st_gid) == (existing.st_uid, existing.st_gid):
        return
    try:
        os.fchown(fd, existing.st_uid, existing.st_gid)
    except PermissionError as exc:
        raise PermissionError(
            exc.errno,
            "The file's owner or group cannot be kept; make the backend's user "
            "its owner and a member of its group",
            target,
        ) from None


def write_private_file(path: str, data: bytes) -> None:
    """Replace the content of *path* with *data* atomically, as a file with
    mode 0600.

    The data goes to a temporary file in the same folder, which is flushed to
    disk and then renamed over *path* (``os.replace``). If anything fails
    before the rename, *path* is unchanged and the temporary file is removed;
    if the rename cannot be flushed to disk, :class:`NotDurableError` is
    raised after it. If *path* is a symbolic link, the file it points to is
    replaced and the link is kept. The folder must be writable. On POSIX
    systems an existing file keeps its owner and group; one the backend may
    not write, or whose owner or group it cannot keep, is not replaced
    (``PermissionError``). A file that is a mount point (a single file
    mounted into a container) cannot be replaced: ``OSError`` (``EBUSY``),
    file unchanged.
    """
    target = os.path.realpath(path)
    folder = os.path.dirname(target)
    fd, temp_path = tempfile.mkstemp(dir=folder, prefix=TEMP_PREFIX, suffix=TEMP_SUFFIX)
    try:
        with os.fdopen(fd, "wb") as f:
            if _POSIX_MODES:
                os.fchmod(f.fileno(), PRIVATE_FILE_MODE)
                _check_existing(target, f.fileno())
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_path, target)
    except BaseException:
        try:
            os.unlink(temp_path)
        except FileNotFoundError:
            pass
        raise
    _fsync_folder(folder, target)
