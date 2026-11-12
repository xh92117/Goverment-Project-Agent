"""Standards snapshots over the existing Knowledge entry and SQLite contracts."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from pathlib import Path
from typing import Literal

from app.ndt.json_utils import canonical_json
from app.ndt.kb.schemas import StandardImport, StandardLicense, StandardStatus, StatusUpdate
from deerflow.config.paths import get_paths
from deerflow.knowledge.generations import GenerationConflict, KnowledgeGenerations, write_snapshot_file
from deerflow.knowledge.schemas import KnowledgeIndexEntry
from deerflow.utils.time import now_iso

_HEADING = re.compile(
    r"^\s*(?:#{1,6}\s*)?(?P<number>\d+(?:\.\d+)*|[A-Z]\.\d+(?:\.\d+)*|附录\s*[A-Z]|Annex\s+[A-Z]|[表图]\s*[A-Z]?[.\-]?\d+(?:[.\-]\d+)*|(?:Table|Figure)\s+[A-Z]?[.\-]?\d+(?:[.\-]\d+)*)[ \t　]+(?P<title>\S.*)$", re.IGNORECASE
)


def standard_storage_root(owner: str, scope: str) -> Path:
    paths = get_paths()
    # Keep authoritative licensed content outside generic Knowledge, Project,
    # thread uploads and sandbox mounts. Public is an explicit shared namespace.
    return (paths.base_dir / "ndt_public" if scope == "public" else paths.user_dir(owner) / "ndt") / "standards"


def _json_bytes(value) -> bytes:
    return canonical_json(value).encode("utf-8")


def legacy_standard_metadata(entry: KnowledgeIndexEntry) -> dict:
    """Missing legacy provenance is unknown, never inferred from titles/dates."""
    return {"status": "unknown", "source_sha256": "unknown", "pages": "unknown", **entry.metadata.get("ndt", {})}


def _chunks(request: StandardImport) -> list[dict]:
    blocks = []
    current = None
    parent = None
    annex = None
    for page in request.pages:
        for line in page.text.splitlines(keepends=True):
            heading = _HEADING.match(line.rstrip("\r\n"))
            if heading or current is None:
                if current:
                    blocks.append(current)
                number = heading["number"].strip() if heading else None
                lower = (number or "").lower()
                kind = "table" if lower.startswith(("表", "table")) else "figure" if lower.startswith(("图", "figure")) else "annex" if lower.startswith(("附录", "annex")) else "clause" if number else "preamble"
                if kind == "annex":
                    annex = number
                    parent = None
                elif kind == "clause":
                    parent = number
                current = {"number": number, "kind": kind, "parent_clause": parent if kind in {"table", "figure"} else None, "annex": annex, "title": heading["title"] if heading else request.metadata.title, "lines": []}
            current["lines"].append((line, page.page))
        if current:
            current["lines"].append(("\n", page.page))
    if current:
        blocks.append(current)
    chunks = []
    for ordinal, block in enumerate(blocks):
        text = "".join(line for line, _ in block["lines"])
        spans = []
        cursor = 0
        for line, page in block["lines"]:
            spans.append((cursor, cursor + len(line), page))
            cursor += len(line)
        for part, offset in enumerate(range(0, len(text), request.chunk_chars)):
            body = text[offset : offset + request.chunk_chars]
            if body.strip():
                pages = [page for start, end, page in spans if start < offset + len(body) and end > offset]
                known = sorted({page for page in pages if page is not None})
                chunks.append(
                    {
                        **{key: value for key, value in block.items() if key != "lines"},
                        "ordinal": ordinal,
                        "part": part,
                        "pages": known,
                        "page_status": "known" if pages and all(page is not None for page in pages) else "unknown",
                        "text": body,
                    }
                )
    return chunks


class StandardsService:
    def __init__(self, *, owner: str, scope: Literal["private", "public"], public_write: bool = False):
        if not owner:
            raise PermissionError("Authenticated identity required")
        self.owner = owner
        self.scope = scope
        self.public_write = public_write
        self.store = KnowledgeGenerations(standard_storage_root(owner, scope))

    def _require_write(self) -> None:
        if self.scope == "public" and not self.public_write:
            raise PermissionError("Public standards writes require administrator authorization")

    def build(self, request: StandardImport, key: str) -> dict:
        self._require_write()
        digest = hashlib.sha256(_json_bytes(request.model_dump(mode="json"))).hexdigest()

        def builder(directory: Path) -> list[KnowledgeIndexEntry]:
            entries = []
            if request.base_generation:
                _, entries = self.store.entries(request.base_generation)
                if any(entry.entry_type == "section" and not self._license(entry.metadata["ndt"]).store_full_text for entry in entries):
                    raise PermissionError("The base generation contains text whose storage license was revoked")
                base = self.store.directory(request.base_generation)
                for folder in ("sources", "chunks"):
                    if (base / folder).exists():
                        shutil.copytree(base / folder, directory / folder)
            meta = request.metadata.model_dump(mode="json")
            standard_id = "std_" + hashlib.sha256(_json_bytes([meta["standard_number"], meta["edition"]])).hexdigest()[:32]
            if any(entry.metadata["ndt"]["standard_id"] == standard_id for entry in entries):
                raise GenerationConflict("This edition already exists; retain it and import a new edition")
            source = _json_bytes([page.model_dump(mode="json") for page in request.pages])
            source_hash = hashlib.sha256(source).hexdigest() if request.pages else "unknown"
            source_path = f"sources/{standard_id}.json"
            if request.pages:
                write_snapshot_file(directory / source_path, source)
            metadata = {**meta, "standard_id": standard_id, "source_sha256": source_hash, "source_format": "ndt-pages-v1", "ingested_by": self.owner}
            timestamp = now_iso()
            # Document entries are metadata only. Bodies are solely clause files.
            entries.append(KnowledgeIndexEntry(index_id=standard_id, title=meta["title"], category="ndt_standards", document_type="ndt_standard", file_path="", metadata={"ndt": metadata}, created_at=timestamp, updated_at=timestamp))
            chunks = _chunks(request)
            if request.pages and not chunks:
                raise ValueError("No clauses could be extracted")
            for chunk in chunks:
                chunk_id = f"{standard_id}_{chunk['ordinal']}_{chunk['part']}"
                path = f"chunks/{chunk_id}.txt"
                write_snapshot_file(directory / path, chunk["text"].encode("utf-8"))
                entries.append(
                    KnowledgeIndexEntry(
                        index_id=chunk_id,
                        title=chunk["title"],
                        entry_type="section",
                        category="ndt_standards",
                        document_type="ndt_clause",
                        file_path=path,
                        source_file_path=source_path,
                        source_anchor=chunk["number"],
                        methods=["impact_echo"],
                        metadata={"ndt": {**metadata, **{key: value for key, value in chunk.items() if key != "text"}, "content_sha256": hashlib.sha256(chunk["text"].encode()).hexdigest()}},
                        created_at=timestamp,
                        updated_at=timestamp,
                    )
                )
            return entries

        return self.store.build(f"{self.owner}:build:{key}", digest, builder)

    def activate(self, generation: str, *, expected_version: int, key: str) -> dict:
        self._require_write()
        return self.store.activate(generation, expected_version=expected_version, key=f"{self.owner}:activate:{key}")

    def catalog(self, generation: str | None = None) -> dict:
        state = self.store.state()
        pinned = generation or state["active"]
        _, entries = self.store.entries(pinned) if pinned else (None, [])
        versions = []
        for entry in entries:
            if entry.document_type != "ndt_standard":
                continue
            metadata = legacy_standard_metadata(entry)
            metadata["license"] = self._license(metadata).model_dump(mode="json")
            metadata["current_status"] = self.current_status(metadata)
            versions.append(metadata)
        return {**state, "generation": pinned, "scope": self.scope, "versions": versions, "generations": self.store.list()}

    def current_status(self, metadata: dict) -> dict:
        return self.store.policy("status:" + metadata["standard_id"]) or {key: metadata.get(key) for key in ("status", "status_source", "status_checked_on")}

    def get_version(self, standard_id: str, generation: str) -> dict:
        catalog = self.catalog(generation)
        metadata = next((item for item in catalog["versions"] if item["standard_id"] == standard_id), None)
        if metadata is None:
            raise KeyError(standard_id)
        return {"generation": catalog["generation"], "scope": self.scope, "metadata": metadata}

    def update_status(self, standard_id: str, request: StatusUpdate, *, key: str) -> dict:
        self._require_write()
        if not any(self._has_standard(standard_id, record["id"]) for record in self.store.list() if record["status"] == "ready"):
            raise KeyError(standard_id)
        status = StandardStatus.model_validate(request.model_dump(exclude={"expected_version"})).model_dump(mode="json")
        payload = {"operation": "status", "standard_id": standard_id, **request.model_dump(mode="json")}

        def update(connection):
            connection.execute("INSERT INTO policies VALUES (?,?) ON CONFLICT(resource_id) DO UPDATE SET policy=excluded.policy", ("status:" + standard_id, json.dumps(status)))
            return {"standard_id": standard_id, "current_status": status}

        return self.store.mutate(f"{self.owner}:status:{key}", payload, update)

    def _has_standard(self, standard_id: str, generation: str) -> bool:
        return any(entry.index_id == standard_id for entry in self.store.entries(generation)[1])

    def _license(self, metadata: dict) -> StandardLicense:
        original = StandardLicense(**metadata["license"])
        current = self.store.policy(metadata["standard_id"])
        if current is None:
            return original
        policy = StandardLicense(**current)
        values = policy.model_dump()
        for field in ("store_full_text", "display", "snippets", "export", "external_model", "external_embedding"):
            values[field] = getattr(original, field) and getattr(policy, field)
        values["snippet_chars"] = min(original.snippet_chars, policy.snippet_chars)
        return StandardLicense(**values)

    def clauses(self, standard_id: str, generation: str) -> dict:
        pinned, entries = self.store.entries(generation)
        if not any(entry.index_id == standard_id for entry in entries):
            raise KeyError(standard_id)
        # Titles can contain licensed clause text; this list exposes locators only.
        return {
            "generation": pinned,
            "clauses": [
                {"clause_id": entry.index_id, **{key: entry.metadata["ndt"].get(key) for key in ("number", "kind", "parent_clause", "annex", "pages", "page_status", "ordinal", "part")}}
                for entry in entries
                if entry.entry_type == "section" and entry.metadata["ndt"]["standard_id"] == standard_id
            ],
        }

    def read_clause(self, clause_id: str, generation: str, *, purpose: Literal["display", "snippets", "export", "external_model"] = "display") -> dict:
        if purpose not in {"display", "snippets", "export", "external_model"}:
            raise ValueError("Unsupported content use")
        pinned, entries = self.store.entries(generation)
        entry = next((item for item in entries if item.index_id == clause_id and item.entry_type == "section"), None)
        if entry is None:
            raise KeyError(clause_id)
        metadata = entry.metadata["ndt"]
        license = self._license(metadata)
        if not license.store_full_text or not getattr(license, purpose):
            raise PermissionError("This use is not authorized by the current source license")
        text = (self.store.directory(pinned) / entry.file_path).read_text(encoding="utf-8")
        if hashlib.sha256(text.encode()).hexdigest() != metadata["content_sha256"]:
            raise ValueError("Clause integrity check failed")
        if purpose == "snippets" or (self.scope == "public" and purpose == "external_model"):
            text = text[: license.snippet_chars]
        # Clause headings are licensed text too; do not leak an unbounded heading.
        safe_metadata = {key: value for key, value in metadata.items() if key != "title"}
        return {"generation": pinned, "scope": self.scope, "clause_id": clause_id, "metadata": {**safe_metadata, "license": license.model_dump()}, "content": text}

    def update_license(self, standard_id: str, license: StandardLicense, *, expected_version: int, key: str) -> dict:
        self._require_write()
        # Historical generations are retained; policies govern every read of them.
        found = False
        for record in self.store.list():
            if record["status"] == "ready":
                _, entries = self.store.entries(record["id"])
                found |= any(entry.index_id == standard_id for entry in entries)
        if not found:
            raise KeyError(standard_id)
        payload = {"operation": "license", "standard_id": standard_id, "license": license.model_dump(mode="json"), "expected_version": expected_version}

        def update(connection):
            connection.execute("INSERT INTO policies VALUES (?,?) ON CONFLICT(resource_id) DO UPDATE SET policy=excluded.policy", (standard_id, json.dumps(payload["license"])))
            return {"standard_id": standard_id, "license": payload["license"]}

        return self.store.mutate(f"{self.owner}:license:{key}", payload, update)
