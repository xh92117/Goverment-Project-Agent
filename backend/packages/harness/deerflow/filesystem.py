"""Platform spelling for physical file I/O; never an authorization decision."""

import os
from pathlib import Path


def io_path(path: str | os.PathLike[str]) -> Path:
    """Allow Windows long paths without following links or changing caller identity.

    Keep logical paths in receipts/locks/URLs. Apply this only at filesystem I/O;
    callers still enforce traversal, symlink, hard-link, ownership and version
    checks. abspath normalizes the lexical path, but does not resolve symlinks.
    """
    if os.name != "nt":
        return Path(path)
    value = os.fspath(path)
    if value.startswith("\\\\?\\"):
        return Path(value)
    value = os.path.abspath(value)
    return Path("\\\\?\\UNC\\" + value[2:] if value.startswith("\\\\") else "\\\\?\\" + value)
