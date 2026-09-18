"""Portable NDT application paths, with read-only legacy environment aliases."""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from deerflow.config.runtime_paths import resolve_path

NDT_AGENT_HOME_ENV = "NDT_AGENT_HOME"
RUNTIME_HOME_ENV = "AGENT_BASE_HOME"
HOST_BASE_DIR_ENV = "AGENT_BASE_HOST_BASE_DIR"
WORKSPACE_ROOT_ENV = "NDT_WORKSPACE_ROOT"
KNOWLEDGE_ROOT_ENV = "AGENT_BASE_KNOWLEDGE_ROOT"
DRAFTS_ROOT_ENV = "NDT_DRAFTS_ROOT"
PROJECTS_ROOT_ENV = "NDT_PROJECTS_ROOT"
LOG_ROOT_ENV = "NDT_LOG_ROOT"
DB_PATH_ENV = "AGENT_BASE_DB_PATH"

LEGACY_ENV_ALIASES = {
    NDT_AGENT_HOME_ENV: "GP_AGENT_HOME",
    WORKSPACE_ROOT_ENV: "GOVERNMENT_PROJECT_WORKSPACE_ROOT",
    DRAFTS_ROOT_ENV: "GOVERNMENT_PROJECT_DRAFTS_ROOT",
    PROJECTS_ROOT_ENV: "GOVERNMENT_PROJECT_PROJECTS_ROOT",
    LOG_ROOT_ENV: "GOVERNMENT_PROJECT_LOG_ROOT",
    RUNTIME_HOME_ENV: "DEER_FLOW_HOME",
    HOST_BASE_DIR_ENV: "DEER_FLOW_HOST_BASE_DIR",
    KNOWLEDGE_ROOT_ENV: "DEER_FLOW_KNOWLEDGE_ROOT",
    DB_PATH_ENV: "DEER_FLOW_DB_PATH",
}


@cache
def _warn_legacy_path(current: str, legacy: str) -> None:
    logging.getLogger(__name__).warning("%s is deprecated; use %s instead.", legacy, current)


@dataclass(frozen=True)
class WorkspacePaths:
    """Resolved directories for this installation, independent of its account name."""

    ndt_agent_home: Path
    runtime_home: Path
    host_base_dir: Path
    workspace_root: Path
    knowledge_root: Path
    drafts_root: Path
    projects_root: Path
    logs_root: Path
    db_path: Path

    @property
    def gp_agent_home(self) -> Path:
        """Deprecated attribute for external callers of the compatibility module."""
        return self.ndt_agent_home


def repo_root() -> Path:
    return Path(__file__).resolve().parents[4]


def _ensure_outside_code_tree(path: Path, *, purpose: str) -> Path:
    resolved = path.resolve()
    code_root = repo_root().resolve()
    try:
        resolved.relative_to(code_root)
    except ValueError:
        return resolved
    raise ValueError(f"{purpose} must be outside the source-code tree. Got {resolved}; source tree is {code_root}. Set {NDT_AGENT_HOME_ENV} or the related path variable to another external directory.")


def _runtime_path_from_values(
    values: Mapping[str, str],
    env_name: str,
    default: Path,
    *,
    purpose: str,
    allow_inside_source: bool = False,
) -> Path:
    raw = str(values.get(env_name) or "").strip()
    path = resolve_path(Path(raw).expanduser()) if raw else default
    return path.resolve() if allow_inside_source else _ensure_outside_code_tree(path, purpose=purpose)


def resolve_workspace_paths(
    values: Mapping[str, str] | None = None,
    *,
    user_home: Path | None = None,
    allow_runtime_inside_source: bool = True,
) -> WorkspacePaths:
    """Resolve NDT paths from environment-style values.

    ``NDT_AGENT_HOME`` is the friendly top-level override. Individual path
    variables remain available for installations that split data across disks.
    """

    env = dict(os.environ if values is None else values)
    for current, legacy in LEGACY_ENV_ALIASES.items():
        if not str(env.get(current) or "").strip() and str(env.get(legacy) or "").strip():
            if legacy.startswith(("GP_", "GOVERNMENT_PROJECT_")) and env.get("NDT_LEGACY_PATHS_ENABLED", "false").lower() != "true":
                raise ValueError(f"{legacy} requires an explicit migration. Set {current} to the intended NDT path, or opt in with NDT_LEGACY_PATHS_ENABLED=true.")
            env[current] = env[legacy]
            _warn_legacy_path(current, legacy)
    configured_home = str(env.get(NDT_AGENT_HOME_ENV) or "").strip()
    if configured_home:
        ndt_agent_home = _ensure_outside_code_tree(
            resolve_path(configured_home),
            purpose="NDT Agent home",
        )
    else:
        home = user_home or Path.home()
        default_home = home / "NDT Agent"
        ndt_agent_home = _ensure_outside_code_tree(default_home, purpose="NDT Agent home")
    default_runtime = ndt_agent_home / ".agent-base"
    runtime_home = _runtime_path_from_values(
        env,
        RUNTIME_HOME_ENV,
        default_runtime,
        purpose="Agent Base runtime home",
        allow_inside_source=allow_runtime_inside_source,
    )
    host_base_dir = _runtime_path_from_values(
        env,
        HOST_BASE_DIR_ENV,
        runtime_home,
        purpose="Agent Base host runtime home",
        allow_inside_source=allow_runtime_inside_source,
    )
    workspace_root = _runtime_path_from_values(
        env,
        WORKSPACE_ROOT_ENV,
        ndt_agent_home / "workspace",
        purpose="NDT workspace root",
    )
    knowledge_root = _runtime_path_from_values(
        env,
        KNOWLEDGE_ROOT_ENV,
        workspace_root / "knowledge_base",
        purpose="Shared knowledge-base root",
    )
    drafts_root = _runtime_path_from_values(
        env,
        DRAFTS_ROOT_ENV,
        workspace_root / "proposal_drafts",
        purpose="Legacy proposal-drafts root",
    )
    projects_root = _runtime_path_from_values(
        env,
        PROJECTS_ROOT_ENV,
        workspace_root / "projects",
        purpose="Shared projects root",
    )
    logs_root = _runtime_path_from_values(
        env,
        LOG_ROOT_ENV,
        ndt_agent_home / "logs",
        purpose="NDT logs root",
    )
    db_path = _runtime_path_from_values(
        env,
        DB_PATH_ENV,
        runtime_home / "data" / "agent_base.db",
        purpose="Agent Base database path",
        allow_inside_source=allow_runtime_inside_source,
    )
    return WorkspacePaths(
        ndt_agent_home=ndt_agent_home,
        runtime_home=runtime_home,
        host_base_dir=host_base_dir,
        workspace_root=workspace_root,
        knowledge_root=knowledge_root,
        drafts_root=drafts_root,
        projects_root=projects_root,
        logs_root=logs_root,
        db_path=db_path,
    )


def ndt_agent_home() -> Path:
    return resolve_workspace_paths().ndt_agent_home


def workspace_root() -> Path:
    return resolve_workspace_paths().workspace_root


def knowledge_root() -> Path:
    return resolve_workspace_paths().knowledge_root


def drafts_root() -> Path:
    return resolve_workspace_paths().drafts_root


def projects_root() -> Path:
    return resolve_workspace_paths().projects_root


def logs_root() -> Path:
    return resolve_workspace_paths().logs_root
