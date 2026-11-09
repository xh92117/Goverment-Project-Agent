"""Offline latent semantic vectors for the authorized published corpus."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import unicodedata
from collections import Counter
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from itertools import batched, chain
from pathlib import Path
from tempfile import TemporaryDirectory

from app.ndt.kb.corpus_import import SHA256, _filesystem_path, _sync_directory, open_database

_SIDECAR = "semantic.sqlite3"
_PIN = "semantic.sha256"
_ALGORITHM = "ndt-corpus-lsa-v1"
_MAX_TERMS = 1536
_MAX_VECTORS = 30_000
_MAX_DIMENSIONS = 64
_TOKEN = re.compile(r"[\u3400-\u9fff]+|[a-z0-9]+")
_CONTEXT_TERM_CAPS = (768, 1024, 4096, 1024)
_CONTEXT_WEIGHT = 0.55


@dataclass(frozen=True)
class _VectorProfile:
    sidecar: str
    pin: str
    algorithm: str
    max_terms: int
    max_dimensions: int


_PROFILES = {
    "legacy": _VectorProfile(_SIDECAR, _PIN, _ALGORITHM, _MAX_TERMS, _MAX_DIMENSIONS),
    "contextual": _VectorProfile("semantic-context.sqlite3", "semantic-context.sha256",
                                 "ndt-corpus-context-lsa-v1", sum(_CONTEXT_TERM_CAPS), 128),
}


def _profile_settings(profile: str) -> _VectorProfile:
    if profile not in _PROFILES:
        raise ValueError("标准规程语义索引模式无效")
    return _PROFILES[profile]


def _terms(text: str):
    for token in _TOKEN.findall(unicodedata.normalize("NFKC", text).lower()):
        if "\u3400" <= token[0] <= "\u9fff" and len(token) > 1:
            yield from (token[i:i + 2] for i in range(len(token) - 1))
        else:
            yield token


def _weight(target, text: str, vocabulary: dict[str, int], idf) -> None:
    for term, count in Counter(_terms(text)).items():
        index = vocabulary.get(term)
        if index is not None:
            target[index] = math.log1p(count) * idf[index]


def _unit_rows(matrix, np):
    norms = np.sqrt(np.einsum("ij,ij->i", matrix, matrix))
    matrix /= np.where(norms > 0, norms, 1)[:, None]
    return matrix


def _projection(matrix, np, *, max_dimensions: int = _MAX_DIMENSIONS, oversampling: int = 12):
    dimensions = min(max_dimensions, max(1, min(matrix.shape) - 1))
    width = min(dimensions + oversampling, *matrix.shape)
    if width < min(matrix.shape):
        # Bounded, deterministic randomized range finder for the small SVD.
        probe = np.random.default_rng(0).standard_normal((matrix.shape[1], width), dtype=np.float32)
        span, _ = np.linalg.qr(matrix @ probe, mode="reduced")
        matrix = span.T @ matrix
    _, _, axes = np.linalg.svd(matrix, full_matrices=False)
    return axes[:dimensions].T


def _training_rows(db, standard_ids: list[str]):
    return db.execute("""
        SELECT row_id,standard_id,record_key,variant,text FROM records WHERE dataset_id='published' AND kind='clause'
        AND standard_id IN (SELECT value FROM json_each(?)) ORDER BY row_id
    """, (json.dumps(standard_ids),))


def _stable_rows(db, standard_ids: list[str]) -> dict:
    rows = {}
    for row_id, standard_id, record_key, variant, text in _training_rows(db, standard_ids):
        key = standard_id, record_key, variant
        if key in rows:
            raise ValueError("授权条款身份重复")
        rows[key] = row_id, hashlib.sha256(text.encode("utf-8")).digest()
        if len(rows) > _MAX_VECTORS:
            raise ValueError("已授权条款超过本地语义构建上限")
    return rows


def _write_index(path, digest, access, terms, idf, basis, vectors, *, algorithm: str = _ALGORITHM):
    with closing(sqlite3.connect(path)) as index, index:
        index.executescript("""
            CREATE TABLE model (corpus_sha TEXT, algorithm TEXT, documents TEXT,
                terms TEXT, idf BLOB, basis BLOB, dimensions INTEGER);
            CREATE TABLE training_access (document_id TEXT PRIMARY KEY, access_sha256 TEXT NOT NULL);
            CREATE TABLE vectors (row_id INTEGER PRIMARY KEY, value BLOB NOT NULL);
        """)
        index.execute("INSERT INTO model VALUES (?,?,?,?,?,?,?)", (
            digest, algorithm, json.dumps(sorted(access)),
            json.dumps(terms, ensure_ascii=False), idf.astype("<f4").tobytes(), basis.astype("<f4").tobytes(), basis.shape[1],
        ))
        index.executemany("INSERT INTO training_access VALUES (?,?)", sorted(access.items()))
        index.executemany("INSERT INTO vectors VALUES (?,?)", vectors)
        count = index.execute("SELECT count(*) FROM vectors").fetchone()[0]
        if not count:
            raise ValueError("本地语义索引没有有效向量")
    return {"model": algorithm, "database_sha256": digest, "vectors": count, "dimensions": basis.shape[1],
            "terms": len(terms), "documents": len(access), "external_calls": 0}


def _build_index(path: Path, digest: str, db, standard_ids: list[str], access: dict) -> dict:
    import numpy as np

    frequencies = Counter()
    row_ids = []
    for row_id, _, _, _, text in _training_rows(db, standard_ids):
        row_ids.append(row_id)
        if len(row_ids) > _MAX_VECTORS:
            raise ValueError("已授权条款超过本地语义构建上限")
        frequencies.update(set(_terms(text)))
    terms = sorted(frequencies, key=lambda term: (-frequencies[term], term))[:_MAX_TERMS]
    if not terms or len(row_ids) < 2:
        raise ValueError("本地语义索引需要至少两条含可索引词的已授权条款")
    vocabulary = {term: index for index, term in enumerate(terms)}
    idf = np.array([1 + math.log((1 + len(row_ids)) / (1 + frequencies[term])) for term in terms], dtype=np.float32)
    matrix = np.zeros((len(row_ids), len(terms)), dtype=np.float32)
    for row, (*_, text) in zip(matrix, _training_rows(db, standard_ids), strict=True):
        _weight(row, text, vocabulary, idf)
    matrix = _unit_rows(matrix, np)
    basis = _projection(matrix, np)
    vectors = _unit_rows(matrix @ basis, np)
    return _write_index(path, digest, access, terms, idf, basis, (
        (row_id, vector.astype("<f4").tobytes())
        for row_id, vector in zip(row_ids, vectors, strict=True) if np.any(vector)
    ))


def _context_terms(text: str):
    for token in _TOKEN.findall(unicodedata.normalize("NFKC", text).lower()):
        if token.isascii():
            yield token
        else:
            for width in (1, 2, 3):
                yield from (token[i:i + width] for i in range(len(token) - width + 1))


def _weight_context(target, text: str, vocabulary: dict[str, int], idf, *, scale: float = 1.0) -> None:
    for term, count in Counter(_context_terms(text)).items():
        index = vocabulary.get(term)
        if index is not None:
            target[index] += scale * math.log1p(count) * idf[index]


def _context_rows(db, titles: dict[str, str]):
    rows = db.execute("""
        SELECT row_id,standard_id,text,json_extract(record_json,'$.heading_path')
        FROM records WHERE dataset_id='published' AND kind='clause'
        AND standard_id IN (SELECT value FROM json_each(?)) ORDER BY row_id
    """, (json.dumps(list(titles)),))
    for row_id, standard_id, text, headings in rows:
        context = titles[standard_id] + " " + " ".join(json.loads(headings) if headings else [])
        yield row_id, text, context


def _build_context_index(path: Path, digest: str, db, titles: dict[str, str], access: dict, np) -> dict:
    settings = _PROFILES["contextual"]
    row_ids = []
    frequencies = Counter()
    for row_id, text, context in _context_rows(db, titles):
        row_ids.append(row_id)
        if len(row_ids) > _MAX_VECTORS:
            raise ValueError("已授权条款超过本地语义构建上限")
        frequencies.update(set(_context_terms(text)) | set(_context_terms(context)))
    groups = [[] for _ in _CONTEXT_TERM_CAPS]
    for term in sorted(frequencies, key=lambda value: (-frequencies[value], value)):
        if frequencies[term] < 2:
            break
        group = 0 if term.isascii() else len(term)
        if len(groups[group]) < _CONTEXT_TERM_CAPS[group]:
            groups[group].append(term)
    terms = list(chain.from_iterable(groups))
    if not terms or len(row_ids) < 2:
        raise ValueError("本地语义索引需要至少两条含共有词项的已授权条款")
    vocabulary = {term: index for index, term in enumerate(terms)}
    idf = np.array([1 + math.log((1 + len(row_ids)) / (1 + frequencies[term])) for term in terms], dtype=np.float32)
    matrix = np.zeros((len(row_ids), len(terms)), dtype=np.float32)
    for target, (_, text, context) in zip(matrix, _context_rows(db, titles), strict=True):
        _weight_context(target, text, vocabulary, idf)
        _weight_context(target, context, vocabulary, idf, scale=_CONTEXT_WEIGHT)
    _unit_rows(matrix, np)
    basis = _projection(matrix, np, max_dimensions=settings.max_dimensions, oversampling=16)
    vectors = _unit_rows(matrix @ basis, np)
    return _write_index(path, digest, access, terms, idf, basis, (
        (row_id, vector.astype("<f4").tobytes())
        for row_id, vector in zip(row_ids, vectors, strict=True) if np.any(vector)
    ), algorithm=settings.algorithm)


class _IndexUnavailable(ValueError):
    """Reason codes safe to report to search callers."""


class _TrainingAccessChanged(PermissionError):
    """The verified model's training cohort differs from current permissions."""


def _vector_directory(root: Path, digest: str) -> Path:
    if not SHA256.fullmatch(digest):
        raise ValueError("标准规程摘要无效")
    return _filesystem_path(root) / "corpora" / digest


def read_vector_pin(root: Path, digest: str, *, profile: str = "legacy") -> str | None:
    from app.ndt.kb.corpus_retrieval import _signature

    pin = _vector_directory(root, digest) / _profile_settings(profile).pin
    if not pin.exists() and not pin.is_symlink():
        return None
    signature = _signature(pin)
    with pin.open("rb") as stream:
        raw = stream.read(66)
    fingerprint = raw.decode("ascii").removesuffix("\n")
    if len(raw) != 65 or not SHA256.fullmatch(fingerprint) or _signature(pin) != signature:
        raise ValueError("标准规程语义索引校验记录无效")
    return fingerprint


@contextmanager
def _pinned_index(root: Path, digest: str, expected_sha256: str | None = None, *, profile: str = "legacy"):
    from app.ndt.kb.corpus_retrieval import _signature, _verify_file

    directory = _vector_directory(root, digest)
    settings = _profile_settings(profile)
    path, pin = directory / settings.sidecar, directory / settings.pin
    if not path.is_file():
        raise _IndexUnavailable("corpus_semantic_index_missing")
    fingerprint = read_vector_pin(root, digest, profile=profile)
    if fingerprint is None:
        raise _IndexUnavailable("corpus_semantic_index_unpinned")
    if expected_sha256 is not None and fingerprint != expected_sha256:
        raise _IndexUnavailable("corpus_semantic_index_not_accepted")
    pin_signature = _signature(pin)
    signature = _signature(path)
    _verify_file(path, fingerprint, signature)
    with open_database(path) as db:
        if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise ValueError("标准规程语义索引结构无效")
        yield fingerprint, db
    if (_signature(path) != signature or _signature(pin) != pin_signature
            or read_vector_pin(root, digest, profile=profile) != fingerprint):
        raise ValueError("标准规程语义索引在读取期间发生变化")


def _read_model(index, digest: str, np, *, profile: str = "legacy"):
    settings = _profile_settings(profile)
    model_rows = index.execute("SELECT * FROM model LIMIT 2").fetchall()
    if len(model_rows) != 1:
        raise ValueError("标准规程语义模型记录无效")
    stored_sha, algorithm, raw_documents, raw_terms, raw_idf, raw_basis, dimensions = model_rows[0]
    if stored_sha != digest or algorithm != settings.algorithm or not 1 <= dimensions <= settings.max_dimensions:
        raise _IndexUnavailable("corpus_semantic_index_incompatible")
    documents, terms = json.loads(raw_documents), json.loads(raw_terms)
    if (not isinstance(documents, list) or not documents or any(not isinstance(doc, str) or not doc for doc in documents)
            or len(set(documents)) != len(documents) or not isinstance(terms, list) or not 0 < len(terms) <= settings.max_terms
            or any(not isinstance(term, str) or not term for term in terms) or len(set(terms)) != len(terms)):
        raise ValueError("标准规程语义模型词表或资料范围无效")
    idf = np.frombuffer(raw_idf, dtype="<f4")
    basis = np.frombuffer(raw_basis, dtype="<f4").reshape(len(terms), dimensions)
    if len(idf) != len(terms) or not np.isfinite(idf).all() or np.any(idf <= 0) or not np.isfinite(basis).all():
        raise ValueError("标准规程语义模型数值无效")
    return set(documents), terms, idf, basis


def _check_training_access(index, documents: set[str], access: dict) -> None:
    stored = dict(index.execute("SELECT document_id,access_sha256 FROM training_access"))
    if documents != set(access) or stored != access:
        raise _TrainingAccessChanged("标准规程语义索引资料许可范围已变化")


def _verified_vectors(index, row_ids: set[int], dimensions: int, np) -> dict[int, bytes]:
    vectors = {}
    for row_id, raw in index.execute("SELECT row_id,value FROM vectors"):
        value = np.frombuffer(raw, dtype="<f4")
        if (row_id not in row_ids or len(value) != dimensions
                or not math.isclose(float(value @ value), 1.0, abs_tol=1e-4)):
            raise ValueError("标准规程语义向量与授权发布条款不匹配")
        vectors[row_id] = raw
    if not vectors:
        raise ValueError("本地语义索引没有有效向量")
    return vectors


def _training_documents(db) -> list[dict]:
    from app.ndt.kb.corpus_retrieval import _catalog

    body_ids = {row[0] for row in db.execute("SELECT DISTINCT standard_id FROM records WHERE dataset_id='published' AND kind='clause'")}
    return [doc for key, doc in _catalog(db).items() if key in body_ids]


def _permitted_documents(library, documents: list[dict], policy_db, digest) -> tuple[list[str], dict[str, str]]:
    from app.ndt.kb.corpus_retrieval import corpus_access_fingerprint

    standard_ids, fingerprints = [], {}
    for doc in documents:
        access = library.corpus_access(doc, "external_model", db=policy_db, digest=digest)
        if access is not None:
            standard_ids.append(doc["standard_id"])
            fingerprints[doc["document_id"]] = corpus_access_fingerprint(access)
    return standard_ids, fingerprints


def _prepare_incremental(root, base_digest, db, standard_ids, access, np):
    from app.ndt.kb.corpus_retrieval import _staged_database

    try:
        with _staged_database(root, base_digest) as (_, base):
            with _pinned_index(root, base_digest) as (_, index):
                docs, terms, idf, basis = _read_model(index, base_digest, np)
                _check_training_access(index, docs, access)
                old = _stable_rows(base, standard_ids)
                previous = _verified_vectors(index, {row_id for row_id, _ in old.values()}, basis.shape[1], np)
                new = _stable_rows(db, standard_ids)
        removed = old.keys() - new.keys()
        if removed:
            # Even old clauses without a stored vector can influence vocabulary/IDF.
            return None, "training_rows_removed", sum(old[key][0] in previous for key in removed)
        reused = {
            row_id: previous[prior[0]] for key, (row_id, content_hash) in new.items()
            if (prior := old.get(key)) is not None and prior[1] == content_hash and prior[0] in previous
        }
        return (terms, idf, basis, reused), None, 0
    except _TrainingAccessChanged:
        return None, "training_cohort_changed", None
    except (OSError, ValueError, TypeError, IndexError, sqlite3.Error):
        return None, "base_index_unavailable", None


def _encode_updates(db, standard_ids, reused, terms, idf, basis, np):
    vocabulary = {term: index for index, term in enumerate(terms)}
    pending = ((row_id, text) for row_id, _, _, _, text in _training_rows(db, standard_ids) if row_id not in reused)
    for batch in batched(pending, 256):
        weights = np.zeros((len(batch), len(terms)), dtype=np.float32)
        for target, (_, text) in zip(weights, batch, strict=True):
            _weight(target, text, vocabulary, idf)
        # Unit-normalizing a source before linear projection does not affect
        # its final unit vector. Preserve the original float pipeline.
        vectors = _unit_rows(_unit_rows(weights, np) @ basis, np)
        for (row_id, _), vector in zip(batch, vectors, strict=True):
            if np.any(vector):
                yield row_id, vector.astype("<f4").tobytes()


def build_corpus_vectors(
    library, *, digest: str | None = None, base_digest: str | None = None, profile: str = "legacy",
    unpublished_only: bool = False,
) -> dict:
    """Publish a replaceable derived index from currently allowed published clauses."""
    import numpy as np

    from app.ndt.kb.corpus_retrieval import _active_database, _staged_database
    from app.ndt.kb.corpus_versions import select_corpus
    from deerflow.knowledge.generations import GenerationConflict

    def check_candidate(digest):
        if unpublished_only and select_corpus(library.root, historical_digest=digest) is not None:
            raise GenerationConflict("只能为尚未启用的标准库版本构建候选索引")

    if library.scope != "public":
        raise PermissionError("迁入标准语义索引只属于公共库")
    settings = _profile_settings(profile)
    if base_digest is not None:
        if profile != "legacy":
            raise ValueError("上下文语义索引需要全量构建，不支持基线摘要")
        base_digest = base_digest.strip().lower()
        if not SHA256.fullmatch(base_digest):
            raise ValueError("基线标准规程摘要无效")
    if digest is not None:
        digest = digest.strip().lower()
    source = _active_database(library.root) if digest is None else _staged_database(library.root, digest)
    with ExitStack() as cleanup:
        with source as active:
            if active is None:
                raise ValueError("尚未选择标准规程数据源")
            digest, db = active
            check_candidate(digest)
            documents = _training_documents(db)
            with library.store.connect(readonly=True) as policy_db:
                standard_ids, access = _permitted_documents(library, documents, policy_db, digest)
            if not access:
                raise PermissionError("没有获准用于智能体的发布条款")
            directory = _vector_directory(library.root, digest)
            scratch = Path(cleanup.enter_context(TemporaryDirectory(prefix=".semantic-", dir=directory))) / settings.sidecar
            plan, fallback, removed = (
                _prepare_incremental(library.root, base_digest, db, standard_ids, access, np)
                if base_digest is not None else (None, None, 0)
            )
            if profile == "contextual":
                titles = {doc["standard_id"]: doc["title"] for doc in documents if doc["document_id"] in access}
                receipt = _build_context_index(scratch, digest, db, titles, access, np)
                reuse_count = 0
            elif plan is None:
                receipt = _build_index(scratch, digest, db, standard_ids, access)
                reuse_count = 0
            else:
                terms, idf, basis, reused = plan
                updated = _encode_updates(db, standard_ids, reused, terms, idf, basis, np)
                receipt = _write_index(scratch, digest, access, terms, idf, basis, chain(reused.items(), updated))
                reuse_count = len(reused)
        with scratch.open("r+b") as stream:
            fingerprint = hashlib.file_digest(stream, "sha256").hexdigest()
            os.fsync(stream.fileno())
        pin = scratch.with_name(settings.pin)
        with pin.open("xb") as stream:
            stream.write((fingerprint + "\n").encode("ascii"))
            stream.flush()
            os.fsync(stream.fileno())
        # Serialize local publishers and policy writers only while committing
        # the pair. A reader between replacements fails closed to keyword.
        with library.store.connect() as policy_db:
            policy_db.execute("BEGIN IMMEDIATE")
            check_candidate(digest)
            if _permitted_documents(library, documents, policy_db, digest)[1] != access:
                raise PermissionError("构建期间标准规程许可已变化")
            os.replace(scratch, directory / settings.sidecar)
            os.replace(pin, directory / settings.pin)
            _sync_directory(directory)
        return {
            **receipt, "index_sha256": fingerprint, "base_database_sha256": base_digest,
            "build_mode": "incremental" if plan is not None else "full",
            "vectors_reused": reuse_count, "vectors_updated": receipt["vectors"] - reuse_count,
            "vectors_removed": removed, "fallback_reason": fallback,
        }


def verify_corpus_vectors(
    library, *, digest: str, expected_sha256: str | None = None, profile: str = "legacy",
) -> dict:
    """Check the whole pinned index and its live cohort before accepting it."""
    import numpy as np

    from app.ndt.kb.corpus_retrieval import _staged_database

    if library.scope != "public":
        raise PermissionError("迁入标准语义索引只属于公共库")
    settings = _profile_settings(profile)
    with _staged_database(library.root, digest) as (digest, source):
        documents = _training_documents(source)
        with library.store.connect(readonly=True) as policy_db:
            standard_ids, access = _permitted_documents(library, documents, policy_db, digest)
            with _pinned_index(library.root, digest, expected_sha256, profile=profile) as (fingerprint, index):
                trained_docs, terms, _, basis = _read_model(index, digest, np, profile=profile)
                _check_training_access(index, trained_docs, access)
                rows = _stable_rows(source, standard_ids)
                vectors = _verified_vectors(index, {row_id for row_id, _ in rows.values()}, basis.shape[1], np)
            if _permitted_documents(library, documents, policy_db, digest)[1] != access:
                raise PermissionError("核验期间标准规程许可已变化")
    return {"model": settings.algorithm, "database_sha256": digest, "index_sha256": fingerprint,
            "vectors": len(vectors), "dimensions": basis.shape[1], "terms": len(terms), "documents": len(access)}


def _semantic_ranks(
    root: Path, digest: str, query: str, row_ids: set[int], allowed_docs: set[str], limit: int,
    *, expected_sha256: str | None = None, profile: str = "legacy", candidate_scores: dict[int, float] | None = None,
) -> tuple[list[int], set[str], str | None]:
    """Filter derived vectors to permitted candidate IDs before scoring."""
    try:
        if profile == "contextual" and expected_sha256 is None:
            raise _IndexUnavailable("corpus_contextual_index_not_configured")
        with _pinned_index(root, digest, expected_sha256, profile=profile) as (_, db):
            import numpy as np

            trained_docs, terms, idf, basis = _read_model(db, digest, np, profile=profile)
            if not trained_docs <= allowed_docs:
                return [], set(), "corpus_semantic_permissions_changed"
            vocabulary = {term: i for i, term in enumerate(terms)}
            weights = np.zeros(len(terms), dtype=np.float32)
            weight = _weight_context if profile == "contextual" else _weight
            weight(weights, query, vocabulary, idf)
            query_vector = _unit_rows((weights @ basis)[None, :], np)[0]
            if not np.any(query_vector):
                return [], trained_docs, "corpus_semantic_query_outside_vocabulary"
            rows = db.execute("""
                SELECT row_id,value FROM vectors WHERE row_id IN (SELECT value FROM json_each(?))
            """, (json.dumps(sorted(row_ids)),))
            scores = []
            for row_id, raw in rows:
                value = np.frombuffer(raw, dtype="<f4")
                if len(value) != basis.shape[1] or not np.isfinite(value).all():
                    raise ValueError("invalid indexed vector")
                score = float(query_vector @ value)
                if not math.isfinite(score):
                    raise ValueError("invalid semantic score")
                if score >= 0.08:
                    scores.append((-score, row_id))
        ranked = sorted(scores)[:limit]
        if candidate_scores is not None:
            candidate_scores.update((row_id, -score) for score, row_id in ranked)
        return [row_id for _, row_id in ranked], trained_docs, None if ranked else "corpus_semantic_no_candidates"
    except _IndexUnavailable as exc:
        return [], set(), str(exc)
    except (OSError, ValueError, TypeError, IndexError, sqlite3.Error, ImportError):
        return [], set(), "corpus_semantic_index_unavailable"
