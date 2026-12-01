"""Explicit, resumable erasure of one document across retained snapshots.

Deletion is the sole exception to snapshot immutability: replace each affected
snapshot with a verified redacted copy, preserving every other entry and ID.
The durable plan permits retry after a process/filesystem failure without ever
publishing a partially rewritten index or calling an external model.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

from app.ndt.json_utils import canonical_json
from app.ndt.kb.graph import batches, receipt_key
from app.ndt.kb.library_lock import lock_for, require_no_readers
from app.ndt.kb.recipes import digest
from deerflow.knowledge.generations import GenerationConflict
from deerflow.knowledge.schemas import KnowledgeIndexEntry
from deerflow.knowledge.sqlite_index import sqlite_knowledge_index_path, sync_sqlite_knowledge_index
from deerflow.utils.time import now_iso


def _remove(root: Path, path: Path):
    resolved = path.resolve()
    if not resolved.is_relative_to(root.resolve()) or resolved == root.resolve():
        raise ValueError("清理路径超出当前知识库")
    if path.is_symlink():
        raise ValueError("不能清理符号链接")
    if path.is_dir():
        shutil.rmtree(path)
    elif path.exists():
        path.unlink()


def _cache_keys(doc, blocks):
    keys = set()
    if doc.get("wiki_signature"):
        from app.ndt.kb import wiki
        keys.update(wiki.receipt_key(doc, group) for group in wiki.batches(blocks))
    signature = doc.get("graph_signature")
    if signature:
        for group in batches(blocks):
            keys.add(receipt_key(doc, group))
    parser = doc.get("dependencies", {}).get("parser_signature")
    if parser:
        keys.add("mineru:" + digest(doc["source_sha256"] + parser))
    if doc.get("semantic_signature"):
        from app.ndt.kb.chunking import context_label, index_blocks
        for block in index_blocks(blocks, doc["parameters"]):
            title = block["title"]
            context = block.get("heading_path") or [title]
            if block.get("chunk_role") == "child":
                title, context = context_label(title), [context_label(item) for item in context]
            text = doc["title"] + " · " + title + "\n" + " / ".join(context) + "\n" + block.get("overlap_context", "") + "\n" + block["text"]
            keys.add(digest(canonical_json([doc["semantic_signature"], "ndt-context-1", text])))
    return keys


def _plan(library, document_id, expected_version):
    from app.ndt.kb.enhancements import index_text
    target_docs, other_docs, snapshots, partials = [], [], [], []
    target_keys, other_keys, grants = set(), set(), set()
    with library.db() as db:
        if db.execute("SELECT 1 FROM library_jobs WHERE state IN ('queued','parsing','extracting','storing','indexing')").fetchone():
            raise GenerationConflict("请等待当前构建结束或取消构建后再删除资料")
        if db.execute("SELECT revision FROM state WHERE singleton=1").fetchone()[0] != expected_version:
            raise GenerationConflict("知识库已变化，请刷新后重试")
    for generation in library.store.list():
        if generation["status"] != "ready":
            directory = library.store.directory(generation["id"])
            if (directory / "derived" / document_id).exists():
                partials.append(generation["id"])
            continue
        gen, entries = library.store.entries(generation["id"])
        directory = library.store.directory(gen)
        removed = [entry for entry in entries if entry.metadata["library"]["document_id"] == document_id]
        if removed:
            snapshots.append(gen)
        for entry in entries:
            doc = entry.metadata["library"]
            target = doc["document_id"] == document_id
            keys = target_keys if target else other_keys
            if entry.entry_type == "document":
                (target_docs if target else other_docs).append(doc)
                blocks = [{**item.metadata["block"], "text": (directory / item.file_path).read_text(encoding="utf-8")}
                          for item in entries if item.entry_type == "section" and item.metadata["library"]["document_id"] == doc["document_id"]]
                keys.update(_cache_keys(doc, blocks))
            elif entry.entry_type == "section":
                if doc.get("semantic_signature"):
                    keys.add(digest(canonical_json([doc["semantic_signature"], "ndt-context-1", index_text(entry, directory)])))
                if target:
                    grants.add(digest(canonical_json(library._reference(gen, entry).model_dump())))
    # Failed builds and previews may contain additional source revisions/caches.
    with library.db() as db:
        for table in ("library_jobs", "library_previews"):
            for row in db.execute(f"SELECT payload FROM {table}"):
                for doc in json.loads(row[0]).get("files", []):
                    target = doc["document_id"] == document_id
                    (target_docs if target else other_docs).append(doc)
                    (target_keys if target else other_keys).update(_cache_keys(doc, doc.get("blocks", [])))
    if not target_docs:
        raise KeyError("资料不属于当前知识库或已删除")
    sources = {doc["source_sha256"] for doc in target_docs}
    shared = sources & {doc["source_sha256"] for doc in other_docs}
    keys = target_keys - other_keys
    paths = {f"originals/{source}" for source in sources - shared}
    paths.update(f"generations/{generation}" for generation in partials)
    paths.update(f"parses/mineru/{key[7:]}" for key in keys if key.startswith("mineru:"))
    parses = {doc.get("dependencies", {}).get("parse") for doc in target_docs}
    other_parses = {doc.get("dependencies", {}).get("parse") for doc in other_docs}
    removed_pages, retained_pages = set(), set()
    for path in (library.root / "visual-cache").glob("*.json"):
        parsed = json.loads(path.read_text(encoding="utf-8"))
        target = parsed.get("text_sha256") in parses - other_parses
        if target:
            paths.add(path.relative_to(library.root).as_posix())
        for page in parsed.get("pages", []):
            normalized = {k: v for k, v in page.items() if k != "page"}
            (removed_pages if target else retained_pages).add(canonical_json(normalized))
    for path in (library.root / "visual-cache" / "pages").glob("*.json"):
        page = json.loads(path.read_text(encoding="utf-8"))
        if canonical_json({k: v for k, v in page.items() if k != "page"}) in removed_pages - retained_pages:
            paths.add(path.relative_to(library.root).as_posix())
    # A signed package containing erased data cannot remain distributable.
    packages = {}
    for path in (library.root / "packages").glob("*.json"):
        packages[path.stem] = json.loads(path.read_text(encoding="utf-8"))["manifest"]
    removed_packages = {key for key, package in packages.items()
                        if any(doc["document_id"] == document_id for doc in package["documents"])}
    while True:
        descendants = {key for key, package in packages.items() if package.get("parent") in removed_packages}
        if descendants <= removed_packages:
            break
        removed_packages |= descendants
    objects, retained_objects = set(), set()
    for key, package in packages.items():
        (objects if key in removed_packages else retained_objects).update(package["objects"])
    for key in removed_packages:
        paths.update({f"packages/{key}.json", f"packages/{key}.zip"})
    paths.update(f"packages/objects/{key}" for key in objects - retained_objects)
    return {"snapshots": snapshots, "partials": partials, "sources": sorted(sources - shared), "shared_sources": len(shared),
            "expected_version": expected_version,
            "cache_keys": sorted(keys), "paths": sorted(paths), "packages": sorted(removed_packages), "grants": sorted(grants)}


def _redact_snapshot(library, document_id, generation):
    original = library.store.directory(generation)
    work = library.root / ".purges" / document_id / generation
    prepared, backup, marker = work / "new", work / "old", work / "manifest.json"
    if not marker.exists():
        _remove(library.root, prepared)
        entries = [KnowledgeIndexEntry(**item) for item in json.loads((original / "index.json").read_text(encoding="utf-8"))]
        removed = {entry.index_id for entry in entries if entry.metadata["library"]["document_id"] == document_id}
        retained = [entry for entry in entries if entry.index_id not in removed]
        prepared.mkdir(parents=True, exist_ok=True)
        for entry in retained:
            source = original / entry.file_path
            if not source.resolve().is_relative_to(original.resolve()):
                raise ValueError("快照文件路径不合法")
            destination = prepared / entry.file_path
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, destination)
        # Template wiki pages are not separate index entries.
        for folder in (original / "derived").glob("*"):
            if folder.name != document_id and folder.is_dir():
                shutil.copytree(folder, prepared / "derived" / folder.name, dirs_exist_ok=True)
        for name in ("retrieval.json",):
            if (original / name).exists():
                shutil.copyfile(original / name, prepared / name)
        if (original / "package.json").exists():
            package = json.loads((original / "package.json").read_text(encoding="utf-8"))
            package["erased_documents"] = sorted(set(package.get("erased_documents", [])) | {document_id})
            package["base_revision"] = library.store.state()["revision"] + 1
            package.get("restrictions", {}).pop(document_id, None)
            (prepared / "package.json").write_text(canonical_json(package), encoding="utf-8")
        (prepared / "index.json").write_text(canonical_json([entry.model_dump(mode="json") for entry in retained]), encoding="utf-8")
        sync_sqlite_knowledge_index(retained, root=prepared, local_only=True)
        with closing(sqlite3.connect(sqlite_knowledge_index_path(prepared))) as db:
            if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ValueError("清理后的索引校验失败")
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            db.execute("PRAGMA journal_mode=DELETE")
        if (original / "retrieval.sqlite3").exists():
            shutil.copyfile(original / "retrieval.sqlite3", prepared / "retrieval.sqlite3")
            with closing(sqlite3.connect(prepared / "retrieval.sqlite3")) as db:
                db.execute("PRAGMA secure_delete=ON")
                tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master")}
                for entry_id in removed:
                    for table, column in (("nodes", "id"), ("vectors", "id"), ("triples", "entry_id")):
                        if table in tables:
                            db.execute(f"DELETE FROM {table} WHERE {column}=?", (entry_id,))
                    if "edges" in tables:
                        db.execute("DELETE FROM edges WHERE source=? OR target=?", (entry_id, entry_id))
                if "triples_fts" in tables:
                    db.execute("DELETE FROM triples_fts")
                    db.execute("INSERT INTO triples_fts(rowid,subject,predicate,object) SELECT id,subject,predicate,object FROM triples")
                db.commit()
                db.execute("VACUUM")
        (prepared / "quality.json").write_text(canonical_json({"passed": True, "entries": len(retained), "checks": ["document_erasure", "retained_entries"]}), encoding="utf-8")
        manifest = {}
        for path in prepared.rglob("*"):
            if path.is_file():
                with path.open("r+b") as stream:
                    os.fsync(stream.fileno())
                manifest[path.relative_to(prepared).as_posix()] = digest(path.read_bytes())
        temporary = marker.with_suffix(".tmp")
        with temporary.open("w", encoding="utf-8") as stream:
            stream.write(canonical_json(manifest))
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(marker)
    manifest = json.loads(marker.read_text(encoding="utf-8"))
    if prepared.exists():
        if original.exists() and not backup.exists():
            original.rename(backup)
        prepared.rename(original)
    for name, expected in manifest.items():
        if digest((original / name).read_bytes()) != expected:
            raise ValueError("清理后的快照校验失败，请重试删除")
    with library.store.connect() as db:
        db.execute("UPDATE generations SET manifest=? WHERE id=?", (canonical_json(manifest), generation))


def resume_deletions(library):
    """A refresh resumes an interrupted erasure using its original durable plan."""
    with library.db() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='library_deletions'").fetchone():
            return
        rows = db.execute("SELECT * FROM library_deletions WHERE state!='complete'").fetchall()
    for row in rows:
        delete_document(library, row["document_id"], json.loads(row["plan"])["expected_version"], row["operation_key"])


def delete_document(library, document_id, expected_version, key):
    if not re.fullmatch(r"doc_[0-9a-f]{32}", document_id):
        raise KeyError("非法资料标识")
    lock = lock_for(library.root)
    if not lock.acquire(blocking=False):
        raise GenerationConflict("知识库正在处理其他操作，请稍后重试删除")
    try:
        require_no_readers(library.root)
        payload = {"operation": "delete_document", "document_id": document_id, "expected_version": expected_version}
        request_hash = digest(canonical_json(payload))
        with library.db() as db:
            db.execute("CREATE TABLE IF NOT EXISTS library_deletions (document_id TEXT PRIMARY KEY, operation_key TEXT UNIQUE, request_hash TEXT, state TEXT, plan TEXT, response TEXT)")
            previous = db.execute("SELECT * FROM library_deletions WHERE operation_key=?", (key,)).fetchone()
            if previous and previous["operation_key"] == key and previous["request_hash"] != request_hash:
                raise GenerationConflict("删除幂等键已用于其他请求")
            previous = previous or db.execute("SELECT * FROM library_deletions WHERE document_id=?", (document_id,)).fetchone()
            if previous and previous["state"] == "complete":
                return json.loads(previous["response"])
            if db.execute("SELECT 1 FROM library_deletions WHERE state!='complete' AND document_id!=?", (document_id,)).fetchone():
                raise GenerationConflict("请先重试尚未完成的删除操作")
        if previous:
            plan = json.loads(previous["plan"])
        else:
            plan = _plan(library, document_id, expected_version)
            with library.db() as db:
                db.execute("INSERT INTO library_deletions VALUES (?,?,?,?,?,NULL)", (document_id, key, request_hash, "pending", canonical_json(plan)))
                for generation in plan["snapshots"]:
                    db.execute("UPDATE generations SET status='purging' WHERE id=?", (generation,))
        from app.ndt.kb.vector_store import erase
        erase(library, set(plan["snapshots"]) | set(plan["partials"]))
        for generation in plan["snapshots"]:
            _redact_snapshot(library, document_id, generation)
        for relative in plan["paths"]:
            _remove(library.root, library.root / relative)
        # Remove persisted parsed bodies, model responses, previews and results.
        with library.db() as db:
            db.execute("PRAGMA secure_delete=ON")
            for table in ("library_previews", "library_jobs"):
                for row in db.execute(f"SELECT id,payload FROM {table}").fetchall():
                    value = json.loads(row["payload"])
                    if any(doc.get("document_id") == document_id for doc in value.get("files", [])):
                        state = db.execute("SELECT state FROM library_jobs WHERE id=?", (row["id"],)).fetchone() if table == "library_jobs" else None
                        if table == "library_previews" or state[0] != "testable" or not any(doc.get("document_id") != document_id for doc in value["files"]):
                            db.execute(f"DELETE FROM {table} WHERE id=?", (row["id"],))
                        else:
                            value["files"] = [doc for doc in value["files"] if doc.get("document_id") != document_id]
                            value.pop("request", None)
                            result = json.loads(db.execute("SELECT result FROM library_jobs WHERE id=?", (row["id"],)).fetchone()[0])
                            result["changes"] = [item for item in result.get("changes", []) if item["document_id"] != document_id]
                            db.execute("UPDATE library_jobs SET payload=?,result=? WHERE id=?", (canonical_json(value), canonical_json(result), row["id"]))
            for row in db.execute("SELECT id,payload FROM library_events").fetchall():
                value = json.loads(row["payload"])
                if value.get("document_id") == document_id:
                    db.execute("DELETE FROM library_events WHERE id=?", (row["id"],))
                elif any(item.get("document_id") == document_id for item in value.get("changes", [])):
                    value["changes"] = [item for item in value["changes"] if item.get("document_id") != document_id]
                    db.execute("UPDATE library_events SET payload=? WHERE id=?", (canonical_json(value), row["id"]))
            for source in plan["sources"]:
                db.execute("DELETE FROM library_uploads WHERE json_extract(payload,'$.source_sha256')=?", (source,))
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master")}
            for cache_key in plan["cache_keys"]:
                db.execute("DELETE FROM library_model_receipts WHERE key=?", (cache_key,))
                if "library_vectors" in tables:
                    db.execute("DELETE FROM library_vectors WHERE key=?", (cache_key,))
            for generation in plan["snapshots"]:
                db.execute("DELETE FROM library_evaluations WHERE generation=?", (generation,))
            for generation in plan["partials"]:
                db.execute("UPDATE generations SET status='failed',manifest=NULL,error='已清理未完成构建' WHERE id=?", (generation,))
            for row in db.execute("SELECT id,payload FROM library_tests").fetchall():
                value = json.loads(row["payload"])
                cases = [case for case in value["cases"] if document_id not in case["search"].get("document_ids", [])
                         and not any(item.startswith(document_id + ":") for item in case.get("expected") or [])]
                if len(cases) != len(value["cases"]):
                    db.execute("DELETE FROM library_evaluations WHERE test_id=?", (row["id"],))
                    if cases:
                        value["cases"] = cases
                        db.execute("UPDATE library_tests SET payload=? WHERE id=?", (canonical_json(value), row["id"]))
                    else:
                        db.execute("DELETE FROM library_tests WHERE id=?", (row["id"],))
            for package in plan["packages"]:
                db.execute("DELETE FROM library_package_exports WHERE json_extract(payload,'$.package_id')=?", (package,))
            for reference in plan["grants"]:
                db.execute("DELETE FROM library_grants WHERE reference_hash=?", (reference,))
            db.execute("DELETE FROM library_documents WHERE id=?", (document_id,))
            db.execute("INSERT OR REPLACE INTO policies VALUES (?,?)", (document_id, canonical_json({"deleted": True, "purged": True})))
        # Old copies stay only in the durable work area until all swaps succeed.
        _remove(library.root, library.root / ".purges" / document_id)
        with library.store.connect() as db:
            db.execute("VACUUM")
        with library.db() as db:
            db.execute("BEGIN IMMEDIATE")
            revision = db.execute("SELECT revision FROM state WHERE singleton=1").fetchone()[0] + 1
            response = {"document_id": document_id, "deleted": True, "revision": revision,
                        "snapshots_cleaned": len(plan["snapshots"]), "shared_sources_retained": plan["shared_sources"]}
            db.execute("UPDATE state SET revision=? WHERE singleton=1", (revision,))
            for generation in plan["snapshots"]:
                db.execute("UPDATE generations SET status='ready' WHERE id=?", (generation,))
            db.execute("UPDATE library_deletions SET state='complete',response=? WHERE document_id=?", (canonical_json(response), document_id))
            db.execute("INSERT INTO library_events(actor,action,payload,created_at) VALUES (?,?,?,?)", (library.owner, "document_deleted", canonical_json(response), now_iso()))
        return response
    except (OSError, sqlite3.Error) as error:
        raise GenerationConflict("资料清理尚未完成，请刷新知识库或重试删除") from error
    finally:
        lock.release()
