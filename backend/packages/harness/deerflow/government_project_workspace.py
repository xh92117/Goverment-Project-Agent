"""Deprecated import aliases; application code uses deerflow.workspace_paths."""

from deerflow.workspace_paths import (
    DB_PATH_ENV as DB_PATH_ENV,
)
from deerflow.workspace_paths import (
    HOST_BASE_DIR_ENV as HOST_BASE_DIR_ENV,
)
from deerflow.workspace_paths import (
    KNOWLEDGE_ROOT_ENV as KNOWLEDGE_ROOT_ENV,
)
from deerflow.workspace_paths import (
    RUNTIME_HOME_ENV as RUNTIME_HOME_ENV,
)
from deerflow.workspace_paths import (
    WorkspacePaths as GovernmentProjectPaths,
)
from deerflow.workspace_paths import (
    drafts_root as government_project_drafts_root,
)
from deerflow.workspace_paths import (
    knowledge_root as government_project_knowledge_root,
)
from deerflow.workspace_paths import (
    logs_root as government_project_logs_root,
)
from deerflow.workspace_paths import (
    ndt_agent_home as gp_agent_home,
)
from deerflow.workspace_paths import (
    projects_root as government_project_projects_root,
)
from deerflow.workspace_paths import (
    repo_root as repo_root,
)
from deerflow.workspace_paths import (
    resolve_workspace_paths as resolve_government_project_paths,
)
from deerflow.workspace_paths import (
    workspace_root as government_project_workspace_root,
)

# Read compatibility for integrations that still supply the previous keys.
GP_AGENT_HOME_ENV = "GP_AGENT_HOME"
WORKSPACE_ROOT_ENV = "GOVERNMENT_PROJECT_WORKSPACE_ROOT"
DRAFTS_ROOT_ENV = "GOVERNMENT_PROJECT_DRAFTS_ROOT"
PROJECTS_ROOT_ENV = "GOVERNMENT_PROJECT_PROJECTS_ROOT"
LOG_ROOT_ENV = "GOVERNMENT_PROJECT_LOG_ROOT"

__all__ = [
    "DB_PATH_ENV",
    "HOST_BASE_DIR_ENV",
    "KNOWLEDGE_ROOT_ENV",
    "RUNTIME_HOME_ENV",
    "GovernmentProjectPaths",
    "government_project_drafts_root",
    "government_project_knowledge_root",
    "government_project_logs_root",
    "gp_agent_home",
    "government_project_projects_root",
    "repo_root",
    "resolve_government_project_paths",
    "government_project_workspace_root",
    "GP_AGENT_HOME_ENV",
    "WORKSPACE_ROOT_ENV",
    "DRAFTS_ROOT_ENV",
    "PROJECTS_ROOT_ENV",
    "LOG_ROOT_ENV",
]
