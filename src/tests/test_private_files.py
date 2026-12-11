"""The file vault and the workspace registry are replaced atomically, are
readable by their owner only, and a corrupt file is reported instead of being
reset (BE-28, BE-30).

Before this fix both were rewritten in place (``open(path, "w")``), so a
crash or a full disk during a save left a torn file; the registry then loaded
a JSON error as an empty registry, and the next save dropped every user's
workspaces. New files got the umask's mode, typically 0644.

A failure "between the temporary write and the rename" is simulated by making
``os.fsync`` (called on the temporary file before ``os.replace``) or
``os.replace`` itself fail. All files live in ``tmp_path``.
"""

import errno
import json
import os
import stat
import threading
from unittest import mock

import pytest

from sindit.authentication import workspace_service as workspace_module
from sindit.authentication.models import User
from sindit.authentication.workspace_service import (
    WorkspaceRegistryError,
    WorkspaceService,
)
from sindit.common.vault import vault as vault_module
from sindit.common.vault.vault import FsVault, FsVaultService, VaultFileError
from sindit.util import private_file


def mode_of(path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


def leftovers(folder) -> list[str]:
    """Temporary files left in *folder* by a failed write."""
    return sorted(name for name in os.listdir(folder) if name.endswith(".tmp"))


posix_only = pytest.mark.skipif(
    os.name != "posix", reason="permissions and folder sync are POSIX only"
)


@pytest.fixture(autouse=True)
def usual_umask():
    """New files would be 0644 without an explicit mode."""
    old = os.umask(0o022)
    yield
    os.umask(old)


@pytest.fixture
def registry_path(tmp_path, monkeypatch):
    path = tmp_path / "workspace.json"
    monkeypatch.setenv("WORKSPACE_PATH", str(path))
    return path


def alice() -> User:
    return User(username="alice")


def fail(exc: OSError):
    def failing(*args, **kwargs):
        raise exc

    return failing


# ------------------------------------------------------------ owner only


@posix_only
def test_new_vault_files_are_owner_only(tmp_path):
    path = tmp_path / "vault.properties"
    vault = FsVault(str(path))
    assert mode_of(path) == 0o600
    vault.storeSecret("conn/pass", "secret")
    assert mode_of(path) == 0o600

    user_vault = FsVaultService(str(path)).get_vault("alice")
    user_vault.storeSecret("conn/pass", "secret")
    assert mode_of(tmp_path / "vault_alice.properties") == 0o600


@posix_only
def test_new_workspace_registry_is_owner_only(registry_path):
    service = WorkspaceService()
    assert registry_path.read_text() == "{}"
    assert mode_of(registry_path) == 0o600
    service.create_workspace(alice(), "Plant")
    assert mode_of(registry_path) == 0o600


@posix_only
def test_existing_wide_files_are_tightened_when_loaded(tmp_path, registry_path):
    vault_path = tmp_path / "vault.properties"
    vault_path.write_text("conn/pass=secret\n")
    registry_path.write_text('{"alice": {}}')
    os.chmod(vault_path, 0o644)
    os.chmod(registry_path, 0o664)

    assert FsVault(str(vault_path)).resolveSecret("conn/pass") == "secret"
    assert WorkspaceService().workspaces == {"alice": {}}

    assert mode_of(vault_path) == 0o600
    assert mode_of(registry_path) == 0o600
    assert vault_path.read_text() == "conn/pass=secret\n"
    assert registry_path.read_text() == '{"alice": {}}'


@posix_only
def test_a_symlinked_vault_file_keeps_its_link(tmp_path):
    real = tmp_path / "data" / "vault.properties"
    real.parent.mkdir()
    link = tmp_path / "vault.properties"
    link.symlink_to(real)
    FsVault(str(link)).storeSecret("conn/pass", "secret")
    assert link.is_symlink()
    assert FsVault(str(real)).resolveSecret("conn/pass") == "secret"
    assert mode_of(real) == 0o600


# -------------------------------------------------- interrupted writes


@pytest.mark.parametrize("failing", ["fsync", "replace"])
def test_interrupted_vault_store_keeps_the_old_file(tmp_path, failing):
    path = tmp_path / "vault.properties"
    vault = FsVault(str(path))
    vault.storeSecret("old", "kept")
    before = path.read_bytes()

    with mock.patch.object(os, failing, fail(OSError(errno.EIO, "I/O error"))):
        with pytest.raises(OSError):
            vault.storeSecret("new", "lost")
        with pytest.raises(OSError):
            vault.deleteSecret("old")

    assert path.read_bytes() == before
    assert leftovers(tmp_path) == []
    # Memory matches the file: neither change is kept.
    assert vault.listSecretPaths() == ["old"]
    assert vault.resolveSecret("old") == "kept"
    assert FsVault(str(path)).listSecretPaths() == ["old"]


@pytest.mark.parametrize("failing", ["fsync", "replace"])
def test_interrupted_registry_write_keeps_the_old_file(registry_path, failing):
    service = WorkspaceService()
    service.create_workspace(alice(), "Plant")
    before = registry_path.read_bytes()

    with mock.patch.object(os, failing, fail(OSError(errno.ENOSPC, "No space"))):
        with pytest.raises(OSError):
            service.create_workspace(alice(), "Line")
        with pytest.raises(OSError):
            service.create_workspace(User(username="bob"), "Cell")

    assert registry_path.read_bytes() == before
    assert leftovers(registry_path.parent) == []
    assert [ws.name for ws in service.list_workspaces(alice())] == ["Plant"]
    assert service.get_current_workspace(alice()).name == "Plant"
    assert service.list_workspaces(User(username="bob")) == []
    assert WorkspaceService().workspaces == service.workspaces


def test_registry_file_format_is_unchanged(registry_path):
    service = WorkspaceService()
    service.create_workspace(alice(), "Plant")
    assert registry_path.read_text() == json.dumps(service.workspaces, indent=4)


def test_a_mounted_file_is_not_written_in_place(tmp_path):
    """A single file mounted into a container cannot be renamed over
    (EBUSY): the write fails and the file is unchanged."""
    path = tmp_path / "vault.properties"
    path.write_text("old=kept\n")
    vault = FsVault(str(path))
    busy = fail(OSError(errno.EBUSY, "Device or resource busy"))
    with mock.patch.object(os, "replace", busy):
        with pytest.raises(OSError):
            vault.storeSecret("conn/pass", "secret")
    assert path.read_text() == "old=kept\n"
    assert vault.listSecretPaths() == ["old"]
    assert leftovers(tmp_path) == []


def fail_on_folders(error_number):
    """``os.fsync`` that fails for folders only (after the rename)."""
    real_fsync = os.fsync

    def fsync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(error_number, os.strerror(error_number))
        return real_fsync(fd)

    return fsync


@posix_only
@pytest.mark.parametrize("error_number", [errno.EIO, errno.EROFS])
def test_a_failed_folder_sync_is_reported_and_kept_in_memory(
    tmp_path, registry_path, error_number
):
    """After the rename the file holds the new content; a folder sync that
    fails with a storage error is reported, and memory keeps the change."""
    vault_path = tmp_path / "vault.properties"
    vault = FsVault(str(vault_path))
    service = WorkspaceService()
    with mock.patch.object(os, "fsync", fail_on_folders(error_number)):
        with pytest.raises(private_file.NotDurableError):
            vault.storeSecret("conn/pass", "new")
        with pytest.raises(private_file.NotDurableError):
            service.create_workspace(alice(), "Plant")
    assert vault.resolveSecret("conn/pass") == "new"
    assert FsVault(str(vault_path)).resolveSecret("conn/pass") == "new"
    assert service.get_current_workspace(alice()).name == "Plant"
    assert WorkspaceService().workspaces == service.workspaces


@posix_only
@pytest.mark.parametrize("failing", ["open", "close"])
def test_a_folder_that_cannot_be_opened_or_closed_is_reported(tmp_path, failing):
    """Opening or closing the folder for its sync fails (for example out of
    descriptors): reported after the rename, never taken as success."""
    path = tmp_path / "vault.properties"
    vault = FsVault(str(path))
    real = getattr(os, failing)
    folder = str(tmp_path)

    def on_folder_only(target, *args, **kwargs):
        is_folder = (
            target == folder
            if failing == "open"
            else stat.S_ISDIR(os.fstat(target).st_mode)
        )
        if is_folder:
            if failing == "close":
                real(target)
            raise OSError(errno.EMFILE, "Too many open files")
        return real(target, *args, **kwargs)

    with mock.patch.object(os, failing, on_folder_only):
        with pytest.raises(private_file.NotDurableError):
            vault.storeSecret("conn/pass", "new")
    assert vault.resolveSecret("conn/pass") == "new"
    assert FsVault(str(path)).resolveSecret("conn/pass") == "new"


@posix_only
def test_an_interrupted_folder_sync_closes_the_folder(tmp_path):
    path = tmp_path / "vault.properties"
    vault = FsVault(str(path))
    real_fsync, real_close = os.fsync, os.close
    closed = []

    def fsync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise KeyboardInterrupt
        return real_fsync(fd)

    def close(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            closed.append(fd)
        return real_close(fd)

    with mock.patch.object(os, "fsync", fsync), mock.patch.object(os, "close", close):
        with pytest.raises(KeyboardInterrupt):
            vault.storeSecret("conn/pass", "new")
    assert len(closed) == 1


@posix_only
def test_a_storage_error_of_fchown_is_not_a_permission_error(tmp_path):
    path = tmp_path / "vault.properties"
    vault = FsVault(str(path))
    vault.storeSecret("old", "kept")
    before = path.read_bytes()
    eio = fail(OSError(errno.EIO, "I/O error"))
    with mock.patch.object(os, "stat", owned_by(path, 1)), mock.patch.object(
        os, "fchown", eio, create=True
    ):
        with pytest.raises(OSError) as raised:
            vault.storeSecret("new", "lost")
    assert not isinstance(raised.value, PermissionError)
    assert raised.value.errno == errno.EIO
    assert path.read_bytes() == before
    assert leftovers(tmp_path) == []


@posix_only
@pytest.mark.parametrize("error_number", [errno.EINVAL, errno.EBADF, errno.ENOTSUP])
def test_an_unsupported_folder_sync_is_skipped(tmp_path, error_number):
    path = tmp_path / "vault.properties"
    with mock.patch.object(os, "fsync", fail_on_folders(error_number)):
        FsVault(str(path)).storeSecret("conn/pass", "new")
    assert FsVault(str(path)).resolveSecret("conn/pass") == "new"


@posix_only
def test_a_long_file_name_still_fits_its_temporary_file(tmp_path):
    """The temporary name does not grow with the file name, so a vault whose
    name is at the file system's limit (255 bytes) can still be written."""
    name = "v" * (255 - len(".properties")) + ".properties"
    path = tmp_path / name
    FsVault(str(path)).storeSecret("conn/pass", "secret")
    assert FsVault(str(path)).resolveSecret("conn/pass") == "secret"
    assert leftovers(tmp_path) == []


def test_without_posix_modes_files_are_still_written(tmp_path, monkeypatch):
    """Windows (Python 3.11, 3.12) has no ``os.fchmod`` or ``os.fchown``."""
    monkeypatch.setattr(private_file, "_POSIX_MODES", False)
    monkeypatch.delattr(os, "fchmod", raising=False)
    monkeypatch.delattr(os, "fchown", raising=False)
    path = tmp_path / "vault.properties"
    FsVault(str(path)).storeSecret("conn/pass", "secret")
    monkeypatch.undo()
    assert FsVault(str(path)).resolveSecret("conn/pass") == "secret"


not_root = pytest.mark.skipif(
    os.name != "posix" or os.geteuid() == 0,
    reason="POSIX only, and root may write anything",
)


@not_root
def test_a_read_only_file_is_not_replaced(tmp_path):
    """As with the old in-place write, a file the backend may not write is
    left alone, even though the folder is writable."""
    path = tmp_path / "vault.properties"
    vault = FsVault(str(path))
    vault.storeSecret("old", "kept")
    before = path.read_bytes()
    os.chmod(path, 0o400)
    with pytest.raises(PermissionError):
        vault.storeSecret("new", "lost")
    assert path.read_bytes() == before
    assert mode_of(path) == 0o400
    assert vault.listSecretPaths() == ["old"]
    assert leftovers(tmp_path) == []


def owned_by(path, uid_offset, gid_offset=None):
    """``os.stat`` that reports *path* as owned by another user and group."""
    real_stat = os.stat
    target = os.path.realpath(path)

    def fake_stat(p, *args, **kwargs):
        result = real_stat(p, *args, **kwargs)
        if os.fspath(p) == target:
            fields = list(result[:10])
            fields[4] += uid_offset  # st_uid
            fields[5] += uid_offset if gid_offset is None else gid_offset
            return os.stat_result(fields)
        return result

    return fake_stat


@not_root
def test_a_file_of_another_user_is_not_taken_over(tmp_path):
    """Replacing the file would make it the backend's: refused instead."""
    path = tmp_path / "vault.properties"
    vault = FsVault(str(path))
    vault.storeSecret("old", "kept")
    before = path.read_bytes()
    with mock.patch.object(os, "stat", owned_by(path, 1)):
        with pytest.raises(PermissionError):
            vault.storeSecret("new", "lost")
    assert path.read_bytes() == before
    assert vault.listSecretPaths() == ["old"]
    assert leftovers(tmp_path) == []


@posix_only
def test_a_file_whose_group_cannot_be_kept_is_not_replaced(tmp_path):
    """The backend owns the file but is not in its group: refused, so the
    file keeps its bytes and group."""
    path = tmp_path / "vault.properties"
    vault = FsVault(str(path))
    vault.storeSecret("old", "kept")
    before = path.read_bytes()
    group = os.stat(path).st_gid

    def refuse(fd, uid, gid):
        raise PermissionError(errno.EPERM, "Operation not permitted")

    with mock.patch.object(os, "stat", owned_by(path, 0, 1)), mock.patch.object(
        os, "fchown", refuse
    ):
        with pytest.raises(PermissionError):
            vault.storeSecret("new", "lost")
    assert path.read_bytes() == before
    assert os.stat(path).st_gid == group
    assert vault.listSecretPaths() == ["old"]
    assert leftovers(tmp_path) == []


@posix_only
def test_a_replaced_file_keeps_its_owner_and_group(tmp_path):
    """A backend running as root writing a file owned by a host user hands
    the new file to that user, as the in-place write did."""
    path = tmp_path / "vault.properties"
    vault = FsVault(str(path))
    expected = (os.stat(path).st_uid + 7, os.stat(path).st_gid + 7)
    chowned = []
    with mock.patch.object(os, "stat", owned_by(path, 7)), mock.patch.object(
        os, "fchown", lambda fd, uid, gid: chowned.append((uid, gid))
    ):
        vault.storeSecret("conn/pass", "secret")
    assert chowned == [expected]


# ---------------------------------------------------- corrupt files


@pytest.mark.parametrize(
    "content",
    [
        b'{"alice": {"Plant": {"name": "Pl',  # torn write
        b"",  # truncated to nothing
        b"[]",
        b'{"alice": []}',
        b'{"alice": {"Plant": 1}}',
        b'{"alice": {"Plant": {}}}',  # no name or uri
        b'{"alice": {"Plant": {"name": "Plant", "uri": ["x"]}}}',
        b"\xff\xfe{}",
    ],
)
def test_a_corrupt_registry_raises_instead_of_resetting(registry_path, content):
    registry_path.write_bytes(content)
    with pytest.raises(WorkspaceRegistryError) as raised:
        WorkspaceService()
    assert str(registry_path) in str(raised.value)
    assert registry_path.read_bytes() == content


def test_an_unreadable_registry_raises(registry_path):
    registry_path.mkdir()  # exists, but cannot be read as a file
    with pytest.raises(WorkspaceRegistryError):
        WorkspaceService()


def test_a_corrupt_vault_file_raises_without_its_content(tmp_path):
    path = tmp_path / "vault.properties"
    content = b"conn/pass=s3cr\xffet\n"
    path.write_bytes(content)
    with pytest.raises(VaultFileError) as raised:
        FsVault(str(path))
    assert "s3cr" not in str(raised.value)
    assert raised.value.__cause__ is None and raised.value.__suppress_context__
    assert path.read_bytes() == content

    path.write_bytes(b"conn/pass=\\uZZZZsecret\n")
    with pytest.raises(VaultFileError) as raised:
        FsVault(str(path))
    assert "secret" not in str(raised.value)


# ---------------------------------------------------- concurrent writes


class SignallingLock:
    """Wraps a lock; tells when the thread *watched* tries to take it."""

    def __init__(self, lock, waiting: threading.Event):
        self._lock = lock
        self._waiting = waiting
        self.watched = None

    def __enter__(self):
        if threading.current_thread() is self.watched:
            self._waiting.set()
        return self._lock.__enter__()

    def __exit__(self, *exc):
        return self._lock.__exit__(*exc)


def run_overlapping(module, owner, first, second):
    """Run *first* in a thread and pause it inside its file write until
    *second*, in another thread, is waiting for *owner*'s lock (or, without
    a lock, has finished); then let both finish.

    Returns whether the handshake happened (False means the test ran without
    overlap and proves nothing)."""
    writing, second_waits, second_done = (threading.Event() for _ in range(3))
    real_write = module.write_private_file
    paused = []

    def pausing_write(path, data):
        if threading.current_thread() is first_thread and not paused:
            paused.append(True)
            writing.set()
            # Wait until the second writer is blocked on the lock, or done.
            for _ in range(500):
                if second_waits.wait(0.01) or second_done.is_set():
                    break
        real_write(path, data)

    def run_second():
        writing.wait(5)
        second()
        second_done.set()

    owner._lock = SignallingLock(owner._lock, second_waits)
    module.write_private_file = pausing_write
    first_thread = threading.Thread(target=first)
    second_thread = threading.Thread(target=run_second)
    owner._lock.watched = second_thread
    try:
        first_thread.start()
        second_thread.start()
        first_thread.join(10)
        second_thread.join(10)
    finally:
        module.write_private_file = real_write
    return writing.is_set() and second_waits.is_set()


def test_concurrent_registry_writes_keep_every_entry(registry_path):
    service = WorkspaceService()
    overlapped = run_overlapping(
        workspace_module,
        service,
        lambda: service.create_workspace(alice(), "Plant"),
        lambda: service.create_workspace(User(username="bob"), "Cell"),
    )
    assert overlapped
    stored = json.loads(registry_path.read_text())
    assert set(stored) == {"alice", "bob"}
    assert WorkspaceService().workspaces == service.workspaces


def test_concurrent_vault_stores_keep_every_secret(tmp_path):
    path = tmp_path / "vault.properties"
    vault = FsVault(str(path))
    overlapped = run_overlapping(
        vault_module,
        vault,
        lambda: vault.storeSecret("first", "1"),
        lambda: vault.storeSecret("second", "2"),
    )
    assert overlapped
    assert sorted(FsVault(str(path)).listSecretPaths()) == ["first", "second"]


def test_many_concurrent_registry_writes(registry_path):
    service = WorkspaceService()
    users = [User(username=f"user{i}") for i in range(20)]
    threads = [
        threading.Thread(target=service.create_workspace, args=(user, "Plant"))
        for user in users
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    stored = json.loads(registry_path.read_text())
    assert set(stored) == {user.username for user in users}
    assert leftovers(registry_path.parent) == []


@posix_only
def test_private_file_helper_creates_owner_only_files(tmp_path):
    path = tmp_path / "new.json"
    private_file.write_private_file(str(path), b"{}")
    assert mode_of(path) == 0o600
    assert private_file.read_private_file(str(path)) == b"{}"
