"""Compare immutable corpus snapshots without exposing clause or attachment bodies."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

from app.ndt.json_utils import canonical_json, canonical_json_hash
from app.ndt.kb.corpus_import import SHA256
from app.ndt.kb.corpus_retrieval import _staged_database

_SCHEMA_VERSION = 1
_MAX_EXAMPLES = 30
_MAX_STANDARD_GROUPS = 150
_CHANGES = ("added", "changed", "removed", "unchanged")
_RECORD_KINDS = (
    "standard", "clause", "structured", "applicability_rule", "condition_rule", "threshold_rule",
    "context_link", "evidence", "graph_node", "relation", "unresolved_relation", "rule_conflict",
    "version_relation",
)
_PACKAGE_METADATA = ("schema_version", "package_mode", "source_release", "content_policy", "integration_guide")

# A source export can reorder rows or allocate new SQLite IDs. The package's qualified
# identity, rather than a storage row number or an ambiguous clause label, binds the diff.
Identity = tuple[str, str, str, str, str]


@dataclass(frozen=True, slots=True)
class _Entry:
    digest: str
    locator: str | None = None
    page: int | None = None


def _unique_keys(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("标准库记录包含重复 JSON 字段，无法比较")
        value[key] = item
    return value


def _decode(raw):
    # JSON key order is packaging noise, but repeated names are ambiguous:
    # SQLite extraction and Python decoding can select different values.
    return json.loads(raw, object_pairs_hook=_unique_keys)


def _add(entries: dict[Identity, _Entry], key: Identity, value, *, locator=None, page=None):
    if key in entries:
        raise ValueError("标准库版本存在重复的增量记录身份")
    entries[key] = _Entry(canonical_json_hash(value), locator, page)


def _record_entries(db: sqlite3.Connection, published, upstream):
    parameters = ",".join("?" for _ in _RECORD_KINDS)
    for row in db.execute(f"""
        SELECT r.dataset_id,r.kind,r.standard_id,r.record_key,r.variant,r.document_id,
               r.clause_ref,r.locator,r.source_page,r.source_dataset_id,r.source_path,
               r.text,r.review_status,r.artifact_path,r.section,r.record_json,
               f.sha256 AS source_sha256,b.content IS NOT NULL AS original_available
        FROM records AS r
        JOIN datasets AS d ON d.dataset_id=r.dataset_id
        LEFT JOIN files AS f ON f.dataset_id=r.source_dataset_id AND f.path=r.source_path
        LEFT JOIN blobs AS b ON b.sha256=f.sha256
        WHERE (r.dataset_id='published' OR d.status='candidate_not_published')
          AND r.kind IN ({parameters})
    """, _RECORD_KINDS):
        dataset, kind, standard, record_key, variant = tuple(row)[:5]
        identity = (dataset, kind, standard or "", record_key, variant)
        data = {
            "document_id": row["document_id"], "clause_ref": row["clause_ref"],
            "locator": row["locator"], "source_page": row["source_page"],
            "source_dataset_id": row["source_dataset_id"], "source_path": row["source_path"],
            "source_sha256": row["source_sha256"], "original_available": bool(row["original_available"]),
            "text": row["text"], "review_status": row["review_status"],
            "artifact_path": row["artifact_path"], "section": row["section"],
            # The decoded object avoids treating reordered JSON keys as a content change.
            "record": _decode(row["record_json"]),
        }
        _add(published if dataset == "published" else upstream, identity, data,
             locator=row["locator"], page=row["source_page"])


def _image_entries(db: sqlite3.Connection, published, upstream):
    for row in db.execute("""
        SELECT i.dataset_id,i.standard_id,i.document_id,i.source_page,i.block_index,
               i.page_index,i.kind,i.caption,i.availability,i.image_path,i.sha256,
               i.layout_path,i.block_json,b.size_bytes,b.content IS NOT NULL AS embedded
        FROM image_locations AS i
        JOIN datasets AS d ON d.dataset_id=i.dataset_id
        LEFT JOIN blobs AS b ON b.sha256=i.sha256
        WHERE i.dataset_id='published' OR d.status='candidate_not_published'
    """):
        dataset = row["dataset_id"]
        position = canonical_json([row["document_id"], row["source_page"], row["block_index"]])
        identity = (dataset, "image", row["standard_id"], position, "")
        value = dict(row)
        value["block_json"] = _decode(value["block_json"])
        _add(published if dataset == "published" else upstream, identity, value, page=row["source_page"])


def _metadata_entries(db: sqlite3.Connection, upstream, metadata):
    for row in db.execute("""
        SELECT r.dataset_id,r.kind,r.standard_id
        FROM replacement_scopes AS r
        JOIN datasets AS d ON d.dataset_id=r.dataset_id
        WHERE d.status='candidate_not_published'
    """):
        dataset, kind, standard = tuple(row)
        _add(upstream, (dataset, "replacement_scope", standard, kind, ""), None)
    for dataset, status, description, raw in db.execute("""
        SELECT dataset_id,status,description,metadata_json FROM datasets
        WHERE dataset_id='published' OR status='candidate_not_published'
    """):
        target = metadata if dataset == "published" else upstream
        _add(target, (dataset, "dataset", "", dataset, ""), [status, description, _decode(raw)])
    parameters = ",".join("?" for _ in _PACKAGE_METADATA)
    for key, value in db.execute(f"SELECT key,value FROM metadata WHERE key IN ({parameters})", _PACKAGE_METADATA):
        _add(metadata, ("", "package_metadata", "", key, ""), _decode(value) if key == "source_release" else value)


def _snapshot(root: Path, digest: str):
    published: dict[Identity, _Entry] = {}
    upstream: dict[Identity, _Entry] = {}
    metadata: dict[Identity, _Entry] = {}
    with _staged_database(root, digest) as (_, db):
        _record_entries(db, published, upstream)
        _image_entries(db, published, upstream)
        _metadata_entries(db, upstream, metadata)
    return {"published": published, "upstream_candidates": upstream, "metadata": metadata}


def _counts(counter):
    return {change: counter[change] for change in _CHANGES}


def _label(value):
    if value is None:
        return None
    return "".join(char if char.isprintable() else " " for char in value[:180])


def _group_label(value):
    label = _label(value)
    return value if label == value else f"{label} [{canonical_json_hash(value)[:12]}]"


def _example(key, change, before, after):
    dataset, kind, standard, record_key, variant = key
    entry = after or before
    return {
        "change": change, "dataset_id": _label(dataset), "kind": kind,
        "standard_id": _label(standard) if standard else None,
        "record_key": _label(record_key), "variant": _label(variant),
        "locator": _label(entry.locator), "source_page": entry.page,
        "identity_sha256": canonical_json_hash(key),
        "before_sha256": before.digest if before else None, "after_sha256": after.digest if after else None,
    }


def _summarize(section, before, after, change_set):
    totals = Counter()
    kinds = defaultdict(Counter)
    standards = defaultdict(Counter)
    examples = []
    for key in sorted(before.keys() | after.keys()):
        old, new = before.get(key), after.get(key)
        if old is None:
            change = "added"
        elif new is None:
            change = "removed"
        else:
            change = "unchanged" if old.digest == new.digest else "changed"
        totals[change] += 1
        kinds[key[1]][change] += 1
        if key[2]:
            standards[key[2]][change] += 1
        if change != "unchanged":
            change_set.update(canonical_json([section, key, change,
                                              old.digest if old else None, new.digest if new else None]).encode("utf-8"))
            change_set.update(b"\n")
            if len(examples) < _MAX_EXAMPLES:
                examples.append(_example(key, change, old, new))
    changed = sum(totals[kind] for kind in _CHANGES if kind != "unchanged")
    ordered = sorted(standards, key=lambda key: (-sum(standards[key][kind] for kind in _CHANGES
                                                      if kind != "unchanged"), key))
    return {
        "counts": _counts(totals),
        "by_kind": {key: _counts(counts) for key, counts in sorted(kinds.items())},
        "by_standard": {_group_label(key): _counts(standards[key]) for key in ordered[:_MAX_STANDARD_GROUPS]},
        "by_standard_truncated": len(ordered) > _MAX_STANDARD_GROUPS,
        "examples": examples, "examples_truncated": changed > len(examples),
    }


def diff_corpora(root: Path, base_digest: str | None, candidate_digest: str) -> dict:
    """Preview a corpus update using only verified staged databases and full identities."""
    if not SHA256.fullmatch(candidate_digest) or base_digest is not None and not SHA256.fullmatch(base_digest):
        raise ValueError("标准库版本摘要无效")
    candidate = _snapshot(root, candidate_digest)
    base = (candidate if base_digest == candidate_digest else _snapshot(root, base_digest)) if base_digest else {}
    changes = hashlib.sha256()
    sections = {key: _summarize(key, base.get(key, {}), entries, changes) for key, entries in candidate.items()}
    binding = {
        "schema_version": _SCHEMA_VERSION,
        "base_digest": base_digest,
        "candidate_digest": candidate_digest,
        "change_set_sha256": changes.hexdigest(),
    }
    return {
        **binding, "preview_id": canonical_json_hash(binding), **sections,
        "has_published_changes": any(sections["published"]["counts"][change] for change in _CHANGES[:3]),
        "has_upstream_candidate_changes": any(sections["upstream_candidates"]["counts"][change] for change in _CHANGES[:3]),
    }
