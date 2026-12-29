"""Shared filesystem-backed project metadata storage.

The legacy Project HTTP router and NDT domain services need one owner-scoped
source of truth for project identity.  This module intentionally knows nothing
about either router or NDT-specific metadata.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from fastapi import HTTPException
from pydantic import BaseModel, Field

from deerflow.config.paths import Paths, get_paths
from deerflow.filesystem import io_path
from deerflow.runtime.user_context import strict_user_context_enabled
from deerflow.workspace_paths import workspace_root

PROJECT_META_FILE = ".project.json"
DEFAULT_PROJECT_TYPE = "project"
_PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")


class ProjectResponse(BaseModel):
    project_id: str
    name: str
    type: str
    status: str = "active"
    root_path: str
    created_at: str
    updated_at: str
    metadata: dict[str, object] = Field(default_factory=dict)


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


class ProjectStore:
    """Owner-scoped storage for legacy Project metadata and workspace roots.

    ``owner_id`` is deliberately supplied by the caller rather than inferred
    from request data.  HTTP adapters obtain it from server-authenticated
    context; callers must never forward a client-provided owner value here.
    """

    def __init__(
        self,
        *,
        owner_id: str,
        paths: Paths,
        strict_user_context: bool,
        workspace_root_factory: Callable[[], Path] | None = None,
    ) -> None:
        self._owner_id = str(owner_id)
        self._paths = paths
        self._strict_user_context = strict_user_context
        self._workspace_root_factory = workspace_root_factory

    @property
    def owner_id(self) -> str:
        return self._owner_id

    def projects_root(self) -> Path:
        root = self._paths.user_projects_dir(self._owner_id).resolve()
        io_path(root).mkdir(parents=True, exist_ok=True)
        return root

    @staticmethod
    def validate_project_id(project_id: str) -> str:
        if not _PROJECT_ID_RE.fullmatch(project_id):
            raise HTTPException(status_code=400, detail="Invalid project_id.")
        return project_id

    def project_dir(self, project_id: str) -> Path:
        root = self.projects_root()
        safe_id = self.validate_project_id(project_id)
        path = (root / safe_id).resolve()
        try:
            path.relative_to(root)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid project path.") from exc
        return path

    def project_meta_path(self, project_id: str) -> Path:
        return self.project_dir(project_id) / PROJECT_META_FILE

    @staticmethod
    def _repo_root() -> Path:
        return Path(__file__).resolve().parents[3]

    def default_project_root(self, project_id: str) -> Path:
        return self.project_dir(project_id).resolve()

    def default_workspace_root(self) -> Path:
        if self._strict_user_context:
            root = self._paths.user_projects_dir(self._owner_id).resolve()
        else:
            if self._workspace_root_factory is None:
                raise RuntimeError("workspace_root_factory is required when strict user context is disabled")
            root = self._workspace_root_factory().resolve()
        io_path(root).mkdir(parents=True, exist_ok=True)
        return root

    def ensure_external_project_root(self, path: Path) -> Path:
        resolved = path.expanduser().resolve()
        protected_roots = (self._paths.user_dir(self._owner_id) / "ndt", self._paths.base_dir / "ndt_public")
        for protected in protected_roots:
            protected = protected.resolve()
            if resolved.is_relative_to(protected) or protected.is_relative_to(resolved):
                raise HTTPException(status_code=400, detail="Project directory must not overlap protected NDT storage.")
        if self._strict_user_context:
            user_root = self._paths.user_dir(self._owner_id).resolve()
            if resolved == self._paths.user_projects_dir(self._owner_id).resolve():
                raise HTTPException(status_code=400, detail="Select a project directory, not the shared projects root.")
            try:
                resolved.relative_to(user_root)
            except ValueError as exc:
                raise HTTPException(
                    status_code=400,
                    detail="Project directory must stay inside the current user's storage root.",
                ) from exc
            return resolved
        code_root = self._repo_root().resolve()
        try:
            resolved.relative_to(code_root)
        except ValueError:
            return resolved
        raise HTTPException(
            status_code=400,
            detail="Project directory must be outside the source-code tree.",
        )

    def resolve_project_root_path(
        self,
        value: object,
        project_id: str,
        *,
        use_workspace_default: bool = False,
    ) -> Path:
        if isinstance(value, str) and value.strip():
            path = Path(value.strip())
        elif use_workspace_default:
            path = self.default_workspace_root()
        else:
            path = self.default_project_root(project_id)
        resolved = self.ensure_external_project_root(path)
        physical = io_path(resolved)
        if physical.exists() and not physical.is_dir():
            raise HTTPException(status_code=400, detail="Project directory path is not a directory.")
        return resolved

    @staticmethod
    def ensure_project_dirs(project_dir: Path) -> None:
        for name in ("inputs", "drafts", "outputs", "versions", "files"):
            io_path(project_dir / name).mkdir(parents=True, exist_ok=True)

    def get_owned(self, project_id: str) -> ProjectResponse:
        project_dir = io_path(self.project_dir(project_id))
        meta_path = project_dir / PROJECT_META_FILE
        if not project_dir.exists() or not meta_path.is_file():
            raise HTTPException(status_code=404, detail="Project not found.")

        try:
            raw = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001 - request boundary
            raise HTTPException(status_code=500, detail="Project metadata is not readable.") from exc

        if not isinstance(raw, dict):
            raise HTTPException(status_code=500, detail="Project metadata is invalid.")

        owner_id = raw.get("owner_id")
        if owner_id is not None and str(owner_id) != self._owner_id:
            raise HTTPException(status_code=404, detail="Project not found.")

        # Default roots are relative identities, so copying the complete state root is safe.
        value = raw.get("root_path")
        if raw.get("root_kind") == "default":
            value = None
        elif self._strict_user_context and isinstance(value, str) and Path(value).resolve() == self._paths.user_projects_dir(self._owner_id).resolve():
            # Recover metadata written by the old null-directory update without
            # exposing sibling projects or moving any existing files.
            value = None
        project_root = self.resolve_project_root_path(value, project_id)
        io_path(project_root).mkdir(parents=True, exist_ok=True)
        self.ensure_project_dirs(project_root)

        return ProjectResponse(
            project_id=str(raw.get("project_id") or project_id),
            name=str(raw.get("name") or project_id),
            type=str(raw.get("type") or DEFAULT_PROJECT_TYPE),
            status=str(raw.get("status") or "active"),
            root_path=str(project_root),
            created_at=str(raw.get("created_at") or ""),
            updated_at=str(raw.get("updated_at") or ""),
            metadata=dict(raw.get("metadata") or {}),
        )

    def write_owned(self, project: ProjectResponse, *, owner_id: str | None = None) -> ProjectResponse:
        project_dir = io_path(self.project_dir(project.project_id))
        project_dir.mkdir(parents=True, exist_ok=True)
        project_root = self.resolve_project_root_path(project.root_path, project.project_id)
        io_path(project_root).mkdir(parents=True, exist_ok=True)
        self.ensure_project_dirs(project_root)
        data = project.model_dump()
        data["root_path"] = str(project_root)
        if project_root == self.default_project_root(project.project_id):
            data["root_kind"] = "default"
        if owner_id:
            data["owner_id"] = owner_id

        meta_path = project_dir / PROJECT_META_FILE
        temporary_path = meta_path.with_name(f".p.{uuid4().hex[:6]}.tmp")
        try:
            with temporary_path.open("w", encoding="utf-8") as handle:
                handle.write(json.dumps(data, ensure_ascii=False, indent=2))
                handle.flush()
                os.fsync(handle.fileno())
            temporary_path.replace(meta_path)
        except Exception:
            temporary_path.unlink(missing_ok=True)
            raise
        return self.get_owned(project.project_id)

    def list_owned(self) -> list[ProjectResponse]:
        projects: list[ProjectResponse] = []
        for candidate in io_path(self.projects_root()).iterdir():
            if not candidate.is_dir():
                continue
            meta_path = candidate / PROJECT_META_FILE
            if not meta_path.is_file():
                continue
            try:
                raw = json.loads(meta_path.read_text(encoding="utf-8"))
            except Exception:
                continue
            if raw.get("owner_id") not in (None, self._owner_id):
                continue
            try:
                projects.append(self.get_owned(candidate.name))
            except HTTPException:
                continue
        projects.sort(key=lambda item: item.updated_at or item.created_at, reverse=True)
        return projects

    def create_owned(
        self,
        *,
        name: str,
        project_id: str | None = None,
        project_type: str = DEFAULT_PROJECT_TYPE,
        root_path: str | None = None,
        metadata: dict[str, object] | None = None,
    ) -> ProjectResponse:
        resolved_project_id = self.validate_project_id(project_id or uuid4().hex)
        project_dir = self.project_dir(resolved_project_id)
        if io_path(project_dir / PROJECT_META_FILE).exists():
            raise HTTPException(status_code=409, detail="Project already exists.")

        normalized_name = name.strip()
        if not normalized_name:
            raise HTTPException(status_code=400, detail="Project name is required.")
        timestamp = now_iso()
        project_root = self.resolve_project_root_path(root_path, resolved_project_id) if root_path else project_dir
        project = ProjectResponse(
            project_id=resolved_project_id,
            name=normalized_name,
            type=project_type.strip() or DEFAULT_PROJECT_TYPE,
            status="active",
            root_path=str(project_root),
            created_at=timestamp,
            updated_at=timestamp,
            metadata=metadata or {},
        )
        return self.write_owned(project, owner_id=self._owner_id)

    def patch_legacy_owned(
        self,
        project_id: str,
        *,
        name: str | None = None,
        status: str | None = None,
        metadata: dict[str, object] | None = None,
    ) -> ProjectResponse:
        project = self.get_owned(project_id)
        merged_metadata = dict(project.metadata)
        if metadata:
            merged_metadata.update(metadata)
        updated = ProjectResponse(
            **{
                **project.model_dump(),
                "name": name.strip() if isinstance(name, str) and name.strip() else project.name,
                "status": status.strip() if isinstance(status, str) and status.strip() else project.status,
                "metadata": merged_metadata,
                "updated_at": now_iso(),
            }
        )
        return self.write_owned(updated, owner_id=self._owner_id)


def make_project_store(owner_id: str) -> ProjectStore:
    """Construct a store from application runtime dependencies.

    Adapters still pass an explicit authenticated owner.  Keeping this factory
    here lets a future NDT router reuse the store without importing the legacy
    Project router, while tests may instantiate :class:`ProjectStore` with
    controlled dependencies directly.
    """
    strict_context = strict_user_context_enabled()
    return ProjectStore(
        owner_id=str(owner_id),
        paths=get_paths(),
        strict_user_context=strict_context,
        workspace_root_factory=None if strict_context else workspace_root,
    )
