"""Protect knowledge JSON parsing across mixed provider response blocks."""

from __future__ import annotations

import copy
import json
from collections import UserDict

import pytest
from langchain_core.messages import AIMessage

from deerflow.knowledge import evidence_extraction, export_images, semantic_chunking, semantic_classification

_MODULES = [semantic_classification, semantic_chunking, evidence_extraction, export_images]


@pytest.mark.parametrize("module", _MODULES, ids=lambda module: module.__name__.rsplit(".", 1)[-1])
@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("  测点 P1\n", "  测点 P1\n"),
        (["first", {"type": "text", "text": "second"}, "third"], "first\nsecond\nthird"),
        ([{"type": "unknown", "text": "compatible"}], "compatible"),
        (["", {"text": ""}, "tail"], "\n\ntail"),
        (
            [
                {"type": "reasoning", "reasoning": "private reasoning"},
                {"type": "image_url", "image_url": {"url": "private image"}},
                {"type": "tool_call", "args": {"secret": "private tool arguments"}},
                {"text": 42},
                {"content": {"text": "private nested content"}},
                UserDict({"text": "non-dict mapping"}),
                {"text": "visible"},
            ],
            "visible",
        ),
        ([], ""),
        ({"text": "whole mapping"}, "{'text': 'whole mapping'}"),
    ],
    ids=["plain", "block-order", "unknown-text-block", "empty-separators", "nontext-blocks", "empty-list", "non-list"],
)
def test_knowledge_response_text_preserves_existing_shapes(module, content, expected) -> None:
    original = copy.deepcopy(content)
    assert module._response_text(content) == expected
    assert content == original
    for false_value in (None, False, 0):
        assert module._response_text(false_value) == ""
    assert module._response_text(42) == "42"


_PARSERS = [
    pytest.param(
        semantic_classification._parse_payload,
        {"category": "method", "domain": "concrete", "confidence": 0.8, "reason": "可见资料"},
        ValueError,
        "模型未返回 JSON 归档结果。",
        id="classification",
    ),
    pytest.param(
        semantic_chunking._parse_response,
        {"plans": [{"section_id": "part-1", "chunks": [{"start_unit": 1, "end_unit": 2}]}]},
        ValueError,
        "模型未返回 JSON 分块计划。",
        id="chunking",
    ),
    pytest.param(
        evidence_extraction._parse_payload,
        {"title": "测点图", "measurement_points": ["P1"], "confidence": 0.7},
        evidence_extraction.EvidenceExtractionError,
        "多模态模型未返回 JSON 证据数据。",
        id="evidence",
    ),
    pytest.param(
        export_images._parse_selection,
        {"assignments": [{"document_index": 0, "evidence_ids": ["evd_1"]}]},
        export_images.ExportImageSelectionModelError,
        "The export image selector did not return JSON.",
        id="export",
    ),
]


@pytest.mark.parametrize(("parser", "payload", "error_type", "missing_message"), _PARSERS)
def test_real_knowledge_parsers_accept_mixed_response_blocks(parser, payload, error_type, missing_message) -> None:
    encoded = json.dumps(payload, ensure_ascii=False)
    response = AIMessage(
        content=[
            "```json",
            {"type": "reasoning", "reasoning": "private reasoning"},
            encoded[:1],
            {"type": "text", "text": encoded[1:-1]},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,private"}},
            encoded[-1:],
            "```",
        ],
        additional_kwargs={"reasoning_content": "private provider metadata"},
    )
    before = response.model_dump()
    parsed = parser(response.content).model_dump()
    assert parsed == parser(encoded).model_dump()
    assert payload.keys() <= parsed.keys()
    assert "private" not in json.dumps(parsed, ensure_ascii=False)
    assert response.model_dump() == before


@pytest.mark.parametrize(("parser", "payload", "error_type", "missing_message"), _PARSERS)
def test_real_knowledge_parsers_preserve_missing_json_errors(parser, payload, error_type, missing_message) -> None:
    with pytest.raises(error_type) as caught:
        parser([{"type": "reasoning", "reasoning": "private"}, {"type": "image_url", "image_url": "private"}])
    assert str(caught.value) == missing_message


@pytest.mark.parametrize(
    ("parser", "error_type", "expected"),
    [
        (
            semantic_classification._parse_payload,
            json.JSONDecodeError,
            "Expecting property name enclosed in double quotes: line 1 column 2 (char 1)",
        ),
        (
            semantic_chunking._parse_response,
            ValueError,
            "模型返回的分块 JSON 无法解析：Expecting property name enclosed in double quotes: line 1 column 2 (char 1)",
        ),
        (
            evidence_extraction._parse_payload,
            evidence_extraction.EvidenceExtractionError,
            "多模态模型返回的证据 JSON 无法解析：Expecting property name enclosed in double quotes: line 1 column 2 (char 1)",
        ),
        (export_images._parse_selection, export_images.ExportImageSelectionModelError, "The export image selector returned invalid JSON."),
    ],
    ids=["classification", "chunking", "evidence", "export"],
)
def test_real_knowledge_parsers_preserve_invalid_json_errors(parser, error_type, expected) -> None:
    with pytest.raises(error_type) as caught:
        parser([{"type": "text", "text": "{not json}"}])
    assert str(caught.value) == expected
