"""Verify and stage a portable standards database for later library publication."""

import hashlib
import json
import os
import re
import sqlite3
import zipfile
from collections import Counter, defaultdict
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote

DATABASE_NAME = "agent_knowledge.sqlite3"
MANIFEST_NAME = "manifest.json"
REQUIRES_ACTIVATION = "requires_activation"
CHUNK_SIZE = 1024 * 1024
MAX_DATABASE_BYTES = 1024 * CHUNK_SIZE
MAX_CHECKSUM_BYTES = 64 * 1024
SHA256 = re.compile(r"[a-f0-9]{64}")
RECORD_COLUMNS = (
    "row_id", "dataset_id", "kind", "record_key", "variant", "standard_id",
    "document_id", "clause_ref", "locator", "source_page", "source_dataset_id",
    "source_path", "text", "review_status", "artifact_path", "section", "ordinal",
    "record_json",
)
REQUIRED_TABLES = {
    "metadata", "datasets", "records", "files", "blobs", "image_locations", "replacement_scopes",
}
CLAUSES = """
    SELECT r.*, f.sha256 AS file_sha256, b.content IS NOT NULL AS original_available
    FROM records r
    LEFT JOIN files f ON f.dataset_id=r.source_dataset_id AND f.path=r.source_path
    LEFT JOIN blobs b ON b.sha256=f.sha256
    WHERE r.kind='clause'
"""


def _verify_archive(package: Path, destination: Path | None, expected_sha256: str | None = None) -> str:
    with zipfile.ZipFile(package) as archive:
        members = archive.namelist()
        if len(members) != len(set(members)) or not {DATABASE_NAME, "SHA256SUMS.txt"} <= set(members):
            raise ValueError("迁移包缺少数据库或校验清单，或存在重复文件名")
        checksum = archive.getinfo("SHA256SUMS.txt")
        database = archive.getinfo(DATABASE_NAME)
        if not 0 < database.file_size <= MAX_DATABASE_BYTES or not 0 < checksum.file_size <= MAX_CHECKSUM_BYTES:
            raise ValueError("迁移包数据库或校验清单超出大小限制")
        with archive.open(checksum) as stream:
            lines = stream.read(MAX_CHECKSUM_BYTES + 1).decode("utf-8-sig").splitlines()
        matches = [parts[0] for line in lines if len(parts := line.split(maxsplit=1)) == 2 and parts[1] == DATABASE_NAME]
        if len(matches) != 1 or not SHA256.fullmatch(matches[0]):
            raise ValueError("校验清单必须包含唯一有效的数据库 SHA-256")
        claimed_sha256 = matches[0]
        if expected_sha256 is not None and claimed_sha256 != expected_sha256:
            raise ValueError("迁移包数据库 SHA-256 与指定摘要不匹配")
        digest = hashlib.sha256()
        size = 0
        with archive.open(database) as source, (destination.open("xb") if destination is not None else nullcontext()) as target:
            while block := source.read(CHUNK_SIZE):
                size += len(block)
                if size > database.file_size:
                    raise ValueError("数据库解压大小超出清单记录")
                digest.update(block)
                if target is not None:
                    target.write(block)
        if size != database.file_size or digest.hexdigest() != claimed_sha256:
            raise ValueError("数据库长度或 SHA-256 校验失败")
    return claimed_sha256


def _filesystem_path(path: Path) -> Path:
    resolved = str(path.resolve())
    if os.name == "nt" and not resolved.startswith("\\\\?\\"):
        # As with the public library root, generated names can exceed MAX_PATH.
        resolved = "\\\\?\\UNC\\" + resolved[2:] if resolved.startswith("\\\\") else "\\\\?\\" + resolved
    return Path(resolved)


@contextmanager
def open_database(path: Path):
    """Read only the committed standalone file from an intake directory."""
    path = _filesystem_path(path)
    # Escape the prefix as part of the file path so SQLite retains it.
    uri = f"file:{quote(str(path), safe='')}" if os.name == "nt" else path.as_uri()
    uri += "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        yield db


def _clause_location(row: sqlite3.Row) -> dict:
    source = json.loads(row["record_json"])
    fields = {
        "clause_id": "record_key", "standard_id": "standard_id", "document_id": "document_id",
        "clause_locator": "locator", "source_page": "source_page",
        "source_file_path": "source_path", "text": "text",
    }
    if not isinstance(source, dict) or any(source.get(key) != row[column] for key, column in fields.items()):
        raise ValueError("条款正文或来源定位与记录字段不一致")
    source_hash = source.get("source_sha256")
    heading_path = source.get("heading_path", [])
    page_end = source.get("source_page_end")
    if (not isinstance(source_hash, str) or not SHA256.fullmatch(source_hash.lower())
            or source_hash.lower() != row["file_sha256"] or not row["source_dataset_id"]
            or not isinstance(row["text"], str) or not row["text"].strip() or not row["locator"]
            or type(row["source_page"]) is not int or row["source_page"] < 1
            or (page_end is not None and (type(page_end) is not int or page_end < row["source_page"]))
            or not isinstance(heading_path, list) or not all(isinstance(part, str) for part in heading_path)):
        raise ValueError("条款缺少有效正文、来源文件摘要或页码定位")
    return {
        **{key: row[key] for key in (
            "dataset_id", "record_key", "variant", "standard_id", "document_id", "locator",
            "source_page", "source_dataset_id", "source_path", "text", "review_status",
        )},
        "heading_path": heading_path,
        "chapter_id": source.get("chapter_id"),
        "chapter_title": source.get("chapter_title"),
        "professional_category": source.get("professional_category"),
        "source_page_end": page_end,
        "printed_page_label": source.get("printed_page_label"),
        "source_sha256": source_hash.lower(),
        "upstream_text_sha256": source.get("text_sha256"),
        "content_sha256": hashlib.sha256(row["text"].encode("utf-8")).hexdigest(),
        "original_available": bool(row["original_available"]),
    }


def locate_clause(db: sqlite3.Connection, *, dataset_id: str, record_key: str, variant: str) -> dict:
    """Resolve a qualified source identity in a previously verified corpus."""
    rows = db.execute(
        CLAUSES + " AND r.dataset_id=? AND r.record_key=? AND r.variant=? LIMIT 2",
        (dataset_id, record_key, variant),
    ).fetchall()
    if len(rows) != 1:
        raise ValueError("条款来源不存在或身份不唯一")
    return _clause_location(rows[0])


def _verify_records(db: sqlite3.Connection, metadata: dict) -> int:
    if tuple(row["name"] for row in db.execute("PRAGMA table_info(records)")) != RECORD_COLUMNS:
        raise ValueError("条款记录表与 v3 格式不符")
    counts = Counter()
    digest = hashlib.sha256()
    for row in db.execute("SELECT * FROM records ORDER BY row_id"):
        counts[f'{row["dataset_id"]}/{row["kind"]}'] += 1
        record = json.dumps(tuple(row), ensure_ascii=False, separators=(",", ":"))
        digest.update((record + "\n").encode("utf-8"))
    if counts != json.loads(metadata["record_counts"]) or digest.hexdigest() != metadata["record_sha256"]:
        raise ValueError("知识记录数量或指纹与导出清单不一致")
    return sum(counts.values())


def _verify_files(db: sqlite3.Connection, metadata: dict) -> dict:
    inventory = {f"{dataset}/{path}": digest for dataset, path, digest in db.execute(
        "SELECT dataset_id,path,sha256 FROM files"
    )}
    if inventory != json.loads(metadata["file_inventory"]):
        raise ValueError("文件清单与迁移包记录不一致")
    count = 0
    for rowid, expected, size in db.execute("SELECT rowid,sha256,size_bytes FROM blobs WHERE content IS NOT NULL"):
        with db.blobopen("blobs", "content", rowid, readonly=True) as blob:
            digest = hashlib.sha256()
            while block := blob.read(CHUNK_SIZE):
                digest.update(block)
            if len(blob) != size or digest.hexdigest() != expected:
                raise ValueError("嵌入图片长度或 SHA-256 校验失败")
        count += 1
    embedded = set()
    for path, digest in db.execute("""
        SELECT f.path,f.sha256 FROM files f JOIN blobs b ON b.sha256=f.sha256 WHERE b.content IS NOT NULL
    """):
        if Path(path).suffix.lower() not in {".jpg", ".jpeg"}:
            raise ValueError("v3 运行迁移包只能嵌入 JPEG 图片")
        embedded.add(digest)
    if len(embedded) != count:
        raise ValueError("存在未关联文件清单的嵌入图片")
    invalid_image = db.execute("""
        SELECT 1 FROM image_locations i
        LEFT JOIN files f ON f.dataset_id=i.dataset_id AND f.path=i.image_path
        LEFT JOIN blobs b ON b.sha256=i.sha256
        WHERE i.availability NOT IN ('available','missing_in_source')
            OR (i.availability='available' AND (b.content IS NULL OR f.sha256 IS NOT i.sha256))
        LIMIT 1
    """).fetchone()
    if invalid_image:
        raise ValueError("图片位置与文件清单不一致")
    return {
        "files": len(inventory),
        "verified_unique_images": count,
        "omitted_original_file_blobs": db.execute("SELECT count(*) FROM blobs WHERE content IS NULL").fetchone()[0],
        "image_locations": dict(db.execute("SELECT availability,count(*) FROM image_locations GROUP BY availability")),
    }


def _catalog(db: sqlite3.Connection) -> dict:
    layers = dict(db.execute("SELECT dataset_id,status FROM datasets ORDER BY dataset_id"))
    if layers.get("published") != "published_snapshot":
        raise ValueError("缺少上游 published 基线")
    standards = {}
    for standard_id, raw in db.execute("SELECT standard_id,record_json FROM records WHERE dataset_id='published' AND kind='standard'"):
        item = json.loads(raw)
        if (not isinstance(item, dict) or not standard_id or standard_id != item.get("standard_id")
                or standard_id in standards):
            raise ValueError("标准登记缺少有效身份或出现重复")
        standards[standard_id] = {
            "standard_id": standard_id, "title": item["standard_name"], "edition": item["year"],
            "upstream_status": item["version_status"], "verified_status": "unknown",
            "original_available": False, "clause_counts": {},
        }
    counts = defaultdict(Counter)
    identities = set()
    for row in db.execute(CLAUSES):
        dataset, standard = row["dataset_id"], row["standard_id"]
        identity = (dataset, row["record_key"], row["variant"])
        if (layers.get(dataset) not in {"published_snapshot", "candidate_not_published"}
                or (layers[dataset] == "published_snapshot" and dataset != "published")
                or standard not in standards or not row["record_key"] or identity in identities):
            raise ValueError("条款缺少有效数据层、标准登记或唯一身份")
        identities.add(identity)
        location = _clause_location(row)
        counts[dataset][standard] += 1
        standards[standard]["original_available"] |= location["original_available"]
    replacements = defaultdict(list)
    for dataset, standard in db.execute("SELECT dataset_id,standard_id FROM replacement_scopes WHERE kind='clause' ORDER BY 1,2"):
        if (layers.get(dataset) != "candidate_not_published"
                or standard not in counts[dataset] or standard not in counts["published"]):
            raise ValueError("候选整份替换范围缺少匹配的条款")
        replacements[dataset].append(standard)
    for standard, item in standards.items():
        item["clause_counts"] = {
            dataset: counts[dataset][standard] for dataset, status in layers.items()
            if status in {"published_snapshot", "candidate_not_published"}
        }
    return {
        "registered_standards": len(standards),
        "standards_with_published_body": len(counts["published"]),
        "published_clauses": sum(counts["published"].values()),
        "standards_with_original": sum(item["original_available"] for item in standards.values()),
        "layers": [
            {"dataset_id": dataset, "upstream_status": status, "clauses": sum(counts[dataset].values()),
             "standards_with_clauses": len(counts[dataset]), "replacement_standards": replacements[dataset]}
            for dataset, status in layers.items()
        ],
        "standards": [standards[key] for key in sorted(standards)],
    }


def _verify_database(path: Path, database_sha256: str) -> dict:
    with open_database(path) as db:
        tables = {row["name"] for row in db.execute("PRAGMA table_list") if row["schema"] == "main" and row["type"] == "table"}
        if db.execute("PRAGMA user_version").fetchone()[0] != 3 or not REQUIRED_TABLES <= tables:
            raise ValueError("不支持的迁移包数据库格式")
        if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("数据库完整性或外键校验失败")
        metadata = dict(db.execute("SELECT key,value FROM metadata"))
        if metadata.get("schema_version") != "3" or metadata.get("package_mode") != "agent_runtime":
            raise ValueError("仅支持 v3 agent_runtime 迁移包")
        source_release = json.loads(metadata["source_release"])
        if not isinstance(source_release, dict) or not source_release.get("release_id"):
            raise ValueError("迁移包缺少来源发布标识")
        return {
            "status": "verified", "activates": False, "schema_version": 3,
            "database_sha256": database_sha256, "database_bytes": path.stat().st_size,
            "source_release": source_release,
            "records": _verify_records(db, metadata),
            **_verify_files(db, metadata),
            **_catalog(db),
        }


def preview_package(package: Path, *, scratch_root: Path | None = None) -> dict:
    with TemporaryDirectory(prefix="ndt-standards-", dir=scratch_root) as temporary:
        database = Path(temporary) / DATABASE_NAME
        digest = _verify_archive(package, database)
        return _verify_database(database, digest)


def _sync_directory(path: Path) -> None:
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _existing_receipt(directory: Path, expected_sha256: str, expected: dict | None = None) -> dict:
    database = directory / DATABASE_NAME
    manifest = directory / MANIFEST_NAME
    if directory.is_symlink() or database.is_symlink() or manifest.is_symlink():
        raise ValueError("暂存目录包含链接")
    receipt = json.loads(manifest.read_text(encoding="utf-8"))
    with database.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if digest != expected_sha256:
        raise ValueError("现有暂存副本校验失败")
    if expected is None:
        expected = {**_verify_database(database, digest), "status": "staged", REQUIRES_ACTIVATION: True}
    legacy = {key: value for key, value in expected.items() if key != REQUIRES_ACTIVATION}
    if receipt != expected and receipt != legacy:
        raise ValueError("现有暂存副本校验失败")
    return receipt


def stage_package(package: Path, data_root: Path, expected_sha256: str) -> dict:
    """Commit a verified corpus directory without touching library generations."""
    expected_sha256 = expected_sha256.strip().lower()
    if not SHA256.fullmatch(expected_sha256):
        raise ValueError("指定的数据库 SHA-256 无效")
    corpora = _filesystem_path(data_root / "ndt_public" / "library" / "corpora")
    corpora.mkdir(parents=True, exist_ok=True)
    target = corpora / expected_sha256
    if target.exists() or target.is_symlink():
        _verify_archive(package, None, expected_sha256)
        return _existing_receipt(target, expected_sha256)
    with TemporaryDirectory(prefix=".intake-", dir=corpora) as temporary:
        directory = Path(temporary)
        database = directory / DATABASE_NAME
        digest = _verify_archive(package, database, expected_sha256)
        receipt = {**_verify_database(database, digest), "status": "staged", REQUIRES_ACTIVATION: True}
        if target.exists() or target.is_symlink():
            return _existing_receipt(target, digest, receipt)

        with database.open("r+b") as stream:
            os.fsync(stream.fileno())
        with (directory / MANIFEST_NAME).open("x", encoding="utf-8") as stream:
            json.dump(receipt, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        _sync_directory(directory)
        try:
            directory.rename(target)
        except OSError:
            # A second importer can finish while this one is verifying.
            if target.exists() or target.is_symlink():
                return _existing_receipt(target, digest, receipt)
            raise
        _sync_directory(corpora)
        return receipt
