import copy
import json
import os
import threading
from urllib.parse import unquote

from pydantic import ValidationError

from sindit.util.log import account_ref, logger
from sindit.util.runtime_registry import new_workspace as workspace_created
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
    """Another account owns the workspace graph name the username maps to, or
    a graph one of the account's stored workspaces selects (BE-13, decision
    5). The message names neither account."""

    def __init__(self):
        super().__init__(
            "This account's username maps to the same workspace graph name as "
            "another account's (letters, digits and '-' are kept, every other "
            "character becomes '-'), or one of its workspaces uses another "
            "account's graph, so it cannot use SINDIT. Ask an administrator to "
            "give this account a different username."
        )


class WorkspaceExists(Exception):
    """A create-only ``create_workspace`` found the account already using the
    name (B8.2). The message names neither the workspace nor the account."""

    def __init__(self):
        super().__init__("A workspace with this name already exists")


class WorkspaceNotFound(Exception):
    """``delete_workspace`` found no such workspace of the account (deleted
    meanwhile)."""


class DefaultWorkspaceKept(Exception):
    """``delete_workspace`` was asked to delete the account's
    ``DefaultWorkspace``, which is never deleted (decision 49)."""


class WorkspaceGraphShared(Exception):
    """``delete_workspace`` found that the workspace's graph is not one only
    it uses: it is not the graph ``create_workspace`` makes for its name, or
    another stored workspace (of any account) selects it (an older or edited
    registry), so dropping it could remove data another workspace shows."""


# The workspace every account gets first (``get_current_workspace``), as
# ``workspace_key`` reads it: never deleted (decision 49).
DEFAULT_WORKSPACE = "DefaultWorkspace"


def graph_name(username: str) -> str:
    """The part of *username*'s workspace graph URIs that names the user: every
    character other than a letter, a digit or ``-`` becomes ``-``.

    Distinct usernames can give the same name ("a.b" and "a_b" give "a-b"):
    the name belongs to the account that used it first, and the others are
    refused (:class:`UsernameCollisionError`)."""
    return "".join(c if c.isalnum() or c == "-" else "-" for c in username)


def _is_uri(value: str) -> bool:
    return value.startswith("http://") or value.startswith("https://")


def workspace_key(workspace_name: str) -> str:
    """The name a workspace is stored under for *workspace_name*, as
    ``POST /ws/switch`` reads it: the local part of a URI, and every
    character other than a letter, a digit or ``-`` replaced with ``-``."""
    if _is_uri(workspace_name):
        # Split by both # and / and get the last non-empty part
        parts = workspace_name.replace("#", "/").split("/")
        workspace_name = next(
            (part for part in reversed(parts) if part), workspace_name
        )
    return "".join(c if c.isalnum() or c == "-" else "-" for c in workspace_name)


def header_value(value: str) -> str | None:
    """The workspace an ``X-Workspace`` header value names: the value, or, if
    it has a ``%``, its percent-decoded UTF-8 text (browsers can put only
    Latin-1 in a header, so other characters are sent as
    ``encodeURIComponent`` gives them). Workspace names and the URIs SINDIT
    makes never contain ``%``, so a name is looked up only decoded (a
    stored URI is also matched as sent). None for an empty value or one that
    does not decode."""
    if "%" in value:
        try:
            value = unquote(value, errors="strict")
        except UnicodeDecodeError:
            return None
    return value.strip() or None


def effective_graph_uri(uri: str) -> str:
    """The graph a stored workspace URI selects, read as the API reads it:
    stripped, and relative to ``KG_NS`` unless it starts with ``http``
    (``SINDITKGConnector.for_graph``)."""
    uri = uri.strip()
    return uri if uri.startswith("http") else str(KG_NS) + uri


def _uri_claim(uri: str) -> str:
    """What a stored workspace URI claims: the user part (graph name) of a
    graph ``<KG_NS><name>/<workspace>``, or the whole graph URI for any other
    form. Graph names have no spaces, so the two kinds cannot be confused."""
    effective = effective_graph_uri(uri)
    prefix = str(KG_NS)
    rest = effective[len(prefix) :]
    if effective.startswith(prefix) and "/" in rest:
        return rest.split("/", 1)[0]
    return f"graph {effective}"


def _claims(username: str, user_workspaces: dict) -> list[str]:
    """The graph names (and other graphs) an account uses: its own graph name
    and what each of its stored workspace URIs claims."""
    return [graph_name(username)] + [
        _uri_claim(str(ws.get("uri", ""))) for ws in user_workspaces.values()
    ]


def graph_name_owners(workspaces: dict) -> dict[str, str]:
    """Which account owns each claim (:func:`_claims`) of the registry
    *workspaces*.

    The registry keeps accounts in the order they first got a workspace, so
    when two accounts claim the same name (a registry written before BE-13 was
    fixed) the earlier one owns it."""
    owners: dict[str, str] = {}
    for username, user_workspaces in workspaces.items():
        for claim in _claims(username, user_workspaces):
            owners.setdefault(claim, username)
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
        refused = [
            username for username in self.workspaces if self._is_refused(username)
        ]
        if refused:
            logger.warning(
                "%d account(s) in the workspace registry %s share a workspace "
                "graph name or graph with an earlier account and are refused "
                "(account refs: %s). Their workspaces stay in the file "
                "and their graphs are unchanged (docs/api.md: 'Usernames and "
                "workspace graphs')",
                len(refused),
                self.WORKSPACE_PATH,
                ", ".join(account_ref(username) for username in refused),
            )
            self._refusals_logged.update(refused)

    def _is_refused(self, username: str) -> bool:
        """Whether another account owns *username*'s graph name or a graph
        one of its stored workspaces selects. Call with the lock held."""
        owners = self._graph_name_owners()
        claims = _claims(username, self.workspaces.get(username, {}))
        return any(owners.get(claim, username) != username for claim in claims)

    def _check_graph_name(self, username: str) -> None:
        """Raise :class:`UsernameCollisionError` if *username* is refused
        (:meth:`_is_refused`). Call with the lock held."""
        if not self._is_refused(username):
            return
        if username not in self._refusals_logged:
            self._refusals_logged.add(username)
            logger.warning(
                "Refused account ref %s: its workspace graph name or one of its "
                "workspaces' graphs belongs to another account (BE-13)",
                account_ref(username),
            )
        raise UsernameCollisionError()

    def selecting(self):
        """The registry lock, for a caller that binds the workspace it looks
        up (``SINDITKGConnector.for_graph``) in the same step, so it binds
        the workspace it found and not one created after a delete (B10.1).
        Hold it only for in-memory work."""
        return self._lock

    def check_account(self, user: User) -> None:
        """Raise :class:`UsernameCollisionError` if the account is refused
        (another account owns its graph name); reads and creates nothing
        else."""
        with self._lock:
            self._check_graph_name(user.username)

    def create_workspace(
        self, user: User, workspace_name: str, create_only: bool = False
    ) -> Workspace:
        """Make *workspace_name* the user's current workspace, creating it if
        needed. With *create_only*, a name the user already has (as
        :func:`workspace_key` reads it) raises :class:`WorkspaceExists` and
        nothing changes; the check and the creation run under the registry
        lock, so of two such calls for one name only one creates it (B8.2).
        Raises :class:`UsernameCollisionError` if the account is refused
        (another account owns its graph name)."""
        with self._lock:
            self._check_graph_name(user.username)
            workspace_name = workspace_key(workspace_name)
            if create_only and workspace_name in self.workspaces.get(user.username, {}):
                raise WorkspaceExists()
            workspaces = copy.deepcopy(self.workspaces)
            if user.username not in workspaces:
                workspaces[user.username] = {}

            username = graph_name(user.username)

            # Set the new workspace as default, unset other workspaces as default
            for ws in workspaces[user.username].values():
                ws["is_default"] = False

            # Check if workspace with same name exists for user
            created = workspace_name not in workspaces[user.username]
            if not created:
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
            if created:
                # A workspace deleted earlier under this name has its
                # runtimes refused (B10.1): this one is new.
                workspace_created(effective_graph_uri(new_workspace.uri))
            return new_workspace

    def _stored_name(self, username: str, workspace: Workspace) -> str | None:
        """The name *workspace* (one ``find_workspace`` returned) is stored
        under for *username*, or None if it is no longer stored. Call with
        the lock held."""
        for name, ws in self.workspaces.get(username, {}).items():
            if ws.get("name") == workspace.name and str(ws.get("uri")) == str(
                workspace.uri
            ):
                return name
        return None

    def check_deletable(self, user: User, workspace: Workspace) -> str:
        """The name *workspace* is stored under, if ``delete_workspace`` may
        delete it and drop its graph. Raises :class:`WorkspaceNotFound` (no
        longer stored), :class:`DefaultWorkspaceKept` (decision 49) or
        :class:`WorkspaceGraphShared`; :class:`UsernameCollisionError` if the
        account is refused."""
        with self._lock:
            self._check_graph_name(user.username)
            name = self._stored_name(user.username, workspace)
            if name is None:
                raise WorkspaceNotFound()
            if name == workspace_key(DEFAULT_WORKSPACE):
                raise DefaultWorkspaceKept()
            graph = effective_graph_uri(str(workspace.uri))
            others = [
                effective_graph_uri(str(ws.get("uri", "")))
                for username, user_workspaces in self.workspaces.items()
                for other, ws in user_workspaces.items()
                if (username, other) != (user.username, name)
            ]
            if graph != f"{KG_NS}{graph_name(user.username)}/{name}" or (
                graph in others
            ):
                raise WorkspaceGraphShared()
            return name

    def is_stored(self, user: User, workspace: Workspace) -> bool:
        """Whether *workspace* (one ``find_workspace`` returned) is still
        stored for the user."""
        with self._lock:
            return self._stored_name(user.username, workspace) is not None

    def delete_workspace(self, user: User, workspace: Workspace) -> Workspace:
        """Remove *workspace* from the account's registry entry and return
        the account's current workspace afterwards, in one change (B10.1).

        If no workspace of the account is current afterwards (it was the
        current one), ``DefaultWorkspace`` becomes current, created in the
        same change if the account has none (decision 50): the account
        always keeps a workspace, a current one and so its graph name
        (BE-13). Raises as :meth:`check_deletable`. The graph and runtimes
        are the caller's (the route drops and stops them first)."""
        with self._lock:
            name = self.check_deletable(user, workspace)
            workspaces = copy.deepcopy(self.workspaces)
            user_workspaces = workspaces[user.username]
            del user_workspaces[name]
            if not any(ws.get("is_default") for ws in user_workspaces.values()):
                default_name = workspace_key(DEFAULT_WORKSPACE)
                default = user_workspaces.get(default_name)
                created = default is None
                if created:
                    default = Workspace(
                        name=default_name,
                        uri=f"{KG_NS}{graph_name(user.username)}/{default_name}",
                        is_default=True,
                    ).model_dump()
                    user_workspaces[default_name] = default
                default["is_default"] = True
            else:
                created = False
            self._save_workspaces(workspaces)
            if created:
                workspace_created(effective_graph_uri(default["uri"]))
            current = next(
                ws for ws in user_workspaces.values() if ws.get("is_default")
            )
            return Workspace(**current)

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
        Raises :class:`UsernameCollisionError` if the account is refused
        (another account owns its graph name)."""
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

    def find_workspace(self, user: User, workspace: str) -> Workspace | None:
        """The user's stored workspace that *workspace* names, or None.

        *workspace* is one of the user's workspace URIs, as stored or as the
        graph it selects (matched whole, never by its local part, so another
        account's URI never selects one of the user's), or else a workspace
        name, read as ``POST /ws/switch`` reads it (:func:`workspace_key`).
        URIs are matched as sent, then percent-decoded; a name only
        percent-decoded (:func:`header_value`), since names never contain
        ``%``. Creates nothing and leaves the current
        workspace as it is (X-06, decision 12). Raises
        :class:`UsernameCollisionError` if the account is refused."""
        with self._lock:
            self._check_graph_name(user.username)
            user_workspaces = self.workspaces.get(user.username, {})
            value = header_value(workspace)
            # The value as sent first: a stored URI may hold percent escapes.
            for candidate in dict.fromkeys(v for v in (workspace.strip(), value) if v):
                for ws in user_workspaces.values():
                    uri = str(ws.get("uri", "")).strip()
                    if candidate in (uri, effective_graph_uri(uri)):
                        return Workspace(**ws)
            if value is not None and not _is_uri(value):
                stored = user_workspaces.get(workspace_key(value))
                if stored is not None:
                    return Workspace(**stored)
            return None

    def list_workspaces(self, user: User) -> list[Workspace]:
        with self._lock:
            self._check_graph_name(user.username)
            if user.username in self.workspaces:
                return [
                    Workspace(**ws) for ws in self.workspaces[user.username].values()
                ]
            return []

    def stored_workspaces(self) -> list[tuple[str, str]]:
        """``(username, workspace uri)`` of every stored workspace whose
        account is not refused (:class:`UsernameCollisionError`), as stored:
        the backend starts their dataspaces at startup (BE-21)."""
        with self._lock:
            return [
                (username, str(ws["uri"]))
                for username, user_workspaces in self.workspaces.items()
                if not self._is_refused(username)
                for ws in user_workspaces.values()
            ]
