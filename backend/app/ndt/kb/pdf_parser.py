"""Permission-gated reuse of the shared MinerU PDF-to-Markdown extractor."""
import json
import os
import re

from app.ndt.json_utils import canonical_json
from app.ndt.kb.recipes import digest, parse
from app.ndt.kb.library_lock import library_reader, lock_for
from deerflow.knowledge import extractors
from deerflow.knowledge.generations import write_snapshot_file


_active: set[tuple[str, str]] = set()


@library_reader
def parse_pdf(library, source, permission, existing=None, *, usage=None, recover=False):
    def authorize():
        if not permission.get("store_full_text") or not permission.get("external_parser"):
            raise PermissionError("请先确认允许将 PDF 原件发送至已配置的 MinerU 服务解析")
        if existing and not library._allowed(existing, "external_parser"):
            raise PermissionError("此文档当前未许可 MinerU 解析；请先更新文档权限")

    authorize()
    original = library.root / "originals" / source["source_sha256"] / "source.pdf"
    data = original.read_bytes()
    if digest(data) != source["source_sha256"]:
        raise ValueError("原件完整性校验失败")
    signature = digest(canonical_json({
        "adapter": "ndt-mineru-1", "extractor": extractors._EXTRACTOR_VERSION,
        "url": extractors._mineru_base_url(), "model": os.getenv("MINERU_MODEL_VERSION", "vlm"),
        "language": os.getenv("MINERU_LANGUAGE", "ch"),
    }))
    key = "mineru:" + digest(source["source_sha256"] + signature)
    directory = library.root / "parses" / "mineru" / key.removeprefix("mineru:")
    path = directory / "source.pdf"
    markdown_path = path.with_suffix(".pdf.mineru.md")

    # One scoped receipt per original/configuration, including interrupted calls.
    # A preview retry must never silently re-upload a PDF with unknown results.
    active_key = (str(library.root), key)
    with lock_for(library.root), library.db() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT payload FROM library_model_receipts WHERE key=?", (key,)).fetchone()
        receipt = json.loads(row[0]) if row else {}
        if receipt.get("state") == "succeeded":
            parsed = receipt["parsed"]
            if not markdown_path.is_file() or digest(markdown_path.read_text(encoding="utf-8-sig")) != parsed["text_sha256"]:
                raise ValueError("MinerU Markdown 缓存校验失败，请由管理员核验解析记录")
            return parsed
        if active_key in _active:
            raise ValueError("MinerU 解析正在进行，请稍后检查解析进度")
        if receipt.get("state") in {"running", "unknown"} and not recover:
            raise ValueError("MinerU 解析正在进行或结果待核验；请稍后重新预览，持续未完成时由管理员核验解析记录")
        batch_id = receipt.get("batch_id") if recover else None
        if recover and not batch_id:
            raise ValueError("此解析记录没有可核验的任务编号；不能自动重新上传，请联系管理员核验")
        if not os.getenv("MINERU_API_TOKEN", "").strip():
            raise ValueError("尚未配置 MinerU，请由管理员在设置中配置后重试")
        receipt = {**receipt, "state": "running"} if recover else {"state": "running", "stage": "starting"}
        db.execute("INSERT OR REPLACE INTO library_model_receipts VALUES (?,?)", (key, canonical_json(receipt)))
        db.commit()
        _active.add(active_key)

    def progress(stage, provider_batch_id):
        authorize()
        if not isinstance(provider_batch_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", provider_batch_id):
            raise ValueError("MinerU 任务编号无效")
        receipt.update(batch_id=provider_batch_id, stage=stage)
        with library.db() as db:
            db.execute("UPDATE library_model_receipts SET payload=? WHERE key=?", (canonical_json(receipt), key))

    try:
        if not path.exists():
            write_snapshot_file(path, data)
        if digest(path.read_bytes()) != source["source_sha256"]:
            raise ValueError("解析副本完整性校验失败")
        extracted = extractors.extract_pdf_text_with_metadata(path, strict_mineru=True, mineru_batch_id=batch_id, mineru_progress=progress)
        if usage is not None:
            usage["parser_requests"] += int(not extracted.cache_hit and not recover)
            usage["parser_recoveries"] = usage.get("parser_recoveries", 0) + int(recover)
        if extracted.parser != "pdf:mineru":
            raise ValueError("解析结果未使用 MinerU")
        parsed = parse(markdown_path, ".md")
        parsed.update(parser=extracted.parser, parser_signature=signature)
        receipt.update(state="succeeded", stage="cached", parsed=parsed)
    except extractors.MinerUParseFailed:
        receipt.update(state="failed", stage="failed")
        raise ValueError("MinerU 已确认解析失败，请检查文件后重新预览") from None
    except Exception:
        receipt["state"] = "unknown"
        # Provider errors can contain signed URLs or credentials; never echo them.
        raise ValueError("MinerU 解析未完成，结果待核验；请由管理员检查解析记录后再试") from None
    finally:
        try:
            with library.db() as db:
                db.execute("UPDATE library_model_receipts SET payload=? WHERE key=?", (canonical_json(receipt), key))
        finally:
            with lock_for(library.root):
                _active.discard(active_key)
    authorize()
    library.event("mineru_parse", {"source_sha256": source["source_sha256"], "parser_signature": signature,
                                   "cache_hit": extracted.cache_hit, "cost": None})
    return parsed
