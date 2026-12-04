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


def test_new_vault_files_are_owner_only(tmp_path):
    path = tmp_path / "vault.properties"
    vault = FsVault(str(path))
    assert mode_of(path) == 0o600
    vault.storeSecret("conn/pass", "secret")
    assert mode_of(path) == 0o600

    user_vault = FsVaultService(str(path)).get_vault("alice")
    user_vault.storeSecret("conn/pass", "secret")
    assert mode_of(tmp_path / "vault_alice.properties") == 0o600


def test_new_workspace_registry_is_owner_only(registry_path):
    service = WorkspaceService()
    assert registry_path.read_text() == "{}"
    assert mode_of(registry_path) == 0o600
    service.create_workspace(alice(), "Plant")
    assert mode_of(registry_path) == 0o600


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


def test_a_mounted_file_is_written_in_place(tmp_path):
    """A single file mounted into a container cannot be renamed over
    (EBUSY); it is then overwritten in place rather than not at all."""
    path = tmp_path / "vault.properties"
    path.write_text("")
    os.chmod(path, 0o644)
    busy = fail(OSError(errno.EBUSY, "Device or resource busy"))
    with mock.patch.object(os, "replace", busy):
        FsVault(str(path)).storeSecret("conn/pass", "secret")
    assert FsVault(str(path)).resolveSecret("conn/pass") == "secret"
    assert mode_of(path) == 0o600
    assert leftovers(tmp_path) == []


# ---------------------------------------------------- corrupt files


@pytest.mark.parametrize(
    "content",
    [
        b'{"alice": {"Plant": {"name": "Pl',  # torn write
        b"",  # truncated to nothing
        b"[]",
        b'{"alice": []}',
        b'{"alice": {"Plant": 1}}',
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


def test_private_file_helper_creates_owner_only_files(tmp_path):
    path = tmp_path / "new.json"
    private_file.write_private_file(str(path), b"{}")
    assert mode_of(path) == 0o600
    assert private_file.read_private_file(str(path)) == b"{}"
