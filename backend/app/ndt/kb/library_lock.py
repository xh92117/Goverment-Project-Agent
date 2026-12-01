"""Serialize local library writers on the single-Gateway deployment."""
from functools import wraps
from contextlib import contextmanager
from threading import RLock

from deerflow.knowledge.generations import GenerationConflict

# ponytail: the existing deployment has one Gateway process. Multiple workers
# must replace this with an interprocess lock before sharing a library root.
_locks: dict[tuple[str, bool], RLock] = {}
_guard = RLock()
_readers: dict[str, int] = {}


def lock_for(root, *, build=False):
    with _guard:
        return _locks.setdefault((str(root.resolve()), build), RLock())


def require_no_readers(root):
    """Called under the writer lock before any physical deletion starts."""
    if _readers.get(str(root.resolve()), 0):
        raise GenerationConflict("知识库正在读取或解析资料，请稍后重试删除")


def require_available(library):
    with library.store.connect(readonly=True) as db:
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE name='library_deletions'").fetchone()
        if exists and db.execute("SELECT 1 FROM library_deletions WHERE state!='complete'").fetchone():
            raise GenerationConflict("资料清理尚未完成，请重试原删除操作")


@contextmanager
def reading(library):
    # A request pins files against deletion, without holding the writer lock
    # during provider I/O. Policies are deliberately not cached by this lease.
    root = str(library.root.resolve())
    with lock_for(library.root):
        require_available(library)
        _readers[root] = _readers.get(root, 0) + 1
    try:
        yield
    finally:
        with lock_for(library.root):
            _readers[root] -= 1
            if not _readers[root]:
                del _readers[root]


def library_reader(method):
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        with reading(getattr(self, "library", self)):
            return method(self, *args, **kwargs)
    return wrapped


def library_builder(method):
    """Serialize builds while allowing status/evidence reads during model I/O."""
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        with lock_for(self.root, build=True), reading(self):
            return method(self, *args, **kwargs)
    return wrapped


def library_writer(method):
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        library = getattr(self, "library", self)
        with lock_for(library.root):
            require_available(library)
            return method(self, *args, **kwargs)
    return wrapped
