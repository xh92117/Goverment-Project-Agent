"""Signed public-library packages. Installation only creates a candidate."""
from __future__ import annotations

import base64
import io
import json
import os
import re
import sqlite3
import threading
import zipfile
from contextlib import closing
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from pydantic import Field

from app.ndt.json_utils import canonical_json
from app.ndt.kb.library_lock import library_writer
from app.ndt.kb.library_schemas import Permissions
from app.ndt.kb.recipes import digest
from app.ndt.kb.schemas import StrictModel
from deerflow.knowledge.generations import GenerationConflict, write_snapshot_file
from deerflow.knowledge.schemas import KnowledgeIndexEntry
from deerflow.utils.time import now_iso

SHA = r"^[a-f0-9]{64}$"
DOC = r"^doc_[a-f0-9]{32}$"
# ponytail: one Gateway, one public library. Serialize package writes; a multi-
# Gateway deployment must replace this with an interprocess publication lock.
_package_lock = threading.RLock()


class PackageExport(StrictModel):
    generation: str = Field(pattern=r"^gen_[a-f0-9]{32}$")
    parent: str | None = Field(default=None, pattern=SHA)
    test_id: str = Field(pattern=r"^[a-f0-9]{32}$")


class PackageInstall(StrictModel):
    package_id: str = Field(pattern=SHA)
    expected_version: int = Field(ge=0)
    choices: dict[str, str] = Field(default_factory=dict, max_length=1000)


def availability():
    return {"signing": bool(os.getenv("NDT_KB_SIGNING_KEY_FILE") and os.getenv("NDT_KB_PUBLISHER")),
            "trust": bool(os.getenv("NDT_KB_TRUST_FILE"))}


class Packages:
    def __init__(self, library):
        if library.scope != "public":
            raise PermissionError("知识包仅支持公共库")
        self.library = library
        self.root = library.root / "packages"

    def record(self, package_id):
        if not re.fullmatch(SHA, package_id):
            raise ValueError("非法知识包标识")
        return json.loads((self.root / (package_id + ".json")).read_text(encoding="utf-8"))

    def object(self, key):
        if not re.fullmatch(SHA, key):
            raise ValueError("非法内容对象")
        data = (self.root / "objects" / key).read_bytes()
        if digest(data) != key:
            raise ValueError("内容对象校验失败")
        return data

    def save_object(self, key, data):
        if not re.fullmatch(SHA, key) or digest(data) != key:
            raise ValueError("内容对象校验失败")
        path = self.root / "objects" / key
        if path.exists():
            self.object(key)
        else:
            try:
                write_snapshot_file(path, data)
            except FileExistsError:
                self.object(key)

    @library_writer
    def export(self, body, key):
        with _package_lock:
            return self._export(body, key)

    def _export(self, body, key):
        library = self.library
        operation_key = key
        request_hash = digest(body.model_dump_json())
        with library.db() as db:
            old = db.execute("SELECT * FROM library_package_exports WHERE key=?", (key,)).fetchone()
            if old:
                if old["request_hash"] != request_hash:
                    raise GenerationConflict("幂等键已用于其他发行包")
                return json.loads(old["payload"])
        generation, entries = library.store.entries(body.generation)
        if not availability()["signing"]:
            raise ValueError("部署未配置发行签名身份")
        with library.db() as db:
            evaluation = db.execute("SELECT payload FROM library_evaluations WHERE test_id=? AND generation=?", (body.test_id, generation)).fetchone()
        if not evaluation:
            raise ValueError("请先对所选版本运行该题集，再准备发行包")
        test = json.loads(evaluation[0])
        if test.get("policy_revision") != library.store.state()["revision"]:
            raise GenerationConflict("许可或版本状态已变化，请重新运行题集")
        objects, docs, deleted = {}, [], []
        directory = library.store.directory(generation)
        vector_rows = {}
        if (directory / "retrieval.sqlite3").is_file():
            with closing(sqlite3.connect(directory / "retrieval.sqlite3")) as db:
                vector_rows = {row[0]: {"signature": row[1], "value": json.loads(row[2])} for row in db.execute("SELECT * FROM vectors")}
        for entry in entries:
            if entry.entry_type != "document":
                continue
            doc = entry.metadata["library"]
            if (library.store.policy(doc["document_id"]) or {}).get("deleted"):
                deleted.append(doc["document_id"])
                continue
            if not library._allowed(doc, "export"):
                raise PermissionError("包内所有原件和派生内容均须有当前分发许可")
            # Current policy travels as requirements, never as a receiver policy overwrite.
            doc = {**doc, "permissions": (library.store.policy(doc["document_id"]) or {}).get("permissions", doc["permissions"])}
            if doc.get("standard"):
                doc["standard"] = {**doc["standard"], **(library.store.policy(doc["document_id"]) or {}).get("status", {})}
            blocks = [{**e.metadata["block"], "text": (directory / e.file_path).read_text(encoding="utf-8"),
                       "vector": vector_rows.get(e.index_id)} for e in entries
                      if e.entry_type == "section" and e.metadata["library"]["document_id"] == doc["document_id"]]
            content = canonical_json({"document": doc, "blocks": blocks}).encode()
            objects[digest(content)] = content
            source = (library.root / "originals" / doc["source_sha256"] / ("source" + doc["extension"])).read_bytes()
            if digest(source) != doc["source_sha256"]:
                raise ValueError("原件完整性校验失败")
            objects[doc["source_sha256"]] = source
            docs.append({"document_id": doc["document_id"], "revision": doc["revision"], "content": digest(content), "source": doc["source_sha256"]})
        parent = self.record(body.parent)["manifest"] if body.parent else None
        if len(objects) > 2000 or sum(len(value) for value in objects.values()) > 200_000_000 or any(len(value) > 30_000_000 for value in objects.values()):
            raise ValueError("发行包超过大小或对象数量限制，请拆分资料集")
        manifest = {"format": "ndt-public-package-1", "application_schema": 1, "index_schema": 1,
                    "publisher": os.environ["NDT_KB_PUBLISHER"], "parent": body.parent,
                    "documents": docs, "deleted": deleted, "objects": {key: len(value) for key, value in objects.items()},
                    "test_summary": {key: value for key, value in test.items() if key != "results"}, "created_at": now_iso()}
        if library.store.state()["revision"] != test["policy_revision"]:
            raise GenerationConflict("打包期间许可或版本状态已变化，请重新评测")
        encoded = canonical_json(manifest).encode()
        private = Ed25519PrivateKey.from_private_bytes(base64.b64decode(Path(os.environ["NDT_KB_SIGNING_KEY_FILE"]).read_text().strip(), validate=True))
        record = {"manifest": manifest, "signature": base64.b64encode(private.sign(encoded)).decode()}
        package_id = digest(encoded)
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("manifest.json", canonical_json(record))
            for key, data in objects.items():
                self.save_object(key, data)
                if not parent or key not in parent["objects"]:
                    archive.writestr("objects/" + key, data)
        for suffix, payload in ((".json", canonical_json(record).encode()), (".zip", stream.getvalue())):
            try:
                write_snapshot_file(self.root / (package_id + suffix), payload)
            except FileExistsError:
                if self.record(package_id) != record:
                    raise GenerationConflict("同一知识包标识存在不同签名记录") from None
        library.event("package_prepared", {"package_id": package_id, "generation": generation, "parent": body.parent})
        result = {"package_id": package_id, "bytes": len(stream.getvalue()), "distributed": False}
        with library.db() as db:
            db.execute("INSERT OR IGNORE INTO library_package_exports VALUES (?,?,?)", (operation_key, request_hash, canonical_json(result)))
            saved = db.execute("SELECT * FROM library_package_exports WHERE key=?", (operation_key,)).fetchone()
            if saved["request_hash"] != request_hash:
                raise GenerationConflict("幂等键已用于其他发行包")
        return json.loads(saved["payload"])

    def verify(self, record):
        manifest = record["manifest"]
        if manifest.get("format") != "ndt-public-package-1" or manifest.get("application_schema") != 1 or manifest.get("index_schema") != 1:
            raise ValueError("知识包或索引格式不兼容")
        if not availability()["trust"]:
            raise ValueError("部署尚未配置信任的发行方")
        trusted = json.loads(Path(os.environ["NDT_KB_TRUST_FILE"]).read_text(encoding="utf-8"))
        key = trusted.get(manifest["publisher"])
        if not key:
            raise PermissionError("发行方不在当前信任清单")
        try:
            Ed25519PublicKey.from_public_bytes(base64.b64decode(key, validate=True)).verify(
                base64.b64decode(record["signature"], validate=True), canonical_json(manifest).encode())
        except (InvalidSignature, ValueError) as exc:
            raise PermissionError("知识包签名无效") from exc
        objects = manifest["objects"]
        if not isinstance(objects, dict) or len(objects) > 2000 or any(not re.fullmatch(SHA, key) or type(size) is not int or not 0 < size <= 30_000_000 for key, size in objects.items()):
            raise ValueError("知识包对象清单无效")
        if sum(objects.values()) > 200_000_000:
            raise ValueError("知识包超过200MB")
        if len(manifest["documents"]) > 1000 or len({d["document_id"] for d in manifest["documents"]}) != len(manifest["documents"]):
            raise ValueError("文档数量或身份无效")
        for doc in manifest["documents"]:
            if not re.fullmatch(DOC, doc["document_id"]) or not re.fullmatch(SHA, doc["revision"]) or doc["content"] not in objects or doc["source"] not in objects:
                raise ValueError("文档清单无效")
        if any(not re.fullmatch(DOC, value) for value in manifest["deleted"]):
            raise ValueError("删除清单无效")
        if {d["document_id"] for d in manifest["documents"]}.intersection(manifest["deleted"]):
            raise ValueError("文档同时出现在更新和删除清单")
        return manifest

    @library_writer
    def stage(self, data):
        with _package_lock:
            try:
                return self._stage(data)
            except (zipfile.BadZipFile, RuntimeError, KeyError, TypeError, AttributeError) as exc:
                raise ValueError("知识包结构或内容无效") from exc

    def _stage(self, data):
        if len(data) > 100_000_000:
            raise ValueError("压缩包超过100MB")
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            infos = archive.infolist()
            names = [item.filename for item in infos]
            if len(infos) > 2001 or len(set(names)) != len(names) or sum(item.file_size for item in infos) > 202_000_000:
                raise ValueError("知识包重复路径或解压限制不满足")
            if any(name != "manifest.json" and not re.fullmatch(r"objects/[a-f0-9]{64}", name) for name in names):
                raise ValueError("知识包包含非法路径")
            if archive.getinfo("manifest.json").file_size > 2_000_000:
                raise ValueError("清单过大")
            record = json.loads(archive.read("manifest.json"))
            manifest = self.verify(record)
            if manifest["parent"]:
                parent = self.record(manifest["parent"])
                self.verify(parent)
                if parent["manifest"]["publisher"] != manifest["publisher"]:
                    raise ValueError("父包发行方不匹配")
            if any(name.startswith("objects/") and name[8:] not in manifest["objects"] for name in names):
                raise ValueError("包内出现未签名对象")
            for key, size in manifest["objects"].items():
                payload = archive.read("objects/" + key) if "objects/" + key in names else self.object(key)
                if len(payload) != size:
                    raise ValueError("对象长度不匹配")
                self.save_object(key, payload)
        package_id = digest(canonical_json(manifest))
        path = self.root / (package_id + ".json")
        if not path.exists():
            write_snapshot_file(path, canonical_json(record).encode())
        return self.preview(package_id)

    def preview(self, package_id):
        manifest = self.verify(self.record(package_id))
        state = self.library.store.state()
        current = {d["document_id"]: d for d in self.library.documents(state["active"])}
        parent = self.record(manifest["parent"])["manifest"] if manifest["parent"] else {"documents": []}
        baseline = {d["document_id"]: d for d in parent["documents"]}
        changes = []
        for incoming in manifest["documents"] + [{"document_id": key, "revision": None} for key in manifest["deleted"]]:
            key = incoming["document_id"]
            local = current.get(key)
            prior = baseline.get(key)
            incoming_changed = incoming.get("content") != (prior or {}).get("content") or (incoming["revision"] is None and key not in parent.get("deleted", []))
            policy = self.library.store.policy(key) or {}
            with self.library.db() as db:
                edited = bool(db.execute("SELECT 1 FROM library_documents WHERE id=?", (key,)).fetchone())
            conflict = bool(incoming_changed and local and (local["revision"] != (prior or {}).get("revision") and local["revision"] != incoming["revision"] or edited)
                            or policy.get("deleted"))
            incoming_doc = json.loads(self.object(incoming["content"]))["document"] if incoming.get("content") else {}
            changes.append({"document_id": key, "title": local["title"] if local else str(incoming_doc.get("title", key))[:300], "current_revision": local["revision"] if local else None,
                            "incoming_revision": incoming["revision"], "conflict": conflict, "revoked": bool(policy.get("deleted")),
                            "current_source": local["source_sha256"] if local else None, "incoming_source": incoming.get("source"),
                            "current_method": local["method"] if local else None, "incoming_method": incoming_doc.get("method"),
                            "default_action": "keep" if local and not incoming_changed else "adopt"})
        if self.library.store.state()["revision"] != state["revision"]:
            raise GenerationConflict("冲突预览期间公共库已变化，请刷新")
        return {"package_id": package_id, "parent": manifest["parent"], "changes": changes,
                "expected_version": state["revision"], "activates": False}

    @library_writer
    def install(self, body, key):
        with _package_lock:
            return self._install(body, key)

    def _install(self, body, key):
        library = self.library
        request_hash = digest(body.model_dump_json())
        # Completed candidate builds are returned even if activation later changed the revision.
        with library.store.connect() as db:
            old = db.execute("SELECT id,status,request_hash FROM generations WHERE operation_key=?", ("package:" + key,)).fetchone()
        if old:
            if old["request_hash"] != request_hash:
                raise GenerationConflict("幂等键已用于其他安装")
            return {"generation": old["id"], "status": old["status"], "activates": False}
        preview = self.preview(body.package_id)
        if preview["expected_version"] != body.expected_version:
            raise GenerationConflict("公共库已变化，请重新查看安装冲突")
        changes = {c["document_id"]: c for c in preview["changes"]}
        if any(k not in changes or v not in {"keep", "adopt"} for k, v in body.choices.items()):
            raise ValueError("无效冲突选择")
        if any(c["conflict"] and c["document_id"] not in body.choices for c in changes.values()):
            raise GenerationConflict("请明确选择保留或采用冲突文档")
        manifest = self.verify(self.record(body.package_id))
        adopted = {k for k, c in changes.items() if body.choices.get(k, c["default_action"]) == "adopt" and not c["revoked"]}
        active, previous = library.store.entries()
        incoming = []
        from app.ndt.kb.enhancements import build_auxiliary, index_text, vector
        from deerflow.knowledge import embeddings
        for item in manifest["documents"]:
            if item["document_id"] not in adopted:
                continue
            payload = json.loads(self.object(item["content"]))
            doc = payload["document"]
            if any(doc[field] != item[target] for field, target in [("document_id", "document_id"), ("revision", "revision"), ("source_sha256", "source")]):
                raise ValueError("文档内容与清单不一致")
            doc["permissions"] = Permissions.model_validate(doc["permissions"]).model_dump()
            if not doc["permissions"]["store_full_text"] or not doc["permissions"]["export"] or doc["extension"] not in {".pdf", ".docx", ".txt", ".md", ".markdown"}:
                raise PermissionError("知识包许可或原件类型无效")
            if not library._allowed(doc, "store_full_text"):
                raise PermissionError("当前存储许可阻止安装此文档")
            if doc.get("semantic_signature") and doc["semantic_signature"] != embeddings.configured_embedding_signature():
                raise ValueError("向量模型不兼容，需要按本地配置重新构建")
            anchors = set()
            for block in payload["blocks"]:
                if not re.fullmatch(r"[a-f0-9]{24}:[1-9][0-9]*", block["anchor"]) or block["anchor"] in anchors or digest(block["text"]) != block["content_sha256"]:
                    raise ValueError("证据块完整性或锚点无效")
                anchors.add(block["anchor"])
            if not anchors:
                raise ValueError("知识包文档没有证据块")
            source_path = library.root / "originals" / doc["source_sha256"] / ("source" + doc["extension"])
            if not source_path.exists():
                write_snapshot_file(source_path, self.object(item["source"]))
            elif digest(source_path.read_bytes()) != doc["source_sha256"]:
                raise ValueError("已有原件完整性校验失败")
            incoming.append(payload)

        def builder(directory):
            output = []
            write_snapshot_file(directory / "retrieval.json", library.retrieval_settings(active).model_dump_json().encode())
            for entry in previous:
                if entry.metadata["library"]["document_id"] in adopted:
                    continue
                retained = entry.metadata["library"]
                if not (library.store.policy(retained["document_id"]) or {}).get("permissions", retained["permissions"]).get("store_full_text"):
                    raise PermissionError("现有文档存储许可已撤销")
                write_snapshot_file(directory / entry.file_path, (library.store.directory(active) / entry.file_path).read_bytes())
                output.append(entry)
            for payload in incoming:
                doc = payload["document"]
                doc_id = doc["document_id"]
                doc_path = f"derived/{doc_id}/document.json"
                write_snapshot_file(directory / doc_path, canonical_json(doc).encode())
                output.append(KnowledgeIndexEntry(index_id=doc_id, title=doc["title"], category=doc["document_type"], file_path=doc_path,
                                                 created_at=now_iso(), updated_at=now_iso(), metadata={"library": doc}))
                for block in payload["blocks"]:
                    from app.ndt.kb.chunking import index_context
                    index_title, summary = index_context(block)
                    name = block["anchor"].replace(":", "_")
                    path = f"derived/{doc_id}/{name}.md"
                    write_snapshot_file(directory / path, block["text"].encode())
                    entry = KnowledgeIndexEntry(index_id=doc_id + "_" + name, title=doc["title"] + " · " + index_title,
                        category=doc["document_type"], entry_type="section", file_path=path, source_anchor=block["anchor"],
                        summary=summary, document_type=doc["document_type"],
                        created_at=now_iso(), updated_at=now_iso(), metadata={"library": doc, "block": {k: v for k, v in block.items() if k not in {"text", "vector"}}})
                    output.append(entry)
                    if doc.get("semantic_signature") and block.get("enabled", True) and block.get("chunk_role") != "parent":
                        value = block.get("vector")
                        if not value or value["signature"] != doc["semantic_signature"]:
                            raise ValueError("知识包缺少兼容向量")
                        cache_key = digest(canonical_json([value["signature"], "ndt-context-1", index_text(entry, directory)]))
                        with library.db() as db:
                            db.execute("CREATE TABLE IF NOT EXISTS library_vectors (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                            db.execute("INSERT OR IGNORE INTO library_vectors VALUES (?,?)", (cache_key, canonical_json(vector(value["value"]))))
            build_auxiliary(library, directory, output)
            if library.store.state()["revision"] != body.expected_version:
                raise GenerationConflict("安装期间公共库已变化，请重新查看冲突")
            write_snapshot_file(directory / "package.json", canonical_json({"package_id": body.package_id, "base_revision": body.expected_version,
                                "deleted": [k for k in adopted if changes[k]["incoming_revision"] is None],
                                "restrictions": {p["document"]["document_id"]: {"permissions": p["document"]["permissions"],
                                    "status": {k: p["document"]["standard"].get(k) for k in ("status", "status_source", "status_checked_on")} if p["document"].get("standard") else {}} for p in incoming}}).encode())
            return output

        result = library.store.build("package:" + key, request_hash, builder, allow_empty=True)
        library.event("package_candidate", {**result, "package_id": body.package_id})
        return {**result, "activates": False}
