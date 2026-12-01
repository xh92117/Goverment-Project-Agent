"""Local, source-preserving P1 recipes. No model or network calls."""
from __future__ import annotations

import hashlib
import re
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

from app.ndt.kb.library_schemas import BuildSelection, TemplateField
from deerflow.knowledge.extractors import _docx_paragraph_to_markdown, _paragraph_style

RECIPE_VERSION = "ndt-structure-2"
TYPES = {"standard": "标准与规程", "plan_template": "方案模板", "report_template": "报告模板", "reference": "技术参考资料"}
METHODS = [
    {"id": "chunks", "group": "RAG", "name": "RAG · 结构分块", "available": True,
     "defaults": {"chunk_strategy": "structure", "parent_target_tokens": 1200, "target_tokens": 400, "overlap_tokens": 0, "protect_tables": True},
     "steps": ["原文转 Markdown", "条款与表格保护", "结构定位", "关键词索引", "候选检查"]},
    {"id": "graph", "group": "Graph RAG", "name": "Graph RAG · 知识图谱", "available": True,
     "steps": ["上传文件", "三元组提取", "图谱存储", "建立索引"]},
    {"id": "llm_wiki", "group": "LLM Wiki", "name": "LLM Wiki · 知识页面", "available": True,
     "defaults": {"max_wiki_calls": 10}, "steps": ["保留原文", "模型整理主题页面", "绑定原文出处", "关联知识页面", "候选检查"]},
    {"id": "wiki", "group": "模板", "name": "模板编译", "available": True,
     "defaults": {"summary_chars": 200}, "steps": ["保留模板原件", "提取章节和字段", "确认来源", "编译页面与契约", "候选检查"]},
    {"id": "visual", "group": "其他方法", "name": "PDF 图文定位", "available": True,
     "steps": ["原生文字层", "按需本地 OCR", "页面与区域绑定", "证据索引", "原图核对"]},
    {"id": "semantic", "group": "其他方法", "name": "语义分段", "available": False, "reason": "模型分段与计量尚未接入"},
]
PLACEHOLDER = re.compile(r"\{\{\s*([^{}\n]{1,100}?)\s*\}\}|\$\{([^{}\n]{1,100})\}|【([^【】\n]{1,100})】")
NS = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}


def digest(value: str | bytes) -> str:
    return hashlib.sha256(value.encode() if isinstance(value, str) else value).hexdigest()


def _docx_text(root, notes):
    """Reuse heading rules while preserving table rows and footnote qualifiers."""
    def paragraph(node):
        parts = []
        for child in node.iter():
            tag = child.tag.rsplit("}", 1)[-1]
            if tag == "t":
                parts.append(child.text or "")
            elif tag in {"tab", "br"}:
                parts.append(" ")
            elif tag in {"footnoteReference", "endnoteReference"}:
                key = (tag.replace("Reference", ""), child.get(f"{{{NS['w']}}}id"))
                parts.append(" [注 " + str(key[1]) + "：" + notes.get(key, "原文注释待核对") + "]")
        return _docx_paragraph_to_markdown("".join(parts), _paragraph_style(node))

    def render(node):
        tag = node.tag.rsplit("}", 1)[-1]
        if tag == "p":
            return paragraph(node)
        if tag == "tbl":
            rows = [[" ".join(paragraph(p) for p in cell.findall(".//w:p", NS)).replace("|", "\\|")
                     for cell in row.findall("w:tc", NS)] for row in node.findall("w:tr", NS)]
            if not rows:
                return ""
            width = max(map(len, rows))
            rows = [row + [""] * (width - len(row)) for row in rows]
            lines = ["|" + "|".join(row) + "|" for row in rows]
            lines.insert(1, "|" + "|".join(["---"] * width) + "|")
            return "\n".join(lines)
        return "\n\n".join(filter(None, (render(child) for child in node)))
    body = root.find("w:body", NS)
    if body is None:
        raise ValueError("DOCX 缺少正文")
    return render(body)


def parse(path: Path, extension: str) -> dict:
    fields = []
    sparse = []
    if extension == ".pdf":
        import fitz
        with fitz.open(path) as pdf:
            if pdf.page_count > 1000:
                raise ValueError("文件超过1000页")
            if pdf.needs_pass or not pdf.page_count:
                raise ValueError("请上传未加密且包含页面的 PDF")
            # Defer remote parsing until the build selection carries permission.
            return {"pages": [], "fields": [], "parser": "pdf:pending-mineru",
                    "page_count": pdf.page_count, "text_sha256": digest(""), "sparse_pages": []}
    elif extension == ".docx":
        with zipfile.ZipFile(path) as archive:
            if sum(item.file_size for item in archive.infolist()) > 100_000_000:
                raise ValueError("DOCX 解压内容过大")
            xml = ET.fromstring(archive.read("word/document.xml"))
            notes = {}
            for kind in ("footnote", "endnote"):
                name = "word/" + kind + "s.xml"
                if name in archive.namelist():
                    for note in ET.fromstring(archive.read(name)):
                        notes[(kind, note.get(f"{{{NS['w']}}}id"))] = "".join(note.itertext())
        text = _docx_text(xml, notes)
        for control in xml.findall(".//w:sdt", NS):
            tag = control.find("w:sdtPr/w:tag", NS)
            alias = control.find("w:sdtPr/w:alias", NS)
            node = tag if tag is not None else alias
            name = node.get(f"{{{NS['w']}}}val", "") if node is not None else ""
            if name:
                fields.append({"name": name[:100], "anchor": "内容控件:" + name[:100]})
        pages = [{"page": None, "text": text}]
    else:
        pages = [{"page": None, "text": path.read_text(encoding="utf-8-sig")}]
    text = "\n".join(page["text"] for page in pages)
    if (not text.strip() and not sparse) or len(text) > 2_000_000:
        raise ValueError("无法提取文字，或正文超过200万字符")
    for match in PLACEHOLDER.finditer(text):
        name = next(value.strip() for value in match.groups() if value is not None)
        fields.append({"name": name, "anchor": "占位符:" + name})
    fields = list({field["name"]: field for field in fields}.values())
    return {"pages": pages, "fields": [TemplateField(**field).model_dump() for field in fields],
            "parser": "local:" + extension, "text_sha256": digest(text), "sparse_pages": sparse}


def recommend(parsed: dict) -> dict:
    text = "\n".join(page["text"] for page in parsed["pages"])
    from app.ndt.kb.chunking import heading
    headings = any(heading(line) for line in text.splitlines())
    template = bool(parsed["fields"])
    kind = "report_template" if template and "报告" in text[:1000] else "plan_template" if template else "reference"
    return {"document_type": kind, "method": "visual" if parsed.get("sparse_pages") else "wiki" if template else "chunks",
            "reason": "PDF 经 MinerU 转为 Markdown 后分块" if parsed["parser"] == "pdf:pending-mineru" else "页面缺字，需要本地 OCR" if parsed.get("sparse_pages") else "检测到明确模板字段，请确认用途" if template else "采用文字与结构分块；资料类型待确认",
            "parameters": {"target_tokens": 400, "overlap_tokens": 0 if headings else 40, "protect_tables": True, "summary_chars": 200},
            "rule_version": RECIPE_VERSION}


def chunks(parsed: dict, selection: BuildSelection) -> list[dict]:
    if getattr(selection, "method", "chunks") == "graph":
        # Graph evidence follows original pages, not the RAG chunk recipe.
        from app.ndt.kb.chunking import _identify, heading, tokens
        sources = []
        for page in parsed["pages"]:
            text = page["text"]
            boundaries = [(0, f"第 {page['page']} 页" if page['page'] else "原文", None)]
            if selection.parameters.graph_extraction == "references":
                # Citation mode needs original chapter locations, never token-sized chunks.
                for line in re.finditer(r"[^\n]+", text):
                    label = heading(line[0])
                    if label:
                        boundaries.append((line.start(), label[0], label[2]))
            for index, (start, title, clause) in enumerate(boundaries):
                end = boundaries[index + 1][0] if index + 1 < len(boundaries) else len(text)
                body = text[start:end].rstrip()
                if not body.strip():
                    continue
                sources.append({"anchor": f"source:{page['page']}:{index}", "title": title,
                    "page": page["page"], "text": body, "chunk_role": "source",
                    "source_start": start, "source_end": start + len(body),
                    "content_sha256": digest(body), "token_estimate": tokens(body),
                    "references": [], "clause_number": clause,
                    "parent": clause.rsplit(".", 1)[0] if clause and "." in clause else None})
        return _identify(sources)
    from app.ndt.kb.chunking import structure_chunks
    return structure_chunks(parsed, selection.parameters)


def compile_template(parsed: dict, selection: BuildSelection, blocks: list[dict]) -> dict | None:
    if selection.method != "wiki":
        return None
    detected = {field["name"]: field for field in parsed["fields"]}
    fields = selection.fields or [TemplateField(**field) for field in parsed["fields"]]
    for field in fields:
        if field.name not in detected and not any(field.name in block["text"] for block in blocks):
            raise ValueError(f"字段缺少原文来源：{field.name}")
        if field.source != "manual" and not field.source_key:
            raise ValueError(f"字段需要来源键：{field.name}")
        field.anchor = detected[field.name]["anchor"] if field.name in detected else next(block["anchor"] for block in blocks if field.name in block["text"])
    return {"purpose": selection.document_type, "mode": "fillable" if fields else "section_reference",
            "sections": list(dict.fromkeys(block["title"] for block in blocks)),
            "fields": [field.model_dump() for field in fields], "confirmed": selection.confirmed,
            "summary": "；".join(dict.fromkeys(block["title"] for block in blocks))[:selection.parameters.summary_chars],
            "citation_mode": "fixed_revision", "examples_are_facts": False}
