import copy
import hashlib
import json
import os
import threading

from pydantic import ValidationError

from sindit.util.log import logger
from sindit.util.private_file import (
    NotDurableError,
    read_private_file,
    write_private_file,
)

from sindit.authentication.models import User, Workspace
from sindit.util.environment_and_configuration import get_environment_variable

from sindit.knowledge_graph.graph_model import (
    KG_NS,
)


class WorkspaceRegistryError(RuntimeError):
    """The workspace registry file exists but cannot be read or is not a
    registry.

    Raised at startup instead of starting with an empty registry, whose next
    save would drop every user's workspaces (BE-28)."""

    def __init__(self, path: str, reason: str):
        super().__init__(
            f"The workspace registry {path} cannot be used ({reason}). It was "
            "left unchanged: repair it or restore it from a backup, then "
            "restart."
        )
        self.path = path


class UsernameCollisionError(Exception):
    """The username maps to the workspace graph name of another account, which
    owns it (BE-13, decision 5). The message names neither account."""

    def __init__(self):
        super().__init__(
            "This account's username maps to the same workspace graph name as "
            "another account's (letters, digits and '-' are kept, every other "
            "character becomes '-'), so it cannot use SINDIT. Ask an "
            "administrator to give this account a different username."
        )


def graph_name(username: str) -> str:
    """The part of *username*'s workspace graph URIs that names the user: every
    character other than a letter, a digit or ``-`` becomes ``-``.

    Distinct usernames can give the same name ("a.b" and "a_b" give "a-b"):
    the name belongs to the account that used it first, and the others are
    refused (:class:`UsernameCollisionError`)."""
    return "".join(c if c.isalnum() or c == "-" else "-" for c in username)


def account_ref(username: str) -> str:
    """A short reference to *username* for the log, which may be shared: the
    first 12 hex digits of its SHA-256 (README: 'Usernames and workspace
    graphs')."""
    return hashlib.sha256(username.encode("utf-8")).hexdigest()[:12]


def _stored_graph_name(uri: str) -> str | None:
    """The user part of a stored workspace graph URI (``<KG_NS><name>/<ws>``),
    or None for a URI of another form."""
    prefix = str(KG_NS)
    if not uri.startswith(prefix) or "/" not in uri[len(prefix) :]:
        return None
    return uri[len(prefix) :].split("/", 1)[0]


def graph_name_owners(workspaces: dict) -> dict[str, str]:
    """Which account owns each graph name of the registry *workspaces*.

    An account owns its own graph name and the user part of each of its
    workspace URIs. The registry keeps accounts in the order they first got a
    workspace, so when two accounts claim the same name (a registry written
    before BE-13 was fixed) the earlier one owns it."""
    owners: dict[str, str] = {}
    for username, user_workspaces in workspaces.items():
        owners.setdefault(graph_name(username), username)
        for ws in user_workspaces.values():
            name = _stored_graph_name(str(ws.get("uri", "")))
            if name is not None:
                owners.setdefault(name, username)
    return owners


def _load_registry(path: str) -> dict:
    """Read the registry: ``{username: {workspace name: workspace}}``."""
    try:
        content = read_private_file(path)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise WorkspaceRegistryError(path, type(exc).__name__) from exc
    try:
        workspaces = json.loads(content.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise WorkspaceRegistryError(path, "not UTF-8 text") from exc
    except json.JSONDecodeError as exc:
        raise WorkspaceRegistryError(path, f"invalid JSON: {exc}") from exc
    shape = "not an object of users, each an object of workspaces"
    if not isinstance(workspaces, dict):
        raise WorkspaceRegistryError(path, shape)
    for user_workspaces in workspaces.values():
        if not isinstance(user_workspaces, dict):
            raise WorkspaceRegistryError(path, shape)
        for ws in user_workspaces.values():
            if not isinstance(ws, dict):
                raise WorkspaceRegistryError(path, shape)
            try:
                Workspace(**ws)
            except ValidationError:
                # Neither the user nor the record is named: only the path.
                raise WorkspaceRegistryError(
                    path, "a workspace record lacks a valid name, uri or is_default"
                ) from None
    return workspaces


class WorkspaceService:
    """Each user's workspaces and which one is current, kept in a JSON file
    (``WORKSPACE_PATH``).

    The file is replaced atomically on every change and is readable by its
    owner only (mode 0600); a wider mode is tightened when it is loaded. A
    file that cannot be read or parsed raises :class:`WorkspaceRegistryError`
    instead of being treated as empty. Changes are serialised by a lock, and a
    change that cannot be saved is not kept in memory either.

    A workspace graph URI holds the username in the form :func:`graph_name`
    gives, which distinct usernames can share. The account that first got a
    workspace owns that name; every other account that maps to it is refused
    with :class:`UsernameCollisionError` (BE-13, decision 5), checked and
    claimed under the same lock, so of two concurrent first requests only one
    gets the name. Existing graphs keep their names.
    """

    def __init__(self):
        _workspace_path = get_environment_variable(
            "WORKSPACE_PATH",
            optional=True,
            default="environment_and_configuration/workspace.json",
        )
        _base = os.path.dirname(os.path.dirname(__file__))
        self.WORKSPACE_PATH = (
            _workspace_path
            if os.path.isabs(_workspace_path)
            else os.path.join(_base, _workspace_path)
        )
        self._lock = threading.RLock()
        # Graph name owners, computed for the registry dict they belong to.
        self._owners: dict[str, str] = {}
        self._owners_of: dict | None = None
        # Refused accounts already logged, so that each is logged once.
        self._refusals_logged: set[str] = set()

        try:
            self.workspaces = _load_registry(self.WORKSPACE_PATH)
        except FileNotFoundError:
            logger.warning(
                "Workspace file %s does not exist, creating empty file",
                self.WORKSPACE_PATH,
            )
            write_private_file(self.WORKSPACE_PATH, b"{}")
            self.workspaces = {}
        self._report_stored_collisions()

    def _graph_name_owners(self) -> dict[str, str]:
        """The owners of the current registry's graph names. Every change
        replaces ``self.workspaces`` with a new dict, so they are computed
        again only after a change. Call with the lock held."""
        if self._owners_of is not self.workspaces:
            self._owners = graph_name_owners(self.workspaces)
            self._owners_of = self.workspaces
        return self._owners

    def _report_stored_collisions(self) -> None:
        """Log the accounts of the loaded registry that share a graph name with
        an earlier account (stored before BE-13 was fixed): they are refused
        from now on. Logged by reference, not by username."""
        owners = self._graph_name_owners()
        refused = [
            username
            for username in self.workspaces
            if owners[graph_name(username)] != username
        ]
        if refused:
            logger.warning(
                "%d account(s) in the workspace registry %s have a username that "
                "maps to the workspace graph name of an earlier account and are "
                "refused (account refs: %s). Their workspaces stay in the file "
                "and their graphs are unchanged (README: 'Usernames and "
                "workspace graphs')",
                len(refused),
                self.WORKSPACE_PATH,
                ", ".join(account_ref(username) for username in refused),
            )
            self._refusals_logged.update(refused)

    def _check_graph_name(self, username: str) -> None:
        """Raise :class:`UsernameCollisionError` if *username*'s graph name
        belongs to another account. Call with the lock held."""
        owner = self._graph_name_owners().get(graph_name(username))
        if owner is None or owner == username:
            return
        if username not in self._refusals_logged:
            self._refusals_logged.add(username)
            logger.warning(
                "Refused account ref %s: its username maps to the workspace "
                "graph name of another account (BE-13)",
                account_ref(username),
            )
        raise UsernameCollisionError()

    def create_workspace(self, user: User, workspace_name: str) -> Workspace:
        """Make *workspace_name* the user's current workspace, creating it if
        needed. Raises :class:`UsernameCollisionError` if the user's graph
        name belongs to another account."""
        with self._lock:
            self._check_graph_name(user.username)
            workspaces = copy.deepcopy(self.workspaces)
            if user.username not in workspaces:
                workspaces[user.username] = {}

            # If workspace is a uri, extract the local part as workspace_name
            if workspace_name.startswith("http://") or workspace_name.startswith(
                "https://"
            ):
                # Split by both # and / and get the last non-empty part
                parts = workspace_name.replace("#", "/").split("/")
                workspace_name = next(
                    (part for part in reversed(parts) if part), workspace_name
                )

            # Replace any special characters in workspacename and username with -
            workspace_name = "".join(
                c if c.isalnum() or c in ("-") else "-" for c in workspace_name
            )
            username = graph_name(user.username)

            # Set the new workspace as default, unset other workspaces as default
            for ws in workspaces[user.username].values():
                ws["is_default"] = False

            # Check if workspace with same name exists for user
            if workspace_name in workspaces[user.username]:
                new_workspace = Workspace(**workspaces[user.username][workspace_name])
                new_workspace.is_default = True
            else:
                new_workspace = Workspace(
                    name=workspace_name,
                    uri=f"{KG_NS}{username}/{workspace_name}",
                    is_default=True,
                )

            workspaces[user.username][workspace_name] = new_workspace.model_dump()
            self._save_workspaces(workspaces)
            return new_workspace

    def _save_workspaces(self, workspaces: dict) -> None:
        """Write *workspaces* to the file atomically, owner-only, then make it
        the registry in memory. If the write fails, neither changes (BE-28).
        Call with the lock held."""
        content = json.dumps(workspaces, indent=4).encode("utf-8")
        try:
            write_private_file(self.WORKSPACE_PATH, content)
        except NotDurableError:
            # The file has the new content, maybe not yet flushed to disk.
            self.workspaces = workspaces
            raise
        self.workspaces = workspaces

    def get_current_workspace(self, user: User) -> Workspace:
        """The user's current workspace; a new user gets ``DefaultWorkspace``.
        Raises :class:`UsernameCollisionError` if the user's graph name
        belongs to another account."""
        with self._lock:
            self._check_graph_name(user.username)
            if user.username in self.workspaces:
                workspace_dict = self.workspaces[user.username]
                # Query for the default workspace, otherwise return the first one
                if workspace_dict:
                    for ws_name, ws_data in workspace_dict.items():
                        if ws_data.get("is_default", False):
                            return Workspace(**ws_data)
                    # Return first workspace if no default found
                    workspaces = copy.deepcopy(self.workspaces)
                    first_workspace = next(iter(workspaces[user.username].values()))
                    first_workspace["is_default"] = True
                    self._save_workspaces(workspaces)
                    return Workspace(**first_workspace)

            # Otherwise return a default workspace
            return self.create_workspace(user, "DefaultWorkspace")

    def list_workspaces(self, user: User) -> list[Workspace]:
        with self._lock:
            self._check_graph_name(user.username)
            if user.username in self.workspaces:
                return [
                    Workspace(**ws) for ws in self.workspaces[user.username].values()
                ]
            return []
