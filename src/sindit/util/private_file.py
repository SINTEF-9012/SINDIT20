"""Owner-only files that are replaced atomically (BE-28, BE-30).

The file vault and the workspace registry hold secrets and every user's
workspace mapping. They are written to a temporary file in the same folder,
flushed to disk and renamed over the old file, so a crash or a full disk
leaves either the old or the new content, never a torn file. The files are
created with mode 0600 (owner read and write only), and a file that is
readable by others is tightened to 0600 when it is read or written.
"""

import errno
import os
import stat
import tempfile

from sindit.util.log import logger

PRIVATE_FILE_MODE = 0o600


def _tighten(fd: int, path: str) -> None:
    """Remove group and other permissions from the open file *fd*.

    The open descriptor is changed, not the path, so a file swapped in after
    opening is never touched. A file SINDIT does not own (or a read-only
    mount) is left as it is, with a warning."""
    mode = stat.S_IMODE(os.fstat(fd).st_mode)
    if not mode & 0o077:
        return
    try:
        os.fchmod(fd, mode & 0o700)
    except OSError as exc:
        logger.warning(
            "Could not restrict the permissions of %s to its owner (%s); "
            "restrict them by hand (chmod 600)",
            path,
            type(exc).__name__,
        )


def read_private_file(path: str) -> bytes:
    """Return the content of *path*, after restricting its permissions to the
    owner if it is readable or writable by others. Raises ``OSError`` (for
    example ``FileNotFoundError``) if it cannot be read."""
    with open(path, "rb") as f:
        _tighten(f.fileno(), path)
        return f.read()


def _fsync_folder(folder: str) -> None:
    """Make a rename in *folder* durable; not every file system allows it."""
    try:
        fd = os.open(folder, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _write_in_place(target: str, data: bytes) -> None:
    """Overwrite *target* itself. Only for a file that cannot be replaced
    because it is a mount point (a single file mounted into a container)."""
    fd = os.open(target, os.O_WRONLY | os.O_TRUNC)
    with os.fdopen(fd, "wb") as f:
        _tighten(f.fileno(), target)
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


def write_private_file(path: str, data: bytes) -> None:
    """Replace the content of *path* with *data* atomically, as a file with
    mode 0600.

    The data goes to a temporary file in the same folder, which is flushed to
    disk and then renamed over *path* (``os.replace``). If anything fails
    before the rename, *path* is unchanged and the temporary file is removed.
    If *path* is a symbolic link, the file it points to is replaced and the
    link is kept. The folder must be writable.

    If *path* is a mount point (a single file mounted into a container), it
    cannot be replaced; it is then overwritten in place, with a warning, and
    an interrupted write can leave it torn. Mount the folder instead.
    """
    target = os.path.realpath(path)
    folder = os.path.dirname(target)
    fd, temp_path = tempfile.mkstemp(
        dir=folder, prefix=f".{os.path.basename(target)}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "wb") as f:
            os.fchmod(f.fileno(), PRIVATE_FILE_MODE)
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.replace(temp_path, target)
        except OSError as exc:
            if exc.errno != errno.EBUSY:
                raise
            logger.warning(
                "%s is a mount point and cannot be replaced atomically; "
                "writing it in place. Mount its folder instead of the file.",
                target,
            )
            os.unlink(temp_path)
            _write_in_place(target, data)
            return
    except BaseException:
        try:
            os.unlink(temp_path)
        except FileNotFoundError:
            pass
        raise
    _fsync_folder(folder)
