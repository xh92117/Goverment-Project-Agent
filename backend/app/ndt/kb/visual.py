"""On-demand native PDF layout and optional local OCR, with source page proofs."""
import base64
import json
import os
from pathlib import Path

from app.ndt.json_utils import canonical_json
from app.ndt.kb.recipes import digest
from deerflow.knowledge.generations import write_snapshot_file


def inspect_pdf(library, source, parameters):
    import fitz
    if source["extension"] != ".pdf":
        raise ValueError("图文增强当前支持 PDF；请保留原件并转换为 PDF 后导入")
    ocr_version = []
    if parameters.ocr and os.getenv("TESSDATA_PREFIX"):
        for language in ("chi_sim", "eng"):
            trained = Path(os.environ["TESSDATA_PREFIX"]) / (language + ".traineddata")
            ocr_version.append(digest(trained.read_bytes()) if trained.is_file() else "missing:" + language)
    key = digest(canonical_json([source["source_sha256"], "pdf-layout-3", fitz.VersionBind,
                                parameters.pages, parameters.ocr, ocr_version]))
    cached = library.root / "visual-cache" / (key + ".json")
    if cached.is_file():
        parsed = json.loads(cached.read_text(encoding="utf-8"))
        library.event("visual_parse", {"source": source["source_sha256"], "reused_pages": len(parsed["pages"]), "ocr_calls": 0})
        return parsed
    pages, ocr_pages = [], []
    reused, ocr_calls = 0, 0
    with fitz.open(library.root / "originals" / source["source_sha256"] / "source.pdf") as pdf:
        selected = parameters.pages or list(range(1, len(pdf) + 1))
        if len(set(selected)) != len(selected) or any(p < 1 or p > len(pdf) for p in selected):
            raise ValueError("页面范围无效")
        for number in sorted(selected):
            page = pdf[number - 1]
            with fitz.open() as isolated:
                isolated.insert_pdf(pdf, from_page=number - 1, to_page=number - 1)
                page_hash = digest(isolated.tobytes(garbage=4, deflate=True, no_new_id=True))
            page_key = digest(canonical_json([page_hash, "pdf-layout-3", fitz.VersionBind, parameters.ocr, ocr_version]))
            page_cache = library.root / "visual-cache" / "pages" / (page_key + ".json")
            if page_cache.is_file():
                parsed_page = json.loads(page_cache.read_text(encoding="utf-8"))
                pages.append({**parsed_page, "page": number})
                if parsed_page["ocr"]:
                    ocr_pages.append(number)
                reused += 1
                continue
            textpage = None
            if len(page.get_text().strip()) < 20:
                if not parameters.ocr or not os.getenv("TESSDATA_PREFIX"):
                    raise ValueError(f"第 {number} 页缺少文字；需要部署本地 OCR 并启用按需识别")
                try:
                    textpage = page.get_textpage_ocr(language="chi_sim+eng", dpi=150, full=True)
                except RuntimeError as exc:
                    raise ValueError(f"第 {number} 页本地 OCR 不可用，请检查中英语言数据") from exc
                ocr_calls += 1
                ocr_pages.append(number)
            text = page.get_text(sort=True, textpage=textpage)
            regions = [{"bbox": list(block[:4]), "text": block[4], "order": index}
                       for index, block in enumerate(page.get_text("blocks", textpage=textpage)) if block[6] == 0]
            tables = []
            if textpage is None and page.get_drawings():
                tables = [{"bbox": list(table.bbox), "cells": table.extract(), "header": table.header.names}
                          for table in page.find_tables().tables]
            parsed_page = {"text": text, "bbox": list(page.rect), "regions": regions,
                           "tables": tables, "image_count": len(page.get_images()), "ocr": textpage is not None}
            try:
                write_snapshot_file(page_cache, canonical_json(parsed_page).encode())
            except FileExistsError:
                pass
            pages.append({**parsed_page, "page": number})
    parsed = {"pages": pages, "fields": [], "parser": "pdf-layout-3:" + fitz.VersionBind,
              "text_sha256": digest(canonical_json(pages)), "ocr_pages": ocr_pages,
              "visual_pages": len(pages), "vision_calls": 0, "cost": None}
    try:
        write_snapshot_file(cached, canonical_json(parsed).encode())
    except FileExistsError:
        pass
    library.event("visual_parse", {"source": source["source_sha256"], "parsed_pages": len(pages) - reused, "reused_pages": reused, "ocr_calls": ocr_calls})
    return parsed


def bind_locations(blocks, parsed):
    pages = {page["page"]: page for page in parsed["pages"]}
    for block in blocks:
        page = pages[block["page"]]
        normalized = "".join(block["text"].split())
        regions = [region for region in page["regions"] if "".join(region["text"].split()) in normalized]
        block["visual"] = {"page": block["page"], "bbox": page["bbox"], "regions": regions,
                           "tables": [table for table in page.get("tables", []) if any(
                               max(table["bbox"][0], region["bbox"][0]) < min(table["bbox"][2], region["bbox"][2]) and
                               max(table["bbox"][1], region["bbox"][1]) < min(table["bbox"][3], region["bbox"][3]) for region in regions)],
                           "location_precision": "regions" if regions else "page", "ocr": page["ocr"],
                           "image_count": page["image_count"], "requires_original_verification": True}


def page_image(library, reference, *, require_grant=True):
    import fitz
    evidence = library.read(reference, purpose="display", require_grant=require_grant)
    doc, location = evidence["metadata"], evidence["location"]
    if doc["extension"] != ".pdf" or not location.get("page"):
        raise ValueError("此证据没有 PDF 页面")
    path = library.root / "originals" / doc["source_sha256"] / "source.pdf"
    if digest(path.read_bytes()) != reference.source_sha256:
        raise ValueError("原件哈希不匹配")
    with fitz.open(path) as pdf:
        page = pdf[location["page"] - 1]
        scale = min(1.5, 1600 / max(page.rect.width, page.rect.height))
        png = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False).tobytes("png")
    return {"image": "data:image/png;base64," + base64.b64encode(png).decode(),
            "page": location["page"], "source_sha256": reference.source_sha256,
            "location": location.get("visual"), "derived_description": False}
