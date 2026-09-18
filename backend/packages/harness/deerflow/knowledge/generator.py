"""Build LLM-Wiki index entries from a folder-based knowledge base."""

from __future__ import annotations

import hashlib
import logging
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from deerflow.config import get_app_config
from deerflow.config.business_config import legacy_declaration_enabled
from deerflow.config.knowledge_retrieval_config import KnowledgeChunkingConfig
from deerflow.knowledge.content_store import rewrite_markdown_asset_links
from deerflow.knowledge.extractors import extract_text_with_metadata
from deerflow.knowledge.ndt_materials import DOCUMENT_TYPES, SECTION_RULES
from deerflow.knowledge.quality import evaluate_knowledge_build_quality
from deerflow.knowledge.schemas import (
    KnowledgeIndexBuildRequest,
    KnowledgeIndexBuildResponse,
    KnowledgeIndexEntry,
    KnowledgeIndexEntryCreate,
    KnowledgeIndexSection,
)
from deerflow.knowledge.semantic_chunking import (
    KnowledgeChunkingSection,
    KnowledgeChunkingUnit,
    KnowledgeChunkRange,
    KnowledgeSemanticChunkPlanner,
)
from deerflow.knowledge.sqlite_index import sqlite_knowledge_index_path, sqlite_knowledge_index_stats
from deerflow.knowledge.storage import (
    _knowledge_root_path,
    backup_knowledge_index,
    get_knowledge_storage,
)
from deerflow.utils.time import now_iso

logger = logging.getLogger(__name__)
KnowledgeBuildProgressCallback = Callable[[str, int, int, float, str], None]

_MARKDOWN_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_ZH_SECTION_HEADING_RE = re.compile(r"^（[一二三四五六七八九十]+）")
_DECIMAL_HEADING_RE = re.compile(r"^(\d+(?:\.\d+)+)\s+")
_SIMPLE_DOT_HEADING_RE = re.compile(r"^\d+\.\S+")
_TOP_NUMBER_HEADING_RE = re.compile(r"^\d+(?:[．、]|\s+)")
_CHAPTER_HEADING_RE = re.compile(r"^第\s*[一二三四五六七八九十百\d]+\s*[章节篇部]")
_LOCAL_LIST_HEADING_RE = re.compile(r"^\d+\s*[）)]")
_SUPPORTED_TEXT_EXTENSIONS = {".md", ".markdown", ".txt", ".docx", ".pdf", ".xlsx", ".xls", ".csv", ".tsv"}
_SOURCE_FORMAT_PRIORITY = {
    ".pdf": 50,
    ".docx": 40,
    ".xlsx": 35,
    ".xls": 35,
    ".md": 30,
    ".markdown": 30,
    ".csv": 25,
    ".tsv": 25,
    ".txt": 20,
}
_INDEXER_VERSION = "7"
_CATEGORY_ALIASES = {
    "policy_guides": "政策指南",
    "templates": "报告模板",
    "inspection_plans": "检测方案",
    "report_templates": "报告模板",
    "instruments": "仪器与校准",
    "field_records": "现场记录",
    "measurement_layouts": "测点图",
    "method_materials": "方法资料",
    "inspection_cases": "历史检测案例",
    "historical": "历史申报书",
    "achievements": "团队成果",
    "foundations": "已有研究基础",
    "budget_rules": "预算依据",
    "application_templates": "申报书模板",
    "historical_proposals": "历史申报书",
    "research_foundations": "已有研究基础",
    "team_achievements": "团队成果",
    "literature_materials": "国内外研究现状",
}
_SOURCE_FILE_WARNING_THRESHOLD = 300
_INDEX_ENTRY_WARNING_THRESHOLD = 1000
_INDEX_JSON_BYTES_WARNING_THRESHOLD = 5 * 1024 * 1024
_BUILD_SECONDS_WARNING_THRESHOLD = 60.0
_MAX_PARENT_SUMMARY_CHARS = 900
_GENERIC_TITLES = {"报告正文", "正文", "申报书", "项目申报书"}
_LOW_VALUE_EXACT_HEADINGS = {
    "封面",
    "研究报告",
    "报告名称",
    "主持单位",
    "编制单位",
    "编制时间",
    "目录",
    "插图清单",
    "附图清单",
    "附表清单",
    "表格清单",
    "图目录",
    "表目录",
}
_LOW_VALUE_HEADING_MARKERS = (
    "插图清单",
    "附图清单",
    "附表清单",
    "表格清单",
    "图目录",
    "表目录",
)
_GENERATED_CHUNKS_DIR = "资料章节分块"
_LEGACY_GENERATED_CHUNKS_DIRS = {"按申报章节", "申报书章节分块"}
_IGNORED_SCAN_PARTS = {"_incoming", ".assets", _GENERATED_CHUNKS_DIR, ".index_versions", *_LEGACY_GENERATED_CHUNKS_DIRS}
_TOC_DOT_LEADER_RE = re.compile(r".{2,}(?:\.{2,}|…{2,}|·{2,}|-{2,})\s*\d+\s*$")
_TOC_NUMBERED_PAGE_RE = re.compile(r"^\d+(?:\.\d+)*\s+\S.{2,}\s+\d+\s*$")
_YEAR_RE = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")
_AUTHORITY_RE = re.compile(
    r"([\u4e00-\u9fff]{2,30}(?:人民政府|自然科学基金委员会|基金委员会|科学技术厅|科技厅|科技局|"
    r"发展和改革委员会|财政厅|工业和信息化厅|教育厅))"
)

_LEGACY_SECTION_RULES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("domestic_foreign_status", "国内外研究现状", ("国内外研究现状", "国内研究现状", "国外研究现状", "研究现状", "发展动态", "发展趋势")),
    ("research_content", "主要研究内容", ("研究内容", "研究目标", "拟解决的关键科学问题", "关键科学问题", "研究任务")),
    ("technical_solution", "技术方案", ("技术方案", "实施方案", "研究方案", "试验方案", "验证方案")),
    ("technical_route", "技术路线", ("技术路线", "路线图", "技术路径")),
    ("innovation_points", "创新点", ("创新点", "创新之处", "特色与创新")),
    ("research_basis", "已有研究基础", ("研究基础", "工作基础", "前期基础", "已有基础")),
    ("expected_outputs", "预期成果", ("预期成果", "考核指标", "成果形式")),
    ("team_achievements", "团队成果", ("团队成果", "论文", "专利", "软著", "获奖", "代表性成果")),
    ("budget_basis", "预算依据", ("预算", "经费", "预算说明", "经费预算")),
    ("application_requirements", "申报条件与要求", ("申报条件", "申报要求", "申请条件", "申报资格", "申报对象")),
    ("references", "参考文献与标准", ("参考文献", "标准", "规范", "指南", "管理办法")),
    ("background_significance", "立项依据与研究意义", ("立项依据", "研究意义", "背景", "科学意义", "应用前景")),
)


def _proposal_section_rules():
    return SECTION_RULES + (_LEGACY_SECTION_RULES if legacy_declaration_enabled() else ())


def _infer_document_type(category: str, title: str, relative_path: str) -> str | None:
    if category in DOCUMENT_TYPES:
        return DOCUMENT_TYPES[category]
    if not legacy_declaration_enabled():
        return None
    text = f"{category} {title} {relative_path}".casefold()
    rules = (
        ("application_notice", ("申报通知", "组织申报", "征集通知", "通知")),
        ("application_guide", ("申报指南", "项目指南", "指南")),
        ("application_template", ("申报书模板", "申请书模板", "填报模板")),
        ("budget_rule", ("预算依据", "预算规则", "经费管理", "资金管理", "预算")),
        ("management_rule", ("管理办法", "实施细则", "管理规定")),
        ("historical_proposal", ("历史申报书", "申报案例", "申请书")),
        ("team_achievement", ("团队成果", "专利", "论文", "获奖")),
        ("research_foundation", ("已有研究基础", "研究基础", "前期基础")),
    )
    for document_type, markers in rules:
        if any(marker.casefold() in text for marker in markers):
            return document_type
    return None


def _infer_document_metadata(
    *,
    category: str,
    title: str,
    relative_path: str,
    content: str,
) -> tuple[str | None, str | None, int | None]:
    header = f"{title}\n{relative_path}\n{content[:3000]}"
    authority_match = _AUTHORITY_RE.search(header)
    year_match = _YEAR_RE.search(f"{title}\n{relative_path}\n{content[:1200]}")
    return (
        authority_match.group(1) if authority_match else None,
        _infer_document_type(category, title, relative_path),
        int(year_match.group(1)) if year_match else None,
    )


_TECHNICAL_TERM_PATTERNS: tuple[str, ...] = (
    "Hertz",
    "Vesic",
    "落球",
    "路基",
    "填方材料",
    "压实度",
    "回弹模量",
    "变形模量",
    "动回弹模量",
    "连续压实",
    "弯沉",
    "载荷板",
    "瑞雷波",
    "岩土",
    "质量评估",
    "现场检测",
)

_METHOD_PATTERNS: tuple[str, ...] = (
    "理论建模",
    "现场检测",
    "试验验证",
    "对比验证",
    "数值模拟",
    "算法",
    "模型",
    "装备",
    "评估方法",
    "检测技术",
)

_RESEARCH_OBJECT_PATTERNS: tuple[str, ...] = (
    "路基",
    "填方材料",
    "岩土材料",
    "路面",
    "施工质量",
    "公路",
    "铁路",
)

_NOISY_KEYWORDS = {
    "image",
    "images",
    "jpg",
    "jpeg",
    "png",
    "details",
    "summary",
    "natural_image",
    "text_image",
    "flowchart",
    "mermaid",
    "close",
    "with",
    "visible",
    "text",
    "symbols",
    "mathrm",
    "mathbf",
    "begin",
    "end",
}

_ALLOWED_ASCII_KEYWORDS = {
    "hertz",
    "vesic",
    "abaqus",
    "python",
    "pycharm",
    "ann",
    "ict",
    "fwd",
    "k30",
    "vcv",
    "cev",
    "thornton",
}


@dataclass(frozen=True)
class _StructuredHeadingBlock:
    level: int
    heading: str
    block: str
    own_content: str
    heading_path: tuple[str, ...]
    child_headings: tuple[str, ...] = field(default_factory=tuple)

    @property
    def has_children(self) -> bool:
        return bool(self.child_headings)


@dataclass(frozen=True)
class _SemanticChunkCandidate:
    level: int
    heading: str
    content: str
    proposal_sections: tuple[str, ...]
    chunk_kind: str
    content_role: str
    heading_path: tuple[str, ...]
    chunk_order: int
    source_anchor: str
    source_anchors: tuple[str, ...] = field(default_factory=tuple)
    chunking_strategy: str = "rules"
    chunking_model: str | None = None
    semantic_keywords: tuple[str, ...] = field(default_factory=tuple)
    semantic_technical_terms: tuple[str, ...] = field(default_factory=tuple)
    semantic_methods: tuple[str, ...] = field(default_factory=tuple)
    semantic_research_objects: tuple[str, ...] = field(default_factory=tuple)
    atomic_short: bool = False


@dataclass(frozen=True)
class _ChunkRelations:
    chunk_id: str
    chunk_group_id: str
    chunk_sequence: int
    chunk_count: int
    previous_chunk_id: str | None
    next_chunk_id: str | None
    related_chunk_ids: tuple[str, ...]
    document_previous_chunk_id: str | None
    document_next_chunk_id: str | None


def _resolve_folder(folder_path: str, *, user_id: str | None = None) -> Path:
    raw = Path(folder_path)
    if raw.is_absolute():
        raise ValueError("folder_path must be relative to the knowledge-base root.")
    root = _knowledge_root_path(user_id=user_id)
    resolved = (root / raw).resolve()
    try:
        resolved.relative_to(root)
    except ValueError:
        raise ValueError("Access denied: path traversal detected.") from None
    return resolved


def _relative_to_root(path: Path, *, user_id: str | None = None) -> str:
    root = _knowledge_root_path(user_id=user_id)
    return path.resolve().relative_to(root).as_posix()


def _iter_source_files(folder: Path, request: KnowledgeIndexBuildRequest) -> list[Path]:
    extensions = {ext.lower() if ext.startswith(".") else f".{ext.lower()}" for ext in request.include_extensions}
    if not extensions:
        extensions = _SUPPORTED_TEXT_EXTENSIONS

    pattern = "**/*" if request.recursive else "*"
    files = [
        path
        for path in folder.glob(pattern)
        if path.is_file()
        and path.suffix.lower() in extensions
        and not any(part.startswith(".") for part in path.relative_to(folder).parts)
        and not any(part in _IGNORED_SCAN_PARTS for part in path.relative_to(folder).parts)
        and not path.name.lower().endswith(".mineru.md")
        and path.relative_to(folder).as_posix().lower() != "readme.md"
    ]
    files.sort(key=lambda path: path.as_posix())
    return files[: request.max_files]


def _deduplicate_source_files(files: list[Path], folder: Path) -> tuple[list[Path], list[Path]]:
    """Prefer the best source format for the same file stem in the same folder."""

    selected_by_key: dict[tuple[str, str], Path] = {}
    duplicates: list[Path] = []
    for path in files:
        relative_parent = path.parent.resolve().relative_to(folder.resolve()).as_posix()
        key = (relative_parent, path.stem.casefold())
        current = selected_by_key.get(key)
        if current is None:
            selected_by_key[key] = path
            continue

        current_priority = _SOURCE_FORMAT_PRIORITY.get(current.suffix.lower(), 0)
        next_priority = _SOURCE_FORMAT_PRIORITY.get(path.suffix.lower(), 0)
        if next_priority > current_priority:
            duplicates.append(current)
            selected_by_key[key] = path
        else:
            duplicates.append(path)

    selected = sorted(selected_by_key.values(), key=lambda path: path.as_posix())
    duplicates.sort(key=lambda path: path.as_posix())
    return selected, duplicates


def _file_fingerprint(path: Path) -> dict[str, object]:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)
    stat = path.stat()
    return {
        "source_sha256": digest.hexdigest(),
        "source_mtime_ns": stat.st_mtime_ns,
        "source_size": stat.st_size,
        "indexer_version": _INDEXER_VERSION,
    }


def _source_metadata_matches(entry: KnowledgeIndexEntry, fingerprint: dict[str, object]) -> bool:
    metadata = entry.metadata or {}
    return all(metadata.get(key) == value for key, value in fingerprint.items())


def _entries_for_source(entries: list[KnowledgeIndexEntry], source_relative_path: str) -> list[KnowledgeIndexEntry]:
    return [entry for entry in entries if _source_file_for_entry(entry) == source_relative_path or entry.file_path == source_relative_path or entry.source_file_path == source_relative_path]


def _source_entries_complete(root: Path, entries: list[KnowledgeIndexEntry]) -> bool:
    if not entries:
        return False
    for entry in entries:
        if entry.file_path.startswith(f"{_GENERATED_CHUNKS_DIR}/") and not (root / entry.file_path).exists():
            return False
        if entry.chunk_file_path and not (root / entry.chunk_file_path).exists():
            return False
    return True


def _extract_headings(content: str) -> list[tuple[int, str]]:
    return [(level, heading) for level, heading, _ in _normalized_heading_entries(content)]


def _infer_heading_level(heading: str, markdown_level: int) -> int:
    if _CHAPTER_HEADING_RE.match(heading):
        return 1
    if _ZH_SECTION_HEADING_RE.match(heading):
        return 1
    decimal = _DECIMAL_HEADING_RE.match(heading)
    if decimal:
        return min(decimal.group(1).count(".") + 1, 6)
    if _SIMPLE_DOT_HEADING_RE.match(heading):
        return max(markdown_level + 1, 3)
    if _TOP_NUMBER_HEADING_RE.match(heading):
        return 1
    return markdown_level


def _has_document_title_root(raw_headings: list[tuple[int, str, int]]) -> bool:
    if not raw_headings:
        return False
    markdown_level, heading, _ = raw_headings[0]
    if markdown_level != 1:
        return False
    return not (_CHAPTER_HEADING_RE.match(heading) or _DECIMAL_HEADING_RE.match(heading) or _TOP_NUMBER_HEADING_RE.match(heading))


def _normalized_heading_entries(content: str) -> list[tuple[int, str, int]]:
    """Repair common flat MinerU heading levels from document numbering."""

    raw_headings: list[tuple[int, str, int]] = []
    for index, line in enumerate(content.splitlines()):
        match = _MARKDOWN_HEADING_RE.match(line)
        if match:
            raw_headings.append((len(match.group(1)), match.group(2).strip(), index))

    title_offset = 1 if _has_document_title_root(raw_headings) else 0
    normalized: list[tuple[int, str, int]] = []
    previous_level = 1
    for position, (markdown_level, heading, index) in enumerate(raw_headings):
        if position == 0 and title_offset:
            level = 1
        elif _CHAPTER_HEADING_RE.match(heading):
            level = 1 + title_offset
        elif decimal := _DECIMAL_HEADING_RE.match(heading):
            level = decimal.group(1).count(".") + 1 + title_offset
        elif _TOP_NUMBER_HEADING_RE.match(heading):
            level = 1 + title_offset
        elif _ZH_SECTION_HEADING_RE.match(heading):
            level = 1 + title_offset
        elif _LOCAL_LIST_HEADING_RE.match(heading) or _SIMPLE_DOT_HEADING_RE.match(heading):
            level = previous_level + 1
        elif title_offset and markdown_level == 1:
            level = 2
        else:
            level = markdown_level
        level = min(max(level, 1), 6)
        normalized.append((level, heading, index))
        previous_level = level
    return normalized


def _extract_heading_blocks(content: str) -> list[tuple[int, str, str]]:
    """Return markdown heading blocks as (level, heading, content)."""

    lines = content.splitlines()
    headings = _normalized_heading_entries(content)

    blocks: list[tuple[int, str, str]] = []
    for offset, (level, heading, start) in enumerate(headings):
        end = len(lines)
        for next_level, _, next_start in headings[offset + 1 :]:
            if next_level <= level:
                end = next_start
                break
        block = "\n".join(lines[start:end]).strip()
        if block:
            blocks.append((level, heading, block))
    return blocks


def _structured_heading_blocks(content: str) -> list[_StructuredHeadingBlock]:
    lines = content.splitlines()
    headings: list[tuple[int, str, int, tuple[str, ...]]] = []
    stack: list[tuple[int, str]] = []

    for level, heading, index in _normalized_heading_entries(content):
        while stack and stack[-1][0] >= level:
            stack.pop()
        heading_path = tuple([item[1] for item in stack] + [heading])
        headings.append((level, heading, index, heading_path))
        stack.append((level, heading))

    blocks: list[_StructuredHeadingBlock] = []
    for offset, (level, heading, start, heading_path) in enumerate(headings):
        end = len(lines)
        first_child_start: int | None = None
        child_headings: list[str] = []
        for next_level, next_heading, next_start, _ in headings[offset + 1 :]:
            if next_level <= level:
                end = next_start
                break
            if first_child_start is None:
                first_child_start = next_start
            if next_level == level + 1:
                child_headings.append(next_heading)

        own_end = first_child_start if first_child_start is not None else end
        block = "\n".join(lines[start:end]).strip()
        own_content = "\n".join(lines[start:own_end]).strip()
        if block:
            blocks.append(
                _StructuredHeadingBlock(
                    level=level,
                    heading=heading,
                    block=block,
                    own_content=own_content,
                    heading_path=heading_path,
                    child_headings=tuple(child_headings),
                )
            )
    return blocks


def _proposal_label_for_key(key: str) -> str | None:
    for rule_key, label, _ in _proposal_section_rules():
        if rule_key == key:
            return label
    return None


def _proposal_key_for_value(value: str) -> str | None:
    for key, label, _ in _proposal_section_rules():
        if value in {key, label}:
            return key
    return None


def _add_unique(values: list[str], additions: list[str] | tuple[str, ...]) -> None:
    seen = set(values)
    for addition in additions:
        if addition and addition not in seen:
            values.append(addition)
            seen.add(addition)


def _section_pair(key: str) -> list[str]:
    label = _proposal_label_for_key(key)
    return [key, label] if label else [key]


def _contains_any(text: str, keywords: tuple[str, ...]) -> bool:
    lowered = text.lower()
    return any(keyword and keyword.lower() in lowered for keyword in keywords)


def _infer_content_role(heading: str, content: str) -> str:
    text = f"{heading}\n{content[:1200]}"
    heading_text = heading.lower()
    if _contains_any(heading_text, ("参考", "文献", "标准", "规范", "指南", "管理办法", "reference", "standard")):
        return "reference"
    if _contains_any(text, ("预算", "经费", "budget", "funding")):
        return "budget_item"
    if _contains_any(text, ("创新", "特色", "先进性", "novelty", "innovation")):
        return "innovation"
    if _contains_any(text, ("技术路线", "路线图", "实施路径", "roadmap")):
        return "route_step"
    if _contains_any(text, ("研究目标", "目标", "objective")):
        return "objective"
    if _contains_any(text, ("研究内容", "研究任务", "关键科学问题", "research content", "task")):
        return "research_task"
    if _contains_any(text, ("研究基础", "工作基础", "前期基础", "已有基础", "foundation")):
        return "basis"
    if _contains_any(text, ("问题", "不足", "痛点", "缺陷", "gap")):
        return "problem"
    if _contains_any(text, ("背景", "意义", "应用前景", "significance", "background")):
        return "background"
    if _contains_any(
        text,
        (
            "方案",
            "实施",
            "设计",
            "方法",
            "模型",
            "系统",
            "构建",
            "对齐",
            "表征",
            "检测",
            "验证",
            "solution",
            "method",
        ),
    ):
        return "method_design"
    return "evidence"


def _primary_section_key_for(
    heading: str,
    content: str,
    detected_sections: list[str],
    inherited_sections: list[str],
) -> str | None:
    text = f"{heading}\n{content[:1200]}"
    heading_text = heading.lower()
    for key, _, keywords in SECTION_RULES:
        if _contains_any(heading_text, keywords):
            return key
    if _contains_any(heading_text, ("参考", "文献", "标准", "规范", "指南", "管理办法", "reference", "standard")):
        return "references"
    if _contains_any(text, ("预算", "经费", "budget", "funding")):
        return "budget_basis"
    if _contains_any(text, ("创新", "特色", "innovation", "novelty")):
        return "innovation_points"
    if _contains_any(text, ("技术路线", "路线图", "实施路径", "roadmap")):
        return "technical_route"
    if _contains_any(text, ("国内外研究现状", "研究现状", "发展趋势", "文献综述", "state of the art")):
        return "domestic_foreign_status"
    if _contains_any(text, ("研究目标", "研究内容", "研究任务", "关键科学问题", "research content")):
        return "research_content"
    if _contains_any(text, ("申报条件", "申报要求", "申请资格", "eligibility")):
        return "application_requirements"
    if _contains_any(text, ("预期成果", "考核指标", "成果形式", "deliverable")):
        return "expected_outputs"
    if _contains_any(text, ("团队成果", "论文", "专利", "软著", "获奖", "publication", "patent")):
        return "team_achievements"
    if _contains_any(text, ("研究基础", "工作基础", "前期基础", "已有基础", "foundation")):
        return "research_basis"
    if _contains_any(text, ("技术方案", "研究方案", "实施方案", "实验方案", "试验方案", "验证方案", "solution plan")):
        return "technical_solution"
    if _contains_any(text, ("立项依据", "研究意义", "背景", "应用前景", "significance", "background")):
        return "background_significance"

    for section in [*detected_sections, *inherited_sections]:
        key = _proposal_key_for_value(section)
        if key:
            return key
    if _contains_any(heading_text, ("设计", "方法", "模型", "系统", "构建", "对齐", "表征", "检测", "验证", "solution", "method")):
        return "technical_solution"
    return None


def _sections_with_primary(primary_key: str | None, detected_sections: list[str], inherited_sections: list[str]) -> tuple[str, ...]:
    values: list[str] = []
    if primary_key:
        _add_unique(values, _section_pair(primary_key))
    _add_unique(values, detected_sections)
    _add_unique(values, inherited_sections)
    return tuple(values[:8])


def _parent_summary_content(block: _StructuredHeadingBlock, *, max_chars: int = _MAX_PARENT_SUMMARY_CHARS) -> str:
    summary = _extract_summary(block.own_content, max_chars=max_chars)
    if not summary:
        return ""
    lines = [f"## {block.heading} 摘要", "", summary.strip()]
    if block.child_headings:
        lines.extend(["", "### 子章节"])
        lines.extend(f"- {heading}" for heading in block.child_headings[:20])
    return "\n".join(lines).strip()


def _text_units(text: str, *, config: KnowledgeChunkingConfig) -> list[str]:
    paragraphs = [part.strip() for part in re.split(r"\n\s*\n", text) if part.strip()]
    if not paragraphs:
        paragraphs = [text.strip()] if text.strip() else []
    units: list[str] = []
    for paragraph in paragraphs:
        if len(paragraph) <= config.maximum_chunk_chars:
            units.append(paragraph)
            continue
        sentences = [part.strip() for part in re.split(r"(?<=[。！？；;.!?])", paragraph) if part.strip()]
        if len(sentences) <= 1:
            units.extend(paragraph[index : index + config.target_chunk_chars] for index in range(0, len(paragraph), config.target_chunk_chars))
        else:
            units.extend(sentences)
    return units


def _split_leaf_block(heading: str, block: str, *, config: KnowledgeChunkingConfig) -> list[tuple[str, str]]:
    if len(block) <= config.maximum_chunk_chars:
        return [(heading, block)]

    lines = block.splitlines()
    body_lines = lines[1:] if lines and _MARKDOWN_HEADING_RE.match(lines[0]) else lines
    units = _text_units("\n".join(body_lines).strip(), config=config)
    parts: list[str] = []
    current: list[str] = []
    current_chars = 0
    for unit in units:
        unit_chars = len(unit)
        if current and current_chars + unit_chars > config.target_chunk_chars and current_chars >= config.minimum_chunk_chars:
            parts.append("\n\n".join(current).strip())
            current = []
            current_chars = 0
        current.append(unit)
        current_chars += unit_chars
    if current:
        parts.append("\n\n".join(current).strip())

    if len(parts) > 1 and len(parts[-1]) < config.minimum_chunk_chars:
        tail = parts.pop()
        previous = parts.pop()
        combined_units = _text_units(f"{previous}\n\n{tail}", config=config)
        split_at = len(combined_units)
        tail_chars = 0
        for index in range(len(combined_units) - 1, 0, -1):
            tail_chars += len(combined_units[index])
            previous_chars = len("\n\n".join(combined_units[:index]))
            if tail_chars >= config.minimum_chunk_chars and previous_chars >= config.minimum_chunk_chars:
                split_at = index
                break
        if split_at < len(combined_units):
            parts.extend(
                [
                    "\n\n".join(combined_units[:split_at]).strip(),
                    "\n\n".join(combined_units[split_at:]).strip(),
                ]
            )
        else:
            parts.append(f"{previous}\n\n{tail}".strip())

    split_blocks: list[tuple[str, str]] = []
    total = len(parts)
    for index, part in enumerate(parts, start=1):
        part_heading = f"{heading} 第{index}部分" if total > 1 else heading
        split_blocks.append((part_heading, f"## {part_heading}\n\n{part}".strip()))
    return split_blocks


def _body_text_chars(block: str) -> int:
    body_lines = [line.strip() for line in block.splitlines() if line.strip() and not _MARKDOWN_HEADING_RE.match(line.strip())]
    return len("\n".join(body_lines))


def _compact_heading_text(heading: str) -> str:
    return re.sub(r"\s+", "", heading).strip()


def _meaningful_body_lines(block: str) -> list[str]:
    return [line.strip() for line in block.splitlines() if line.strip() and not _MARKDOWN_HEADING_RE.match(line.strip())]


def _looks_like_toc_content(block: str) -> bool:
    lines = _meaningful_body_lines(block)
    if len(lines) < 5:
        return False
    toc_like = 0
    for line in lines[:80]:
        compact = _compact_heading_text(line)
        if _TOC_DOT_LEADER_RE.match(line) or _TOC_NUMBERED_PAGE_RE.match(line):
            toc_like += 1
        elif len(compact) <= 42 and re.search(r"\d$", compact) and re.match(r"^\d+(?:\.\d+)*", compact):
            toc_like += 1
    checked = min(len(lines), 80)
    return toc_like >= 5 and toc_like / checked >= 0.5


def _looks_like_cover_content(block: str) -> bool:
    text = "\n".join(_meaningful_body_lines(block))
    markers = ("报告名称", "主持单位", "编制单位", "编制时间")
    return sum(1 for marker in markers if marker in text) >= 2 and len(text) < 1200


def _is_low_value_front_matter(block: _StructuredHeadingBlock) -> bool:
    compact_heading = _compact_heading_text(block.heading)
    if compact_heading in _LOW_VALUE_EXACT_HEADINGS:
        return True
    if any(marker in compact_heading for marker in _LOW_VALUE_HEADING_MARKERS):
        return True
    if _looks_like_cover_content(block.block):
        return True
    if _looks_like_toc_content(block.block):
        return True
    return False


def _is_thin_leaf_block(block: _StructuredHeadingBlock) -> bool:
    if block.has_children:
        return False
    body_lines = _meaningful_body_lines(block.block)
    if not body_lines:
        return True
    body = _compact_heading_text("".join(body_lines))
    return body == _compact_heading_text(block.heading)


def _generic_body_candidates(content: str, category: str, *, config: KnowledgeChunkingConfig) -> list[_SemanticChunkCandidate]:
    """Keep useful text even when the parser cannot infer a document taxonomy."""

    cleaned = content.strip()
    if not cleaned:
        return []
    candidates: list[_SemanticChunkCandidate] = []
    for part_heading, part_content in _split_leaf_block("正文", cleaned, config=config):
        candidates.append(
            _SemanticChunkCandidate(
                level=1,
                heading=part_heading,
                content=part_content,
                proposal_sections=(category,),
                chunk_kind="leaf_evidence",
                content_role=_infer_content_role(part_heading, part_content),
                heading_path=("正文",),
                chunk_order=len(candidates) + 1,
                source_anchor="正文",
                source_anchors=("正文",),
            )
        )
    return candidates


def _merge_short_sibling_candidates(candidates: list[_SemanticChunkCandidate], *, config: KnowledgeChunkingConfig) -> list[_SemanticChunkCandidate]:
    """Merge adjacent short leaf blocks while retaining every source anchor."""

    merged: list[_SemanticChunkCandidate] = []
    pending: list[_SemanticChunkCandidate] = []
    anchor_counts: dict[str, int] = {}
    for candidate in candidates:
        anchor_counts[candidate.source_anchor] = anchor_counts.get(candidate.source_anchor, 0) + 1

    def compatible(left: _SemanticChunkCandidate, right: _SemanticChunkCandidate) -> bool:
        if _is_atomic_short_candidate(left) or _is_atomic_short_candidate(right):
            return False
        repeated_tiny_fragment = left.source_anchor == right.source_anchor and len(left.content) + len(right.content) <= config.minimum_section_chars
        if anchor_counts[left.source_anchor] > 1 or anchor_counts[right.source_anchor] > 1:
            return repeated_tiny_fragment
        same_generic_sibling_group = (
            left.chunk_kind == right.chunk_kind == "leaf_evidence" and left.source_anchor != right.source_anchor and left.heading_path[:-1] == right.heading_path[:-1] and left.proposal_sections[:1] == right.proposal_sections[:1]
        )
        if not same_generic_sibling_group:
            return False
        return len(left.content) + len(right.content) <= config.target_chunk_chars and (len(left.content) < config.minimum_chunk_chars or len(right.content) < config.minimum_chunk_chars)

    def flush() -> None:
        if not pending:
            return
        first = pending[0]
        anchors: list[str] = []
        for item in pending:
            _add_unique(anchors, list(item.source_anchors or (item.source_anchor,)))
        if len(pending) == 1:
            merged.append(
                _SemanticChunkCandidate(
                    **{
                        **first.__dict__,
                        "source_anchors": tuple(anchors),
                    }
                )
            )
        else:
            headings = [item.heading for item in pending]
            proposal_sections: list[str] = []
            for item in pending:
                _add_unique(proposal_sections, item.proposal_sections)
            merged.append(
                _SemanticChunkCandidate(
                    level=min(item.level for item in pending),
                    heading=" / ".join(headings),
                    content="\n\n".join(item.content.strip() for item in pending),
                    proposal_sections=tuple(proposal_sections[:8]),
                    chunk_kind="leaf_evidence",
                    content_role=first.content_role if len({item.content_role for item in pending}) == 1 else "evidence",
                    heading_path=(*first.heading_path[:-1], " / ".join(headings)),
                    chunk_order=first.chunk_order,
                    source_anchor=anchors[0],
                    source_anchors=tuple(anchors),
                )
            )
        pending.clear()

    for candidate in candidates:
        if not pending:
            pending.append(candidate)
        elif compatible(pending[-1], candidate) and sum(len(item.content) for item in pending) + len(candidate.content) <= config.target_chunk_chars:
            pending.append(candidate)
        else:
            flush()
            pending.append(candidate)
    flush()

    return [_SemanticChunkCandidate(**{**candidate.__dict__, "chunk_order": index}) for index, candidate in enumerate(merged, start=1)]


def _merge_rule_fallback_candidates(candidates: list[_SemanticChunkCandidate], *, config: KnowledgeChunkingConfig) -> list[_SemanticChunkCandidate]:
    """Restore deterministic pre-merge behavior only for model fallback spans."""

    merged: list[_SemanticChunkCandidate] = []
    pending_rules: list[_SemanticChunkCandidate] = []

    def flush_rules() -> None:
        if pending_rules:
            merged.extend(_merge_short_sibling_candidates(pending_rules, config=config))
            pending_rules.clear()

    for candidate in candidates:
        if candidate.chunking_strategy == "rules":
            pending_rules.append(candidate)
        else:
            flush_rules()
            merged.append(candidate)
    flush_rules()
    return [_SemanticChunkCandidate(**{**candidate.__dict__, "chunk_order": index}) for index, candidate in enumerate(merged, start=1)]


def _candidate_primary_section(candidate: _SemanticChunkCandidate) -> str:
    return candidate.proposal_sections[0] if candidate.proposal_sections else ""


def _heading_path_is_prefix(prefix: tuple[str, ...], value: tuple[str, ...]) -> bool:
    return bool(prefix) and len(prefix) <= len(value) and value[: len(prefix)] == prefix


def _short_candidates_are_compatible(left: _SemanticChunkCandidate, right: _SemanticChunkCandidate) -> bool:
    if _is_atomic_short_candidate(left) or _is_atomic_short_candidate(right):
        return False
    if left.source_anchor == right.source_anchor:
        return False
    if _candidate_primary_section(left) == _candidate_primary_section(right):
        return True
    if left.chunk_kind == "parent_summary" and _heading_path_is_prefix(left.heading_path, right.heading_path):
        return True
    if right.chunk_kind == "parent_summary" and _heading_path_is_prefix(right.heading_path, left.heading_path):
        return True
    return left.heading_path[:-1] == right.heading_path[:-1]


_ATOMIC_SHORT_HEADING_RE = re.compile(r"(?:国内外研究现状|国内研究现状|国外研究现状|现有问题|研究目标|创新点|考核指标|评价结论|申报条件|预算说明|参考文献)$")


def _is_atomic_short_candidate(candidate: _SemanticChunkCandidate) -> bool:
    return bool(_ATOMIC_SHORT_HEADING_RE.search(candidate.source_anchor.strip()))


def _merged_candidate(left: _SemanticChunkCandidate, right: _SemanticChunkCandidate) -> _SemanticChunkCandidate:
    left_chars = len(left.content)
    right_chars = len(right.content)
    if left.chunk_kind == "parent_summary" and _ATOMIC_SHORT_HEADING_RE.search(left.source_anchor.strip()):
        dominant = left
    elif right.chunk_kind == "parent_summary" and _ATOMIC_SHORT_HEADING_RE.search(right.source_anchor.strip()):
        dominant = right
    elif left.chunk_kind == "parent_summary" and right.chunk_kind != "parent_summary":
        dominant = right
    elif right.chunk_kind == "parent_summary" and left.chunk_kind != "parent_summary":
        dominant = left
    else:
        dominant = left if left_chars >= right_chars else right

    anchors: list[str] = []
    _add_unique(anchors, left.source_anchors or (left.source_anchor,))
    _add_unique(anchors, right.source_anchors or (right.source_anchor,))
    proposal_sections: list[str] = list(dominant.proposal_sections)
    _add_unique(proposal_sections, left.proposal_sections)
    _add_unique(proposal_sections, right.proposal_sections)

    def merged_values(attribute: str) -> tuple[str, ...]:
        values: list[str] = []
        _add_unique(values, getattr(left, attribute))
        _add_unique(values, getattr(right, attribute))
        return tuple(values)

    strategies = {left.chunking_strategy, right.chunking_strategy}
    if "llm_semantic" in strategies:
        chunking_strategy = "llm_semantic"
        chunking_model = left.chunking_model or right.chunking_model
    elif len(strategies) == 1:
        chunking_strategy = left.chunking_strategy
        chunking_model = left.chunking_model or right.chunking_model
    else:
        chunking_strategy = "rules"
        chunking_model = None

    return _SemanticChunkCandidate(
        level=min(left.level, right.level),
        heading=dominant.heading,
        content=f"{left.content.strip()}\n\n{right.content.strip()}",
        proposal_sections=tuple(proposal_sections[:8]),
        chunk_kind="leaf_evidence" if "leaf_evidence" in {left.chunk_kind, right.chunk_kind} else dominant.chunk_kind,
        content_role=dominant.content_role if left.content_role == right.content_role or dominant.chunk_kind == "leaf_evidence" else "evidence",
        heading_path=dominant.heading_path,
        chunk_order=left.chunk_order,
        source_anchor=dominant.source_anchor,
        source_anchors=tuple(anchors),
        chunking_strategy=chunking_strategy,
        chunking_model=chunking_model,
        semantic_keywords=merged_values("semantic_keywords"),
        semantic_technical_terms=merged_values("semantic_technical_terms"),
        semantic_methods=merged_values("semantic_methods"),
        semantic_research_objects=merged_values("semantic_research_objects"),
        atomic_short=left.atomic_short or right.atomic_short,
    )


def _postprocess_short_candidates(
    candidates: list[_SemanticChunkCandidate],
    *,
    config: KnowledgeChunkingConfig,
) -> list[_SemanticChunkCandidate]:
    """Merge undersized adjacent candidates after both rule and model planning."""

    work = list(candidates)
    index = 0
    while index < len(work):
        candidate = work[index]
        if len(candidate.content) >= config.minimum_chunk_chars:
            index += 1
            continue
        if _is_atomic_short_candidate(candidate):
            work[index] = _SemanticChunkCandidate(**{**candidate.__dict__, "atomic_short": True})
            index += 1
            continue

        choices: list[tuple[int, int]] = []
        if index + 1 < len(work) and _short_candidates_are_compatible(candidate, work[index + 1]):
            choices.append((index + 1, len(candidate.content) + len(work[index + 1].content)))
        if index > 0 and _short_candidates_are_compatible(work[index - 1], candidate):
            choices.append((index - 1, len(work[index - 1].content) + len(candidate.content)))
        choices = [choice for choice in choices if choice[1] <= config.maximum_chunk_chars]
        if not choices:
            index += 1
            continue

        neighbor_index, _ = min(choices, key=lambda choice: (choice[1] > config.target_chunk_chars, abs(choice[1] - config.target_chunk_chars)))
        if neighbor_index < index:
            work[neighbor_index] = _merged_candidate(work[neighbor_index], candidate)
            work.pop(index)
            index = max(0, neighbor_index)
        else:
            work[index] = _merged_candidate(candidate, work[neighbor_index])
            work.pop(neighbor_index)

    return [_SemanticChunkCandidate(**{**candidate.__dict__, "chunk_order": item_index}) for item_index, candidate in enumerate(work, start=1)]


def _build_semantic_chunk_candidates(
    content: str,
    category: str,
    *,
    config: KnowledgeChunkingConfig | None = None,
    merge_short: bool = True,
) -> list[_SemanticChunkCandidate]:
    config = config or KnowledgeChunkingConfig()
    candidates: list[_SemanticChunkCandidate] = []
    blocks = _structured_heading_blocks(content)
    if not blocks:
        return _generic_body_candidates(content, category, config=config)
    if len(blocks) == 1 and blocks[0].level == 1 and not blocks[0].has_children and _body_text_chars(blocks[0].block) < config.minimum_chunk_chars:
        # The searchable document body already covers a tiny title-only file;
        # avoid creating a duplicate chunk that carries no extra granularity.
        return []

    for block in blocks:
        if block.level > 5:
            continue
        if _is_generic_wrapper_heading(block.heading):
            continue
        if _is_low_value_front_matter(block):
            continue
        context_headings = "\n".join(block.heading_path[:-1])
        inherited_sections = _proposal_sections_for(context_headings, "") if context_headings else []
        target_text = block.own_content if block.has_children else block.block
        detected_sections = _proposal_sections_for(block.heading, target_text)
        primary_key = _primary_section_key_for(block.heading, target_text, detected_sections, inherited_sections)
        proposal_sections = _sections_with_primary(primary_key, detected_sections, inherited_sections)
        if not proposal_sections:
            proposal_sections = (category,)

        if block.has_children:
            if _TOP_NUMBER_HEADING_RE.match(block.heading) and _body_text_chars(block.own_content) < 80:
                continue
            summary_heading = f"{block.heading} 摘要"
            summary_content = _parent_summary_content(block)
            if summary_content:
                candidates.append(
                    _SemanticChunkCandidate(
                        level=block.level,
                        heading=summary_heading,
                        content=summary_content,
                        proposal_sections=proposal_sections,
                        chunk_kind="parent_summary",
                        content_role="section_summary",
                        heading_path=block.heading_path,
                        chunk_order=len(candidates) + 1,
                        source_anchor=block.heading,
                        source_anchors=(block.heading,),
                    )
                )
            continue

        if _is_thin_leaf_block(block):
            continue
        content_role = _infer_content_role(block.heading, block.block)
        for part_heading, part_content in _split_leaf_block(block.heading, block.block, config=config):
            candidates.append(
                _SemanticChunkCandidate(
                    level=block.level,
                    heading=part_heading,
                    content=part_content,
                    proposal_sections=proposal_sections,
                    chunk_kind="leaf_evidence",
                    content_role=content_role,
                    heading_path=block.heading_path,
                    chunk_order=len(candidates) + 1,
                    source_anchor=block.heading,
                    source_anchors=(block.heading,),
                )
            )
    if merge_short:
        return _merge_short_sibling_candidates(candidates, config=config)
    return [_SemanticChunkCandidate(**{**candidate.__dict__, "chunk_order": index}) for index, candidate in enumerate(candidates, start=1)]


@dataclass(frozen=True)
class _ModelPlanningGroup:
    candidates: tuple[_SemanticChunkCandidate, ...]
    sections: tuple[KnowledgeChunkingSection, ...] = field(default_factory=tuple)


def _split_part_number(heading: str) -> int | None:
    match = re.search(r"\s第(\d+)部分$", heading)
    return int(match.group(1)) if match else None


def _planning_candidates_are_compatible(left: _SemanticChunkCandidate, right: _SemanticChunkCandidate) -> bool:
    allowed_kinds = {"leaf_evidence", "parent_summary"}
    if left.chunk_kind not in allowed_kinds or right.chunk_kind not in allowed_kinds:
        return False
    left_part = _split_part_number(left.heading)
    right_part = _split_part_number(right.heading)
    if left.source_anchor == right.source_anchor and left_part is not None and right_part == left_part + 1:
        return True
    if left.source_anchor == right.source_anchor:
        return False
    left_path = left.heading_path
    right_path = right.heading_path
    structurally_related = _heading_path_is_prefix(left_path, right_path) or _heading_path_is_prefix(right_path, left_path) or left_path[:-1] == right_path[:-1]
    if not structurally_related:
        return False
    return _candidate_primary_section(left) == _candidate_primary_section(right) or _heading_path_is_prefix(left_path, right_path) or _heading_path_is_prefix(right_path, left_path)


def _candidate_groups_for_model(candidates: list[_SemanticChunkCandidate], *, config: KnowledgeChunkingConfig) -> list[list[_SemanticChunkCandidate]]:
    """Group adjacent structural neighbors without erasing their source headings."""

    groups: list[list[_SemanticChunkCandidate]] = []
    pending: list[_SemanticChunkCandidate] = []
    pending_chars = 0
    group_limit = max(config.maximum_chunk_chars, config.max_prompt_chars - 4_000)

    def flush() -> None:
        nonlocal pending_chars
        if pending:
            groups.append(list(pending))
            pending.clear()
            pending_chars = 0

    for candidate in candidates:
        candidate_chars = len(_candidate_body(candidate.content))
        if pending and (not _planning_candidates_are_compatible(pending[-1], candidate) or pending_chars + candidate_chars > group_limit):
            flush()
        pending.append(candidate)
        pending_chars += candidate_chars
    flush()
    return groups


def _candidate_body(content: str) -> str:
    lines = content.splitlines()
    if lines and _MARKDOWN_HEADING_RE.match(lines[0].strip()):
        lines = lines[1:]
    return "\n".join(lines).strip()


def _hard_bounded_units(text: str, *, max_chars: int) -> list[str]:
    if len(text) <= max_chars:
        return [text]
    sentences = [part.strip() for part in re.split(r"(?<=[。！？；;.!?])", text) if part.strip()]
    if len(sentences) <= 1:
        return [text[index : index + max_chars] for index in range(0, len(text), max_chars)]
    units: list[str] = []
    current: list[str] = []
    current_chars = 0
    for sentence in sentences:
        sentence_parts = [sentence[index : index + max_chars] for index in range(0, len(sentence), max_chars)]
        for part in sentence_parts:
            if current and current_chars + len(part) > max_chars:
                units.append("".join(current).strip())
                current = []
                current_chars = 0
            current.append(part)
            current_chars += len(part)
    if current:
        units.append("".join(current).strip())
    return [unit for unit in units if unit]


def _semantic_planning_units(text: str, *, max_chars: int) -> list[str]:
    paragraphs = [part.strip() for part in re.split(r"\n\s*\n", text) if part.strip()]
    if not paragraphs and text.strip():
        paragraphs = [text.strip()]
    units: list[str] = []
    for paragraph in paragraphs:
        units.extend(_hard_bounded_units(paragraph, max_chars=max_chars))
    return units


def _window_planning_units(units: list[KnowledgeChunkingUnit], *, max_chars: int) -> list[list[KnowledgeChunkingUnit]]:
    windows: list[list[KnowledgeChunkingUnit]] = []
    current: list[KnowledgeChunkingUnit] = []
    current_chars = 0
    for unit in units:
        additional_chars = len(unit.text) + (2 if current else 0)
        if current and current_chars + additional_chars > max_chars:
            windows.append(current)
            current = []
            current_chars = 0
        current.append(unit)
        current_chars += len(unit.text) + (2 if len(current) > 1 else 0)
    if current:
        windows.append(current)
    return windows


def _model_planning_groups(
    candidates: list[_SemanticChunkCandidate],
    *,
    planner: KnowledgeSemanticChunkPlanner,
    source_title: str,
    source_category: str,
) -> list[_ModelPlanningGroup]:
    groups: list[_ModelPlanningGroup] = []
    section_counter = 0
    window_limit = max(planner.config.maximum_chunk_chars, planner.config.max_prompt_chars - 4_000)
    for candidate_group in _candidate_groups_for_model(candidates, config=planner.config):
        first = candidate_group[0]
        units: list[KnowledgeChunkingUnit] = []
        for candidate in candidate_group:
            body = _candidate_body(candidate.content)
            for text in _semantic_planning_units(body, max_chars=planner.config.unit_max_chars):
                units.append(KnowledgeChunkingUnit(unit_id=len(units) + 1, text=text, source_anchor=candidate.source_anchor))
        combined_chars = sum(len(unit.text) for unit in units)
        eligible = any(candidate.chunk_kind == "leaf_evidence" for candidate in candidate_group) and combined_chars >= planner.config.minimum_section_chars and bool(units)
        if not eligible:
            groups.append(_ModelPlanningGroup(candidates=tuple(candidate_group)))
            continue
        section_counter += 1
        sections: list[KnowledgeChunkingSection] = []
        for window_index, window in enumerate(_window_planning_units(units, max_chars=window_limit), start=1):
            anchors: list[str] = []
            _add_unique(anchors, [unit.source_anchor for unit in window])
            heading = " / ".join(anchors)
            sections.append(
                KnowledgeChunkingSection(
                    section_id=f"section-{section_counter}-{window_index}",
                    source_title=source_title,
                    source_category=source_category,
                    heading=heading,
                    heading_path=first.heading_path,
                    units=tuple(KnowledgeChunkingUnit(unit_id=index, text=unit.text, source_anchor=unit.source_anchor) for index, unit in enumerate(window, start=1)),
                    source_anchors=tuple(anchors),
                )
            )
        groups.append(_ModelPlanningGroup(candidates=tuple(candidate_group), sections=tuple(sections)))
    return groups


def _verified_model_terms(values: tuple[str, ...], *, text: str, limit: int) -> tuple[str, ...]:
    searchable = re.sub(r"\s+", "", text).casefold()
    verified: list[str] = []
    for value in values:
        cleaned = " ".join(value.split()).strip()
        if cleaned and re.sub(r"\s+", "", cleaned).casefold() in searchable and cleaned not in verified:
            verified.append(cleaned)
        if len(verified) >= limit:
            break
    return tuple(verified)


def _model_proposal_sections(primary_section: str, secondary_sections: tuple[str, ...], *, category: str) -> tuple[str, ...]:
    if primary_section == "source_category":
        return (category,)
    values: list[str] = []
    _add_unique(values, _section_pair(primary_section))
    for section in secondary_sections:
        if section != "source_category":
            _add_unique(values, _section_pair(section))
    return tuple(values[:8]) or (category,)


def _common_heading_path(candidates: list[_SemanticChunkCandidate]) -> tuple[str, ...]:
    if not candidates:
        return ()
    common = list(candidates[0].heading_path)
    for candidate in candidates[1:]:
        limit = min(len(common), len(candidate.heading_path))
        common = common[: next((index for index in range(limit) if common[index] != candidate.heading_path[index]), limit)]
        if not common:
            break
    return tuple(common)


def _render_planned_units(units: tuple[KnowledgeChunkingUnit, ...]) -> tuple[str, tuple[str, ...]]:
    parts: list[str] = []
    anchors: list[str] = []
    previous_anchor = ""
    for unit in units:
        anchor = unit.source_anchor.strip()
        if anchor and anchor != previous_anchor:
            parts.append(f"### {anchor}")
            _add_unique(anchors, [anchor])
            previous_anchor = anchor
        parts.append(unit.text.strip())
    return "\n\n".join(part for part in parts if part).strip(), tuple(anchors)


def _refine_candidates_with_model(
    candidates: list[_SemanticChunkCandidate],
    *,
    planner: KnowledgeSemanticChunkPlanner,
    source_title: str,
    source_category: str,
) -> tuple[list[_SemanticChunkCandidate], list[str]]:
    """Apply validated model ranges; preserve the rule candidates per failed section."""

    if not planner.enabled or not candidates:
        return candidates, []
    groups = _model_planning_groups(candidates, planner=planner, source_title=source_title, source_category=source_category)
    planning_sections = [section for group in groups for section in group.sections]
    planning_result = planner.plan(planning_sections)
    refined: list[_SemanticChunkCandidate] = []
    for group in groups:
        if not group.sections or any(section.section_id not in planning_result.plans for section in group.sections):
            refined.extend(group.candidates)
            continue
        first = group.candidates[0]
        planned_parts: list[tuple[str, tuple[str, ...], KnowledgeChunkRange]] = []
        for section in group.sections:
            for chunk_range in planning_result.plans[section.section_id]:
                selected = section.units[chunk_range.start_unit - 1 : chunk_range.end_unit]
                part_text, part_anchors = _render_planned_units(selected)
                planned_parts.append((part_text, part_anchors, chunk_range))
        total_parts = len(planned_parts)
        for part_index, (part_text, part_anchors, chunk_range) in enumerate(planned_parts, start=1):
            anchors = list(part_anchors) or [first.source_anchor]
            base_heading = " / ".join(anchors)
            heading = base_heading if total_parts == 1 else f"{base_heading} 第{part_index}部分"
            searchable_text = f"{heading}\n{part_text}"
            selected_candidates = [candidate for candidate in group.candidates if set(candidate.source_anchors or (candidate.source_anchor,)).intersection(anchors)] or [first]
            heading_prefix = list(_common_heading_path(selected_candidates))
            if heading_prefix and heading_prefix[-1] in anchors:
                heading_prefix.pop()
            refined.append(
                _SemanticChunkCandidate(
                    level=min(candidate.level for candidate in selected_candidates),
                    heading=heading,
                    content=f"## {heading}\n\n{part_text}".strip(),
                    proposal_sections=_model_proposal_sections(chunk_range.primary_section, chunk_range.secondary_sections, category=source_category),
                    chunk_kind="leaf_evidence",
                    content_role=chunk_range.content_role,
                    heading_path=tuple([*heading_prefix, heading]),
                    chunk_order=0,
                    source_anchor=anchors[0],
                    source_anchors=tuple(anchors),
                    chunking_strategy="llm_semantic",
                    chunking_model=planning_result.model_name,
                    semantic_keywords=_verified_model_terms(chunk_range.keywords, text=searchable_text, limit=10),
                    semantic_technical_terms=_verified_model_terms(chunk_range.technical_terms, text=searchable_text, limit=10),
                    semantic_methods=_verified_model_terms(chunk_range.methods, text=searchable_text, limit=8),
                    semantic_research_objects=_verified_model_terms(chunk_range.research_objects, text=searchable_text, limit=8),
                )
            )
    return ([_SemanticChunkCandidate(**{**candidate.__dict__, "chunk_order": index}) for index, candidate in enumerate(refined, start=1)], planning_result.warnings)


def _stable_chunk_identifier(prefix: str, *parts: object) -> str:
    raw = "\x1f".join(str(part) for part in parts)
    return f"{prefix}_{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:20]}"


def _build_chunk_relations(
    candidates: list[_SemanticChunkCandidate],
    *,
    source_relative_path: str,
) -> dict[int, _ChunkRelations]:
    """Create stable sibling links for chunks split from one logical section."""

    groups: dict[tuple[str, str], list[_SemanticChunkCandidate]] = {}
    for candidate in candidates:
        key = (candidate.source_anchor, candidate.chunk_kind)
        groups.setdefault(key, []).append(candidate)

    group_relations: dict[int, tuple[str, str, int, int, str | None, str | None, tuple[str, ...]]] = {}
    for (source_anchor, chunk_kind), members in groups.items():
        group_id = _stable_chunk_identifier("cgrp", source_relative_path, source_anchor, chunk_kind)
        chunk_ids = [_stable_chunk_identifier("chk", group_id, sequence) for sequence in range(1, len(members) + 1)]
        for index, candidate in enumerate(members):
            group_relations[candidate.chunk_order] = (
                chunk_ids[index],
                group_id,
                index + 1,
                len(members),
                chunk_ids[index - 1] if index > 0 else None,
                chunk_ids[index + 1] if index + 1 < len(chunk_ids) else None,
                tuple(chunk_id for chunk_id in chunk_ids if chunk_id != chunk_ids[index]),
            )

    ordered_candidates = sorted(candidates, key=lambda candidate: candidate.chunk_order)
    document_chunk_ids = [group_relations[candidate.chunk_order][0] for candidate in ordered_candidates]
    relations: dict[int, _ChunkRelations] = {}
    for index, candidate in enumerate(ordered_candidates):
        chunk_id, group_id, sequence, count, previous_id, next_id, related_ids = group_relations[candidate.chunk_order]
        relations[candidate.chunk_order] = _ChunkRelations(
            chunk_id=chunk_id,
            chunk_group_id=group_id,
            chunk_sequence=sequence,
            chunk_count=count,
            previous_chunk_id=previous_id,
            next_chunk_id=next_id,
            related_chunk_ids=related_ids,
            document_previous_chunk_id=document_chunk_ids[index - 1] if index > 0 else None,
            document_next_chunk_id=document_chunk_ids[index + 1] if index + 1 < len(document_chunk_ids) else None,
        )
    return relations


def _extract_title(path: Path, content: str) -> str:
    for level, heading in _extract_headings(content):
        if level == 1 and heading not in _GENERIC_TITLES and not heading.startswith("（") and not _TOP_NUMBER_HEADING_RE.match(heading) and not _DECIMAL_HEADING_RE.match(heading):
            return heading
    return path.stem


def _extract_summary(content: str, *, max_chars: int = 800) -> str:
    paragraphs: list[str] = []
    current: list[str] = []
    for line in content.splitlines():
        stripped = line.strip()
        if not stripped:
            if current:
                paragraphs.append(" ".join(current))
                current = []
            continue
        if _MARKDOWN_HEADING_RE.match(stripped):
            continue
        if stripped in _GENERIC_TITLES or "参照以下提纲" in stripped:
            continue
        current.append(stripped)
    if current:
        paragraphs.append(" ".join(current))
    summary = next((paragraph for paragraph in paragraphs if paragraph), "")
    return summary[:max_chars]


def _content_preview(content: str, *, max_chars: int = 2400) -> str:
    lines: list[str] = []
    for line in content.splitlines():
        stripped = line.strip().lstrip("#").strip()
        if not stripped or stripped in _GENERIC_TITLES or "参照以下提纲" in stripped:
            continue
        lines.append(stripped)
        if sum(len(item) for item in lines) >= max_chars:
            break
    return "\n".join(lines)[:max_chars]


def _default_category_and_domain(relative_path: str) -> tuple[str, str | None, str]:
    parts = Path(relative_path).parts
    raw_category = parts[0] if len(parts) >= 2 else "未分类"
    category = _CATEGORY_ALIASES.get(raw_category, raw_category)
    domain = parts[1] if len(parts) >= 3 else None
    folder_path = Path(relative_path).parent.as_posix()
    return category, domain, "" if folder_path == "." else folder_path


def _guess_use_for(category: str, heading: str) -> list[str]:
    values = {category}
    heading_text = heading.lower()
    if "国外" in heading or "international" in heading_text:
        values.add("国外研究现状")
        values.add("国内外研究现状")
    if "国内" in heading or "domestic" in heading_text:
        values.add("国内研究现状")
        values.add("国内外研究现状")
    if "问题" in heading or "不足" in heading or "gap" in heading_text:
        values.add("研究空白")
        values.add("立项必要性")
    if "技术路线" in heading:
        values.add("技术路线")
    if "创新" in heading:
        values.add("创新点")
    if "预算" in heading:
        values.add("项目预算")
    if "基础" in heading:
        values.add("已有研究基础")
    return sorted(values)


def _proposal_sections_for(heading: str, content: str) -> list[str]:
    text = f"{heading}\n{content}"
    sections: list[str] = []
    seen: set[str] = set()
    for key, label, keywords in _proposal_section_rules():
        if key == "references":
            heading_match = any(keyword in heading for keyword in keywords)
            strong_body_match = bool(
                re.search(
                    r"参考文献|(?:国家|行业|地方|团体)标准|(?:GB|GB/T|JGJ|JTG|SL|ISO|IEC)\s*[-/A-Z0-9]",
                    content,
                    flags=re.IGNORECASE,
                )
            )
            matched = heading_match or strong_body_match
        else:
            matched = any(keyword in text for keyword in keywords)
        if matched:
            for value in (key, label):
                if value not in seen:
                    seen.add(value)
                    sections.append(value)
    return sections


def _is_generic_wrapper_heading(heading: str) -> bool:
    wrapper_markers = (
        "建议8000字",
        "立项依据与研究内容",
        "研究基础与工作条件",
        "其他需要说明",
    )
    return any(marker in heading for marker in wrapper_markers)


def _canonical_proposal_label(proposal_sections: list[str], fallback: str) -> str:
    for section in proposal_sections:
        key = _proposal_key_for_value(section)
        label = _proposal_label_for_key(key) if key else None
        if label:
            return label
    return fallback


def _compact_proposal_sections(proposal_sections: list[str], fallback: str) -> list[str]:
    label = _canonical_proposal_label(proposal_sections, fallback)
    compact: list[str] = []
    for key, rule_label, _ in _proposal_section_rules():
        if rule_label == label:
            compact.extend([key, rule_label])
            break
    if not compact:
        compact.append(label)

    for section in proposal_sections:
        if section not in compact:
            compact.append(section)
        if len(compact) >= 6:
            break
    return compact


def _collect_patterns(text: str, patterns: tuple[str, ...]) -> list[str]:
    values: list[str] = []
    for pattern in patterns:
        if pattern.lower() in text.lower() and pattern not in values:
            values.append(pattern)
    return values


def _extra_keywords(text: str, *, limit: int = 12) -> list[str]:
    candidates = re.findall(r"[A-Za-z][A-Za-z0-9_-]{2,}|[\u4e00-\u9fff]{2,12}", text)
    ignored = {"项目", "研究", "内容", "方法", "技术", "问题", "进行", "通过", "基于", "形成", "相关"}
    keywords: list[str] = []
    for candidate in candidates:
        lowered = candidate.lower()
        if candidate in ignored or lowered in _NOISY_KEYWORDS or (candidate.isascii() and lowered not in _ALLOWED_ASCII_KEYWORDS) or candidate.isdigit() or len(candidate) > 24 or re.fullmatch(r"[a-f0-9]{12,}", lowered):
            continue
        if candidate not in keywords:
            keywords.append(candidate)
        if len(keywords) >= limit:
            break
    return keywords


def _limited(values: list[str], limit: int) -> list[str]:
    return values[:limit]


def _safe_filename_part(value: str, *, max_chars: int = 80) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|$`{}\r\n\t]+', "_", value).strip(" ._")
    cleaned = re.sub(r"\s+", "", cleaned)
    return (cleaned or "section")[:max_chars]


def _section_topic_filename(heading: str) -> str:
    topic = heading.strip().lstrip("#").strip()
    topic = re.sub(r"^\d+\.(\d{4}\s*年)", r"\1", topic)
    if not re.match(r"^\d{4}\s*年", topic):
        topic = re.sub(r"^[（(]\s*\d+(?:\.\d+)*\s*[）)]\s*", "", topic)
        topic = re.sub(r"^\d+(?:\.\d+)*[．、.）)]?\s*", "", topic)
    topic = re.sub(r"^[（(]\s*[一二三四五六七八九十]+\s*[）)]\s*", "", topic)
    topic = re.sub(r"^[一二三四五六七八九十]+[．、.）)]\s*", "", topic)
    topic = re.sub(r"[（(].*?[）)]", "", topic)
    topic = topic.strip(" ；;：:）)")
    return f"{_safe_filename_part(topic or heading, max_chars=42)}.md"


def _chunk_file_matches_source(path: Path, source_relative_path: str) -> bool:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    return f"source_file: {source_relative_path}" in text[:2000]


def _chunk_file_matches_id(path: Path, source_relative_path: str, chunk_id: str) -> bool:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    front_matter = text[:2000]
    return f"source_file: {source_relative_path}" in front_matter and f"chunk_id: {chunk_id}" in front_matter


def _deduplicated_chunk_path(chunk_path: Path, source_relative_path: str, chunk_id: str) -> Path:
    if not chunk_path.exists() or _chunk_file_matches_id(chunk_path, source_relative_path, chunk_id):
        return chunk_path
    for counter in range(2, 1000):
        candidate = chunk_path.with_name(f"{chunk_path.stem}_{counter}{chunk_path.suffix}")
        if not candidate.exists() or _chunk_file_matches_id(candidate, source_relative_path, chunk_id):
            return candidate
    raise FileExistsError(f"Cannot find a non-conflicting chunk file name for {chunk_path}.")


def _write_section_chunk(
    *,
    root: Path,
    source_relative_path: str,
    title: str,
    heading: str,
    content: str,
    category: str,
    domain: str | None,
    proposal_sections: list[str],
    keywords: list[str],
    technical_terms: list[str],
    methods: list[str],
    research_objects: list[str],
    source_anchor: str | None = None,
    source_anchors: tuple[str, ...] = (),
    chunk_kind: str = "leaf_evidence",
    atomic_short: bool = False,
    content_role: str = "evidence",
    chunking_strategy: str = "rules",
    chunking_model: str | None = None,
    heading_path: tuple[str, ...] = (),
    chunk_order: int = 0,
    relations: _ChunkRelations | None = None,
) -> tuple[str, int]:
    label = _canonical_proposal_label(proposal_sections, category)
    project_folder = _safe_filename_part(title, max_chars=120)
    filename = _section_topic_filename(heading)
    if relations and relations.chunk_count > 1:
        short_chunk_id = relations.chunk_id.rsplit("_", 1)[-1][:8]
        filename_path = Path(filename)
        filename = f"{filename_path.stem}__part-{relations.chunk_sequence:03d}-{short_chunk_id}{filename_path.suffix}"
    chunk_path = root / _GENERATED_CHUNKS_DIR / label / project_folder / filename
    chunk_path.parent.mkdir(parents=True, exist_ok=True)
    anchor = source_anchor or heading
    anchors = source_anchors or (anchor,)
    semantic_char_count = len(content)
    content = rewrite_markdown_asset_links(content, source_file_path=source_relative_path, root=root)
    chunk_id = relations.chunk_id if relations else _stable_chunk_identifier("chk", source_relative_path, anchor, chunk_kind, chunk_order)
    chunk_path = _deduplicated_chunk_path(chunk_path, source_relative_path, chunk_id)
    primary_section = proposal_sections[0] if proposal_sections else ""
    front_matter = [
        "---",
        f"source_file: {source_relative_path}",
        f"source_anchor: {anchor}",
        f"source_anchors: [{', '.join(anchors)}]",
        f"source_title: {title}",
        f"proposal_sections: [{', '.join(proposal_sections)}]",
        f"primary_section: {primary_section}",
        f"content_role: {content_role}",
        f"chunking_strategy: {chunking_strategy}",
        f"chunking_model: {chunking_model or ''}",
        f"chunk_kind: {chunk_kind}",
        f"atomic_short: {'true' if atomic_short else 'false'}",
        f"chunk_order: {chunk_order}",
        f"chunk_id: {chunk_id}",
        f"chunk_group_id: {relations.chunk_group_id if relations else ''}",
        f"chunk_sequence: {relations.chunk_sequence if relations else 1}",
        f"chunk_count: {relations.chunk_count if relations else 1}",
        f"previous_chunk_id: {relations.previous_chunk_id or '' if relations else ''}",
        f"next_chunk_id: {relations.next_chunk_id or '' if relations else ''}",
        f"related_chunk_ids: [{', '.join(relations.related_chunk_ids) if relations else ''}]",
        f"document_previous_chunk_id: {relations.document_previous_chunk_id or '' if relations else ''}",
        f"document_next_chunk_id: {relations.document_next_chunk_id or '' if relations else ''}",
        f"char_count: {len(content)}",
        f"semantic_char_count: {semantic_char_count}",
        f"stored_body_chars: {len(content)}",
        f"heading_path: [{', '.join(heading_path or (heading,))}]",
        f"domain: {domain or ''}",
        f"category: {category}",
        f"keywords: [{', '.join(keywords[:20])}]",
        f"technical_terms: [{', '.join(technical_terms)}]",
        f"methods: [{', '.join(methods)}]",
        f"research_objects: [{', '.join(research_objects)}]",
        "---",
        "",
    ]
    chunk_path.write_text("\n".join(front_matter) + content.strip() + "\n", encoding="utf-8")
    return chunk_path.relative_to(root).as_posix(), len(content)


def _cleanup_generated_chunks_for_source(root: Path, source_relative_path: str) -> int:
    chunks_root = root / _GENERATED_CHUNKS_DIR
    if not chunks_root.exists():
        return 0
    old_prefixes = (
        f"{_safe_filename_part(Path(source_relative_path).stem)}__",
        f"*__{_safe_filename_part(Path(source_relative_path).stem)}__",
    )
    removed = 0
    for path in chunks_root.rglob("*.md"):
        if path.is_file() and _chunk_file_matches_source(path, source_relative_path):
            path.unlink()
            removed += 1
    for prefix in old_prefixes:
        for path in chunks_root.rglob(f"{prefix}*.md"):
            if path.is_file():
                path.unlink()
                removed += 1
    for directory in sorted((path for path in chunks_root.rglob("*") if path.is_dir()), reverse=True):
        try:
            directory.rmdir()
        except OSError:
            pass
    return removed


def _cleanup_unreferenced_generated_chunks(root: Path, indexes: list[KnowledgeIndexEntry]) -> int:
    chunks_root = root / _GENERATED_CHUNKS_DIR
    if not chunks_root.exists():
        return 0
    referenced = set()
    for entry in indexes:
        chunk_path = entry.chunk_file_path
        if not chunk_path and entry.file_path.startswith(f"{_GENERATED_CHUNKS_DIR}/"):
            chunk_path = entry.file_path
        if chunk_path:
            referenced.add((root / chunk_path).resolve())
    removed = 0
    for path in chunks_root.rglob("*.md"):
        if path.resolve() not in referenced:
            path.unlink()
            removed += 1
    for directory in sorted((path for path in chunks_root.rglob("*") if path.is_dir()), reverse=True):
        try:
            directory.rmdir()
        except OSError:
            pass
    return removed


def _build_sections(category: str, content: str) -> list[KnowledgeIndexSection]:
    sections: list[KnowledgeIndexSection] = []
    for level, heading in _extract_headings(content):
        if level > 3:
            continue
        sections.append(
            KnowledgeIndexSection(
                heading=heading,
                anchor=heading,
                use_for=_guess_use_for(category, heading),
                summary=f"文件中的“{heading}”章节，可按索引用于相关申报书章节。",
            )
        )
    return sections


def _keywords_from_path_and_title(relative_path: str, title: str, domain: str | None) -> list[str]:
    values = [title]
    for part in Path(relative_path).parts:
        suffix = Path(part).suffix.lower()
        if suffix in _SUPPORTED_TEXT_EXTENSIONS:
            values.append(part[: -len(suffix)])
        else:
            values.append(part)
    if domain:
        values.append(domain)
    keywords: list[str] = []
    seen: set[str] = set()
    for value in values:
        cleaned = str(value).strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            keywords.append(cleaned)
    return keywords


def _index_entry_from_payload(
    payload: KnowledgeIndexEntryCreate,
    *,
    existing: KnowledgeIndexEntry | None = None,
) -> KnowledgeIndexEntry:
    timestamp = now_iso()
    data = payload.model_dump()
    data["file_path"] = Path(payload.file_path).as_posix()
    return KnowledgeIndexEntry(
        index_id=existing.index_id if existing else f"idx_{uuid.uuid4().hex}",
        created_at=existing.created_at if existing else timestamp,
        updated_at=timestamp,
        **data,
    )


def _source_file_for_entry(entry: KnowledgeIndexEntry) -> str:
    return entry.source_file_path or str(entry.metadata.get("source_file_path") or entry.file_path)


def _source_exists(root: Path, entry: KnowledgeIndexEntry) -> bool:
    try:
        resolved = (root / _source_file_for_entry(entry)).resolve()
        resolved.relative_to(root)
        return resolved.exists()
    except ValueError:
        return False


def _increment_count(counts: dict[str, int], key: str) -> None:
    counts[key] = counts.get(key, 0) + 1


def _count_chunk_files(root: Path) -> int:
    chunks_root = root / _GENERATED_CHUNKS_DIR
    if not chunks_root.exists():
        return 0
    return sum(1 for path in chunks_root.rglob("*.md") if path.is_file())


def _build_scale_stats(
    *,
    root: Path,
    discovered_source_files: int,
    final_indexes: list[KnowledgeIndexEntry],
    elapsed_seconds: float,
    chunking_stats: dict[str, object] | None = None,
) -> dict[str, object]:
    index_path = root / "index.json"
    sqlite_index_path = sqlite_knowledge_index_path(root)
    embedding_stats = sqlite_knowledge_index_stats(root)
    index_json_bytes = index_path.stat().st_size if index_path.exists() else 0
    sqlite_index_bytes = sqlite_index_path.stat().st_size if sqlite_index_path.exists() else 0
    document_entries_total = sum(1 for entry in final_indexes if entry.entry_type == "document")
    section_entries_total = len(final_indexes) - document_entries_total
    return {
        "source_files_scanned": discovered_source_files,
        "index_entries_total": len(final_indexes),
        "document_entries_total": document_entries_total,
        "section_entries_total": section_entries_total,
        "chunk_files_total": _count_chunk_files(root),
        "index_json_bytes": index_json_bytes,
        "sqlite_index_enabled": sqlite_index_path.exists(),
        "sqlite_index_bytes": sqlite_index_bytes,
        **embedding_stats,
        **(chunking_stats or {}),
        "elapsed_seconds": round(elapsed_seconds, 3),
        "thresholds": {
            "source_files_warning": _SOURCE_FILE_WARNING_THRESHOLD,
            "index_entries_warning": _INDEX_ENTRY_WARNING_THRESHOLD,
            "index_json_bytes_warning": _INDEX_JSON_BYTES_WARNING_THRESHOLD,
            "build_seconds_warning": _BUILD_SECONDS_WARNING_THRESHOLD,
        },
    }


def _scale_warnings(scale_stats: dict[str, object], *, max_files_reached: bool) -> list[str]:
    warnings: list[str] = []
    if max_files_reached:
        warnings.append("本次扫描数量达到 max_files 限制，可能还有文件未纳入索引。")
    if not scale_stats.get("sqlite_index_enabled"):
        warnings.append("SQLite 本地检索索引未生成，当前将回退到 index.json 检索。")
    if scale_stats.get("embedding_fallback"):
        warnings.append("真实 Embedding Provider 未成功生成向量，本次索引已整体回退为离线特征向量；请检查模型、密钥和服务器网络。")
    if int(scale_stats.get("source_files_scanned", 0)) >= _SOURCE_FILE_WARNING_THRESHOLD:
        warnings.append("知识库源文件数量较多，当前会优先使用 SQLite FTS5 检索；建议继续观察 SQLite 索引大小和查询耗时。")
    if int(scale_stats.get("index_entries_total", 0)) >= _INDEX_ENTRY_WARNING_THRESHOLD:
        warnings.append("索引条目数量较多，已启用 SQLite 检索；前端列表仍应避免一次性加载全部条目。")
    if int(scale_stats.get("index_json_bytes", 0)) >= _INDEX_JSON_BYTES_WARNING_THRESHOLD:
        warnings.append("index.json 文件较大，建议将前端列表查询分页化，并保留 JSON 仅作备份/导出。")
    if float(scale_stats.get("elapsed_seconds", 0.0)) >= _BUILD_SECONDS_WARNING_THRESHOLD:
        warnings.append("本次索引构建耗时较长，建议记录文件 hash/mtime 并跳过未变化文件。")
    return warnings


def build_knowledge_index_from_folder(
    request: KnowledgeIndexBuildRequest,
    *,
    user_id: str | None = None,
    progress_callback: KnowledgeBuildProgressCallback | None = None,
) -> KnowledgeIndexBuildResponse:
    """Scan a knowledge-base folder and build LLM-Wiki index entries."""

    def report(stage: str, current: int, total: int, percent: float, message: str) -> None:
        if progress_callback is None:
            return
        try:
            progress_callback(stage, current, total, percent, message)
        except Exception:
            logger.warning("Knowledge build progress callback failed.", exc_info=True)

    started_at = time.monotonic()
    report("initializing", 0, 0, 0.0, "正在准备知识库构建。")
    root = _knowledge_root_path(user_id=user_id)
    folder = _resolve_folder(request.folder_path, user_id=user_id)
    if not folder.exists():
        raise FileNotFoundError(request.folder_path)
    if not folder.is_dir():
        raise ValueError("folder_path must point to a directory.")

    storage = get_knowledge_storage()
    warnings: list[str] = []
    chunk_planner = KnowledgeSemanticChunkPlanner(app_config=get_app_config())
    # Images are intentionally recognized at build time, not upload time.  The
    # local import avoids coupling the text indexer's module initialization to
    # optional model providers.
    from deerflow.knowledge.assets import extract_pending_knowledge_evidence

    report("evidence", 0, 0, 5.0, "正在处理待识别的图片证据。")
    _, image_warnings = extract_pending_knowledge_evidence(user_id=user_id)
    warnings.extend(image_warnings)

    version_backup_path = backup_knowledge_index(user_id=user_id, reason="build_index")
    existing_indexes = storage.list_indexes(user_id=user_id)
    kept_indexes = [entry for entry in existing_indexes if _source_exists(root, entry)]
    deleted = len(existing_indexes) - len(kept_indexes)
    existing_by_file_path = {entry.file_path: entry for entry in kept_indexes}

    skipped = 0
    entries: list[KnowledgeIndexEntry] = []
    parser_counts: dict[str, int] = {}
    parse_errors: list[dict[str, str]] = []
    chunk_files_created = 0
    document_entries = 0
    section_entries = 0
    reused = 0
    discovered_source_files = _iter_source_files(folder, request)
    max_files_reached = len(discovered_source_files) >= request.max_files
    source_files, duplicate_source_files = _deduplicate_source_files(discovered_source_files, folder)
    report("scanning", 0, len(source_files), 10.0, f"已发现 {len(source_files)} 个待检查源文件。")
    duplicate_source_paths = [_relative_to_root(path, user_id=user_id) for path in duplicate_source_files]
    if duplicate_source_paths:
        skipped += len(duplicate_source_paths)
        duplicate_path_set = set(duplicate_source_paths)
        kept_indexes = [kept for kept in kept_indexes if _source_file_for_entry(kept) not in duplicate_path_set and kept.file_path not in duplicate_path_set]
        deleted += len(existing_indexes) - deleted - len(kept_indexes)
        for duplicate_path in duplicate_source_paths:
            _cleanup_generated_chunks_for_source(root, duplicate_path)

    for source_index, path in enumerate(source_files, start=1):
        report(
            "indexing",
            source_index,
            len(source_files),
            10.0 + (78.0 * (source_index - 1) / max(1, len(source_files))),
            f"正在解析并分块：{path.name}",
        )
        relative_path = _relative_to_root(path, user_id=user_id)
        fingerprint = _file_fingerprint(path)
        existing = existing_by_file_path.get(relative_path)
        existing_source_entries = _entries_for_source(kept_indexes, relative_path)
        if (
            request.incremental
            and request.replace_existing
            and existing is not None
            and _source_metadata_matches(existing, fingerprint)
            and _source_entries_complete(root, existing_source_entries)
            and (request.category is None or existing.category == request.category)
            and (request.domain is None or existing.domain == request.domain)
        ):
            reused += len(existing_source_entries)
            continue

        try:
            extraction = extract_text_with_metadata(path)
        except Exception as exc:
            skipped += 1
            parse_errors.append(
                {
                    "file_path": relative_path,
                    "stage": "extract",
                    "error": str(exc),
                }
            )
            warnings.append(f"解析失败，已跳过：{relative_path}；原因：{exc}")
            continue
        content = extraction.content
        _increment_count(parser_counts, extraction.parser)
        if extraction.warning:
            warnings.append(f"{relative_path}: {extraction.warning}")
        if not content.strip():
            skipped += 1
            parse_errors.append(
                {
                    "file_path": relative_path,
                    "stage": "extract",
                    "error": "empty extracted content",
                }
            )
            continue

        default_category, default_domain, folder_path = _default_category_and_domain(relative_path)
        category = request.category or (existing.category if existing and default_category == "未分类" else default_category)
        domain = request.domain or (existing.domain if existing and default_domain is None else default_domain)
        title = _extract_title(path, content)
        inferred_authority, inferred_document_type, inferred_year = _infer_document_metadata(
            category=category,
            title=title,
            relative_path=relative_path,
            content=content,
        )
        authority = inferred_authority or (existing.authority if existing else None)
        document_type = inferred_document_type or (existing.document_type if existing else None)
        year = inferred_year or (existing.year if existing else None)
        sections = _build_sections(category, content)
        applicable_chapters = sorted({use_for for section in sections for use_for in section.use_for} | {category})
        source_keywords = _keywords_from_path_and_title(relative_path, title, domain)
        technical_terms = _collect_patterns(content, _TECHNICAL_TERM_PATTERNS)
        methods = _collect_patterns(content, _METHOD_PATTERNS)
        research_objects = _collect_patterns(content, _RESEARCH_OBJECT_PATTERNS)
        # Preserve original heading boundaries for the model. Deterministic
        # merging remains the final fallback after semantic planning.
        rule_chunk_candidates = _build_semantic_chunk_candidates(content, category, config=chunk_planner.config, merge_short=False)
        chunk_candidates, chunking_warnings = _refine_candidates_with_model(
            rule_chunk_candidates,
            planner=chunk_planner,
            source_title=title,
            source_category=category,
        )
        chunk_candidates = _merge_rule_fallback_candidates(chunk_candidates, config=chunk_planner.config)
        chunk_candidates = _postprocess_short_candidates(chunk_candidates, config=chunk_planner.config)
        warnings.extend(f"{relative_path}: {warning}" for warning in chunking_warnings)
        llm_chunked = any(candidate.chunking_strategy == "llm_semantic" for candidate in chunk_candidates)

        payload = KnowledgeIndexEntryCreate(
            title=title,
            entry_type="document",
            category=category,
            file_path=relative_path,
            domain=domain,
            authority=authority,
            document_type=document_type,
            year=year,
            keywords=source_keywords[:8],
            technical_terms=_limited(technical_terms, 10),
            methods=_limited(methods, 8),
            research_objects=_limited(research_objects, 8),
            proposal_sections=applicable_chapters[:12],
            evidence_type="historical_proposal" if category == "历史申报书" else category,
            source_file_path=relative_path,
            summary=_extract_summary(content, max_chars=800),
            project_types=request.project_types,
            metadata={
                "parser": extraction.parser,
                "parser_cache_hit": extraction.cache_hit,
                "chunking_strategy": "llm_semantic" if llm_chunked else "rules",
                "chunking_model": chunk_planner.model_name if llm_chunked else None,
                **fingerprint,
            },
            confidence=0.75,
        )

        if existing and not request.replace_existing:
            skipped += 1
            entry = existing
        else:
            entry = _index_entry_from_payload(payload, existing=existing)
        entries.append(entry)
        document_entries += 1

        if request.replace_existing:
            source_key = relative_path
            kept_indexes = [kept for kept in kept_indexes if _source_file_for_entry(kept) != source_key and kept.file_path != source_key]
            _cleanup_generated_chunks_for_source(root, source_key)

        chunk_relations = _build_chunk_relations(chunk_candidates, source_relative_path=relative_path)
        for candidate in chunk_candidates:
            relations = chunk_relations[candidate.chunk_order]
            proposal_sections = list(candidate.proposal_sections)
            compact_sections = _compact_proposal_sections(proposal_sections, category)
            block_keywords = list(candidate.semantic_keywords) or _extra_keywords(f"{candidate.heading}\n{candidate.content}", limit=10)
            block_technical_terms = list(candidate.semantic_technical_terms) or _collect_patterns(candidate.content, _TECHNICAL_TERM_PATTERNS)
            block_methods = list(candidate.semantic_methods) or _collect_patterns(candidate.content, _METHOD_PATTERNS)
            block_research_objects = list(candidate.semantic_research_objects) or _collect_patterns(candidate.content, _RESEARCH_OBJECT_PATTERNS)
            chunk_file_path, stored_body_chars = _write_section_chunk(
                root=root,
                source_relative_path=relative_path,
                title=title,
                heading=candidate.heading,
                content=candidate.content,
                category=category,
                domain=domain,
                proposal_sections=proposal_sections,
                keywords=block_keywords,
                technical_terms=block_technical_terms,
                methods=block_methods,
                research_objects=block_research_objects,
                source_anchor=candidate.source_anchor,
                source_anchors=candidate.source_anchors,
                chunk_kind=candidate.chunk_kind,
                atomic_short=candidate.atomic_short,
                content_role=candidate.content_role,
                chunking_strategy=candidate.chunking_strategy,
                chunking_model=candidate.chunking_model,
                heading_path=candidate.heading_path,
                chunk_order=candidate.chunk_order,
                relations=relations,
            )
            chunk_files_created += 1
            section_payload = KnowledgeIndexEntryCreate(
                title=_section_topic_filename(candidate.heading).removesuffix(".md"),
                entry_type="section" if candidate.level <= 2 else "subsection",
                category=category,
                file_path=chunk_file_path,
                domain=domain,
                authority=authority,
                document_type=document_type,
                year=year,
                keywords=[
                    *block_keywords,
                    *[kw for kw in source_keywords if kw not in block_keywords],
                ][:12],
                technical_terms=_limited(block_technical_terms, 10),
                methods=_limited(block_methods, 8),
                research_objects=_limited(block_research_objects, 8),
                proposal_sections=compact_sections,
                evidence_type="historical_proposal" if category == "历史申报书" else category,
                source_file_path=relative_path,
                source_anchor=candidate.source_anchor,
                summary=_extract_summary(candidate.content, max_chars=160),
                project_types=request.project_types,
                metadata={
                    "parser": extraction.parser,
                    "parser_cache_hit": extraction.cache_hit,
                    "source_file_path": relative_path,
                    **fingerprint,
                    "chunk_kind": candidate.chunk_kind,
                    "atomic_short": candidate.atomic_short,
                    "content_role": candidate.content_role,
                    "chunking_strategy": candidate.chunking_strategy,
                    "chunking_model": candidate.chunking_model,
                    "heading_path": list(candidate.heading_path),
                    "source_anchors": list(candidate.source_anchors or (candidate.source_anchor,)),
                    "primary_section": compact_sections[0] if compact_sections else None,
                    "chunk_order": candidate.chunk_order,
                    "chunk_id": relations.chunk_id,
                    "chunk_group_id": relations.chunk_group_id,
                    "chunk_sequence": relations.chunk_sequence,
                    "chunk_count": relations.chunk_count,
                    "previous_chunk_id": relations.previous_chunk_id,
                    "next_chunk_id": relations.next_chunk_id,
                    "related_chunk_ids": list(relations.related_chunk_ids),
                    "document_previous_chunk_id": relations.document_previous_chunk_id,
                    "document_next_chunk_id": relations.document_next_chunk_id,
                    "char_count": len(candidate.content),
                    "semantic_char_count": len(candidate.content),
                    "stored_body_chars": stored_body_chars,
                },
                confidence=0.82,
            )
            existing_chunk = existing_by_file_path.get(chunk_file_path)
            entries.append(_index_entry_from_payload(section_payload, existing=existing_chunk))
            section_entries += 1

    previous_count = len(existing_indexes)
    final_indexes = [*kept_indexes, *entries]
    report("syncing", len(source_files), len(source_files), 90.0, "正在写入全文索引和向量。")
    storage.save_all_indexes(final_indexes, user_id=user_id)
    _cleanup_unreferenced_generated_chunks(root, final_indexes)
    report("quality", len(final_indexes), len(final_indexes), 97.0, "正在执行构建质量检查。")
    quality_report = evaluate_knowledge_build_quality(final_indexes, root=root)
    if not quality_report.passed:
        warnings.append(f"知识库构建质量门禁未通过：{quality_report.error_count} 个错误、{quality_report.warning_count} 个警告，质量分 {quality_report.score:.1f}。")
    elapsed_seconds = time.monotonic() - started_at
    scale_stats = _build_scale_stats(
        root=root,
        discovered_source_files=len(discovered_source_files),
        final_indexes=final_indexes,
        elapsed_seconds=elapsed_seconds,
        chunking_stats=chunk_planner.stats(),
    )
    warnings.extend(_scale_warnings(scale_stats, max_files_reached=max_files_reached))

    updated = min(previous_count - deleted, len(entries))
    created = max(0, len(entries) - updated)
    report("completed", len(final_indexes), len(final_indexes), 100.0, "知识库构建完成。")

    return KnowledgeIndexBuildResponse(
        root_path=str(root),
        scanned_files=len(discovered_source_files),
        created=created,
        updated=updated,
        reused=reused,
        skipped=skipped,
        deleted=deleted,
        document_entries=document_entries,
        section_entries=section_entries,
        chunk_files_created=chunk_files_created,
        deduplicated_files=duplicate_source_paths,
        version_backup_path=version_backup_path,
        parser_counts=parser_counts,
        parse_errors=parse_errors,
        warnings=warnings,
        scale_stats=scale_stats,
        quality_report=quality_report,
        entries=entries,
    )
