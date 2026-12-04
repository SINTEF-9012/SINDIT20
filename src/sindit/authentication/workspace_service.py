import copy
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

        try:
            self.workspaces = _load_registry(self.WORKSPACE_PATH)
        except FileNotFoundError:
            logger.warning(
                "Workspace file %s does not exist, creating empty file",
                self.WORKSPACE_PATH,
            )
            write_private_file(self.WORKSPACE_PATH, b"{}")
            self.workspaces = {}

    def create_workspace(self, user: User, workspace_name: str) -> Workspace:
        with self._lock:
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
            username = "".join(
                c if c.isalnum() or c in ("-") else "-" for c in user.username
            )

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
        with self._lock:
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
            if user.username in self.workspaces:
                return [
                    Workspace(**ws) for ws in self.workspaces[user.username].values()
                ]
            return []
