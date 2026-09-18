"""Runtime path resolution for standalone harness usage."""

import os
from pathlib import Path, PureWindowsPath

AGENT_BASE_HOME_ENV = "AGENT_BASE_HOME"
AGENT_BASE_PROJECT_ROOT_ENV = "AGENT_BASE_PROJECT_ROOT"
LEGACY_HOME_ENV = "DEER_FLOW_HOME"
LEGACY_PROJECT_ROOT_ENV = "DEER_FLOW_PROJECT_ROOT"
STATE_DIR_NAME = ".agent-base"
LEGACY_STATE_DIR_NAME = ".deer-flow"


def project_root() -> Path:
    """Return the caller project root for runtime-owned files."""
    if env_root := os.getenv(AGENT_BASE_PROJECT_ROOT_ENV) or os.getenv(LEGACY_PROJECT_ROOT_ENV):
        root = Path(env_root).resolve()
        if not root.exists():
            raise ValueError(f"Project root is set to '{env_root}', but the resolved path '{root}' does not exist.")
        if not root.is_dir():
            raise ValueError(f"Project root is set to '{env_root}', but the resolved path '{root}' is not a directory.")
        return root
    cwd = Path.cwd().resolve()
    # App checkouts can be launched from backend/; standalone Harness keeps CWD.
    for candidate in (cwd, *cwd.parents):
        if (candidate / "backend/app").is_dir() and (candidate / "configs/ndt.agent.example.yaml").is_file():
            return candidate
    return cwd


def runtime_home() -> Path:
    """Return the writable Agent Base state directory."""
    if env_home := os.getenv(AGENT_BASE_HOME_ENV) or os.getenv(LEGACY_HOME_ENV):
        return resolve_path(env_home)
    if env_home := os.getenv("NDT_AGENT_HOME"):
        return resolve_path(env_home) / STATE_DIR_NAME
    root = project_root()
    if (root / "backend/app").is_dir() and (root / "configs/ndt.agent.example.yaml").is_file():
        from deerflow.workspace_paths import resolve_workspace_paths

        return resolve_workspace_paths().runtime_home
    home = root / STATE_DIR_NAME
    legacy_home = root / LEGACY_STATE_DIR_NAME
    if legacy_home.exists() and not home.exists():
        return legacy_home
    return home


def resolve_path(value: str | os.PathLike[str], *, base: Path | None = None) -> Path:
    """Expand user-home paths; anchor relative paths at the project root."""
    raw = os.fspath(value)
    if os.name != "nt" and PureWindowsPath(raw).drive:
        raise ValueError("A Windows drive/UNC path cannot be used on this host. Use ~/NDT Agent or an absolute path for this server.")
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = (base or project_root()) / path
    return path.resolve()


def existing_project_file(names: tuple[str, ...]) -> Path | None:
    """Return the first existing named file under the project root."""
    root = project_root()
    for name in names:
        candidate = root / name
        if candidate.is_file():
            return candidate
    return None
