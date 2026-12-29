"""Shared upload management logic.

Pure business logic — no FastAPI/HTTP dependencies.
Both Gateway and Client delegate to these functions.
"""

import errno
import logging
import os
import re
import stat
from contextlib import contextmanager
from pathlib import Path
from tempfile import mkdtemp
from urllib.parse import quote

from deerflow.config.paths import VIRTUAL_PATH_PREFIX, get_paths
from deerflow.filesystem import io_path
from deerflow.runtime.user_context import get_effective_user_id


class PathTraversalError(ValueError):
    """Raised when a path escapes its allowed base directory."""


class UnsafeUploadPathError(ValueError):
    """Raised when an upload destination is not a safe regular file path."""


def _require_upload_owner(file_stat: os.stat_result) -> None:
    if os.name != "nt" and file_stat.st_uid != os.geteuid():
        # chmod/chgrp cannot remove the existing owner's control of the inode.
        raise UnsafeUploadPathError("Upload target must be owned by the service user")


# thread_id must be alphanumeric, hyphens, underscores, or dots only.
_SAFE_THREAD_ID = re.compile(r"^[a-zA-Z0-9._-]+$")


def validate_thread_id(thread_id: str) -> None:
    """Reject thread IDs containing characters unsafe for filesystem paths.

    Raises:
        ValueError: If thread_id is empty or contains unsafe characters.
    """
    if not thread_id or not _SAFE_THREAD_ID.match(thread_id):
        raise ValueError(f"Invalid thread_id: {thread_id!r}")


def get_uploads_dir(thread_id: str) -> Path:
    """Return the uploads directory path for a thread (no side effects)."""
    validate_thread_id(thread_id)
    return get_paths().sandbox_uploads_dir(thread_id, user_id=get_effective_user_id())


def ensure_uploads_dir(thread_id: str) -> Path:
    """Return the uploads directory for a thread, creating it if needed."""
    validate_thread_id(thread_id)
    paths = get_paths()
    return ensure_private_upload_tree(paths.base_dir, paths.thread_dir(thread_id, user_id=get_effective_user_id()))


def ensure_private_upload_tree(base_dir: Path, thread_dir: Path) -> Path:
    """Protect only the upload ancestry inside the configured runtime root.

    Do not traverse or chmod a symlinked component. The explicit runtime root
    is trusted operator input and must not be writable by unrelated users.
    No sibling tree or existing uploaded file is traversed here.
    """
    relative_thread = thread_dir.relative_to(base_dir)
    logical_uploads = thread_dir / "user-data" / "uploads"
    base_dir = io_path(base_dir)
    base_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    base_stat = os.lstat(base_dir)
    if not stat.S_ISDIR(base_stat.st_mode):
        raise UnsafeUploadPathError("Upload runtime root is unsafe")
    if os.name != "nt" and base_stat.st_mode & stat.S_IWOTH:
        raise PermissionError("Upload runtime root must not be world-writable")
    path = base_dir
    components = (*relative_thread.parts, "user-data", "uploads")
    for index, name in enumerate(components):
        path = path / name
        path.mkdir(mode=0o700, exist_ok=True)
        previous = os.lstat(path)
        set_upload_permissions(path, directory=True)
        if (index == len(components) - 1 and os.name != "nt"
                and previous.st_mode & 0o777 == 0o770 and previous.st_gid > 0):
            # Preserve only the exact explicit provider grant, never legacy 777.
            set_upload_permissions(path, group_id=previous.st_gid, directory=True)
    return logical_uploads


def set_upload_permissions(
    path: os.PathLike[str] | str,
    *,
    group_id: int | None = None,
    directory: bool = False,
    writable: bool = True,
) -> None:
    """Apply exact private/shared modes through a checked, non-symlink FD.

    A dedicated POSIX group is the only additional principal allowed on a
    bind-mounted upload. Windows ACLs are not represented by POSIX group bits;
    refuse that deployment rather than silently claiming a shared-group grant.
    """
    if group_id is not None and (type(group_id) is not int or group_id <= 0):
        raise ValueError("sandbox.upload_gid must be a positive integer")
    path = io_path(path)
    if os.name == "nt":
        if group_id is not None:
            raise PermissionError("Shared-group uploads require a POSIX host")
        file_stat = os.lstat(path)
        expected_type = stat.S_ISDIR if directory else stat.S_ISREG
        if not expected_type(file_stat.st_mode) or (not directory and file_stat.st_nlink != 1):
            raise UnsafeUploadPathError("Upload permission target is unsafe")
        os.chmod(path, 0o700 if directory else 0o600)
        return

    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    if directory:
        flags |= os.O_DIRECTORY
    fd = os.open(path, flags)
    try:
        file_stat = os.fstat(fd)
        expected_type = stat.S_ISDIR if directory else stat.S_ISREG
        if not expected_type(file_stat.st_mode) or (not directory and file_stat.st_nlink != 1):
            raise UnsafeUploadPathError("Upload permission target is unsafe")
        _require_upload_owner(file_stat)
        if group_id is not None:
            os.fchown(fd, -1, group_id)
        mode = 0o700 if directory else 0o600
        if group_id is not None:
            mode = 0o770 if directory else (0o660 if writable else 0o640)
        os.fchmod(fd, mode)
    finally:
        os.close(fd)


def normalize_filename(filename: str) -> str:
    """Sanitize a filename by extracting its basename.

    Strips any directory components and rejects traversal patterns.

    Args:
        filename: Raw filename from user input (may contain path components).

    Returns:
        Safe filename (basename only).

    Raises:
        ValueError: If filename is empty or resolves to a traversal pattern.
    """
    if not filename:
        raise ValueError("Filename is empty")
    safe = Path(filename).name
    if not safe or safe in {".", ".."}:
        raise ValueError(f"Filename is unsafe: {filename!r}")
    # Reject backslashes — on Linux Path.name keeps them as literal chars,
    # but they indicate a Windows-style path that should be stripped or rejected.
    if "\\" in safe:
        raise ValueError(f"Filename contains backslash: {filename!r}")
    if len(safe.encode("utf-8")) > 255:
        raise ValueError(f"Filename too long: {len(safe)} chars")
    return safe


def claim_unique_filename(name: str, seen: set[str]) -> str:
    """Generate a unique filename by appending ``_N`` suffix on collision.

    Automatically adds the returned name to *seen* so callers don't need to.

    Args:
        name: Candidate filename.
        seen: Set of filenames already claimed (mutated in place).

    Returns:
        A filename not present in *seen* (already added to *seen*).
    """
    if name not in seen:
        seen.add(name)
        return name
    stem, suffix = Path(name).stem, Path(name).suffix
    counter = 1
    candidate = f"{stem}_{counter}{suffix}"
    while candidate in seen:
        counter += 1
        candidate = f"{stem}_{counter}{suffix}"
    seen.add(candidate)
    return candidate


def validate_path_traversal(path: Path, base: Path) -> None:
    """Verify that *path* is inside *base*.

    Raises:
        PathTraversalError: If a path traversal is detected.
    """
    try:
        io_path(path).resolve().relative_to(io_path(base).resolve())
    except ValueError:
        raise PathTraversalError("Path traversal detected") from None


def open_upload_file_no_symlink(base_dir: Path, filename: str) -> tuple[Path, object]:
    """Open an upload destination for safe streaming writes.

    Upload directories may be mounted into local sandboxes. A sandbox process can
    therefore leave a symlink at a future upload filename. Normal ``Path.write_bytes``
    follows that link and can overwrite files outside the uploads directory with
    gateway privileges. This helper rejects symlink destinations using ``O_NOFOLLOW``
    on POSIX. On Windows (which lacks ``O_NOFOLLOW``), it uses dual ``lstat`` checks
    and ``fstat`` validation after ``open()`` to reduce the TOCTOU window; this does
    not eliminate all races but makes exploitation significantly harder. Path-traversal
    validation prevents escapes from *base_dir* in both cases.
    """
    safe_name = normalize_filename(filename)
    dest = base_dir / safe_name
    physical_dest = io_path(dest)

    try:
        st = os.lstat(physical_dest)
    except FileNotFoundError:
        st = None

    if st is not None and not stat.S_ISREG(st.st_mode):
        raise UnsafeUploadPathError(f"Upload destination is not a regular file: {safe_name}")

    validate_path_traversal(dest, base_dir)

    has_nofollow = hasattr(os, "O_NOFOLLOW")

    if has_nofollow:
        # POSIX: O_NOFOLLOW makes open() fail with ELOOP if dest is a symlink.
        flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW
        if hasattr(os, "O_NONBLOCK"):
            flags |= os.O_NONBLOCK

        try:
            fd = os.open(physical_dest, flags, 0o600)
        except OSError as exc:
            if exc.errno in {errno.ELOOP, errno.EISDIR, errno.ENOTDIR, errno.ENXIO, errno.EAGAIN}:
                raise UnsafeUploadPathError(f"Unsafe upload destination: {safe_name}") from exc
            raise

        try:
            opened_stat = os.fstat(fd)
            if not stat.S_ISREG(opened_stat.st_mode) or opened_stat.st_nlink != 1:
                raise UnsafeUploadPathError(f"Upload destination is not an exclusive regular file: {safe_name}")
            _require_upload_owner(opened_stat)
            if os.name != "nt":
                os.fchmod(fd, 0o600)
            os.ftruncate(fd, 0)
            fh = os.fdopen(fd, "wb")
            fd = -1
        finally:
            if fd >= 0:
                os.close(fd)
        return dest, fh

    # Windows: no O_NOFOLLOW available. Uses a second lstat immediately before open()
    # to narrow the TOCTOU window, then fstat after open() as a further defence.
    # Note: a narrow race window remains between the pre-open lstat and open(); the
    # path-traversal check mitigates escapes from base_dir but cannot prevent an
    # attacker who can atomically replace dest with a symlink after the check.
    if st is not None and st.st_nlink > 1:
        raise UnsafeUploadPathError(f"Upload destination has multiple links: {safe_name}")

    flags = os.O_WRONLY | os.O_CREAT
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY

    try:
        pre_open_st = os.lstat(physical_dest)
    except FileNotFoundError:
        pre_open_st = None

    if pre_open_st is not None and not stat.S_ISREG(pre_open_st.st_mode):
        raise UnsafeUploadPathError(f"Upload destination is not a regular file: {safe_name}")
    if pre_open_st is not None and pre_open_st.st_nlink > 1:
        raise UnsafeUploadPathError(f"Upload destination has multiple links: {safe_name}")

    try:
        fd = os.open(physical_dest, flags, 0o600)
    except OSError as exc:
        if exc.errno in {errno.EISDIR, errno.ENOTDIR, errno.ENXIO, errno.EAGAIN}:
            raise UnsafeUploadPathError(f"Unsafe upload destination: {safe_name}") from exc
        raise

    try:
        opened_stat = os.fstat(fd)
        if not stat.S_ISREG(opened_stat.st_mode) or opened_stat.st_nlink > 1:
            raise UnsafeUploadPathError(f"Upload destination is not an exclusive regular file: {safe_name}")
        _require_upload_owner(opened_stat)
        if os.name != "nt":
            os.fchmod(fd, 0o600)
        os.ftruncate(fd, 0)
        fh = os.fdopen(fd, "wb")
        fd = -1
    finally:
        if fd >= 0:
            os.close(fd)
    return dest, fh


@contextmanager
def atomic_upload_file(base_dir: Path, filename: str):
    """Publish a complete upload in one rename; interrupted writes leave the prior file readable."""
    dest = Path(base_dir) / normalize_filename(filename)
    physical_dest = io_path(dest)
    staging = Path(mkdtemp(prefix=".upload-", dir=io_path(base_dir)))
    staged = staging / "content"
    staging_fd = None
    created = False
    try:
        if os.name == "posix":
            # An explicitly shared uploads directory can be renamed into by the
            # sandbox. Use the private staging directory itself as the rename source.
            staging_fd = os.open(staging, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            directory_stat = os.fstat(staging_fd)
            _require_upload_owner(directory_stat)
            if directory_stat.st_mode & 0o077:
                raise UnsafeUploadPathError("Upload staging directory must be private")
            fd = os.open(staged.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=staging_fd)
            stream = os.fdopen(fd, "wb")
        else:
            _, stream = open_upload_file_no_symlink(staging, staged.name)
        created = True
        with stream:
            yield dest, stream
        try:
            previous = physical_dest.lstat()
        except FileNotFoundError:
            previous = None
        if previous is not None:
            if not stat.S_ISREG(previous.st_mode) or previous.st_nlink != 1:
                raise UnsafeUploadPathError("Upload destination must be an exclusive regular file")
            _require_upload_owner(previous)
        validate_path_traversal(dest, Path(base_dir))
        if staging_fd is None:
            os.replace(staged, physical_dest)
        else:
            os.replace(staged.name, physical_dest, src_dir_fd=staging_fd)
    finally:
        try:
            if created and staging_fd is None:
                staged.unlink(missing_ok=True)
            elif created:
                try:
                    os.unlink(staged.name, dir_fd=staging_fd)
                except FileNotFoundError:
                    pass
            if os.name != "posix" or staging_fd is not None and os.path.samestat(os.fstat(staging_fd), staging.lstat()):
                staging.rmdir()
        except OSError as exc:
            logging.getLogger(__name__).warning("Upload cleanup failed (error_type=%s)", type(exc).__name__)
        finally:
            if staging_fd is not None:
                os.close(staging_fd)


def write_upload_file_no_symlink(base_dir: Path, filename: str, data: bytes) -> Path:
    """Write upload bytes without following a pre-existing destination symlink."""
    with atomic_upload_file(base_dir, filename) as (dest, fh):
        fh.write(data)
    return dest


def list_files_in_dir(directory: Path) -> dict:
    """List files (not directories) in *directory*.

    Args:
        directory: Directory to scan.

    Returns:
        Dict with "files" list (sorted by name) and "count".
        Each file entry has ``size`` as *int* (bytes).  Call
        :func:`enrich_file_listing` to add virtual / artifact URLs.
    """
    logical_directory = directory
    directory = io_path(directory)
    if not directory.is_dir():
        return {"files": [], "count": 0}

    files = []
    with os.scandir(directory) as entries:
        for entry in sorted(entries, key=lambda e: e.name):
            if not entry.is_file(follow_symlinks=False):
                continue
            st = entry.stat(follow_symlinks=False)
            files.append(
                {
                    "filename": entry.name,
                    "size": st.st_size,
                    "path": str(logical_directory / entry.name),
                    "extension": Path(entry.name).suffix,
                    "modified": st.st_mtime,
                }
            )
    return {"files": files, "count": len(files)}


def delete_file_safe(base_dir: Path, filename: str, *, convertible_extensions: set[str] | None = None) -> dict:
    """Delete a file inside *base_dir* after path-traversal validation.

    If *convertible_extensions* is provided and the file's extension matches,
    the companion ``.md`` file is also removed (if it exists).

    Args:
        base_dir: Directory containing the file.
        filename: Name of file to delete.
        convertible_extensions: Lowercase extensions (e.g. ``{".pdf", ".docx"}``)
            whose companion markdown should be cleaned up.

    Returns:
        Dict with success and message.

    Raises:
        FileNotFoundError: If the file does not exist.
        PathTraversalError: If path traversal is detected.
    """
    file_path = (base_dir / filename).resolve()
    validate_path_traversal(file_path, base_dir)

    if not file_path.is_file():
        raise FileNotFoundError(f"File not found: {filename}")

    file_path.unlink()

    # Clean up companion markdown generated during upload conversion.
    if convertible_extensions and file_path.suffix.lower() in convertible_extensions:
        file_path.with_suffix(".md").unlink(missing_ok=True)

    return {"success": True, "message": f"Deleted {filename}"}


def upload_artifact_url(thread_id: str, filename: str) -> str:
    """Build the artifact URL for a file in a thread's uploads directory.

    *filename* is percent-encoded so that spaces, ``#``, ``?`` etc. are safe.
    """
    return f"/api/threads/{thread_id}/artifacts{VIRTUAL_PATH_PREFIX}/uploads/{quote(filename, safe='')}"


def upload_virtual_path(filename: str) -> str:
    """Build the virtual path for a file in the uploads directory."""
    return f"{VIRTUAL_PATH_PREFIX}/uploads/{filename}"


def enrich_file_listing(result: dict, thread_id: str) -> dict:
    """Add virtual paths and artifact URLs on a listing result.

    Mutates *result* in place and returns it for convenience.
    """
    for f in result["files"]:
        filename = f["filename"]
        f["virtual_path"] = upload_virtual_path(filename)
        f["artifact_url"] = upload_artifact_url(thread_id, filename)
    return result
