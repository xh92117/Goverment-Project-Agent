import asyncio
import json

from test_ndt_stage2 import publish
from test_ndt_stage2 import service as service
from test_ndt_stage3 import current
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.ndt.kb.standard_context import (
    MAX_SEARCH_PREVIEW_BYTES,
    MAX_SEARCH_PREVIEWS,
    project_standard_lookup_result,
    project_standard_search_result,
)
from app.ndt.kb.service import StandardsService
from app.ndt.roles import PUBLIC_STANDARDS_LOOKUP


def hit(index=1, *, edition="2026", start=0):
    reference = {"schema_version": "ndt-library-v2", "scope": "public", "owner": "",
                 "generation": "gen_" + "a" * 32, "document_id": f"doc_{index:032x}",
                 "revision": edition * 16, "anchor": "clause:1", "source_sha256": "b" * 64,
                 "content_sha256": "c" * 64, "context_start": start, "context_end": start + 3000}
    return {"reference": reference, "content": "检测条件和适用对象。" * 1000 + "unselected-body",
            "metadata": {"standard_number": "DEMO-1", "edition": edition, "title": "来源标题",
                         "other": "unused-parser-metadata"},
            "location": {"clause_number": "1", "heading_path": ["条款标题"], "source_page": 3,
                         "extra": "unused-location-text"},
            "current_status": {"status": "current", "status_source": "public register"},
            "pagination": {"next_reference": {"anchor": "requires-current-read"}}}


def serialized(data):
    return json.dumps(data, ensure_ascii=False).encode("utf-8")


def test_standard_preview_keeps_exact_identity_and_omits_unselected_body():
    first = hit()
    other_slice = hit(start=3000)
    other_edition = hit(edition="2020")
    data = {"results": [first, first, other_slice, other_edition]}

    projected = project_standard_search_result(data)

    assert projected["count"] == 4 and projected["returned_count"] == 3
    assert [row["reference"] for row in projected["results"]] == [
        item["reference"] for item in (first, other_slice, other_edition)
    ]
    row = projected["results"][0]
    assert row["metadata"]["standard_number"] == "DEMO-1"
    assert row["location"]["source_page"] == 3
    assert row["current_status"]["status"] == "current"
    assert row["read_required_for_citation"] is True
    assert row["preview_truncated"] and 0 < len(row["preview"].encode("utf-8")) <= 360
    assert "content" not in row
    for value in (b"unselected-body", b"unused-parser-metadata", b"requires-current-read"):
        assert value not in serialized(projected)
    assert data["results"][0]["content"].endswith("unselected-body")
    assert project_standard_search_result(projected) == projected


def test_search_and_grouped_reply_share_a_utf8_budget():
    hits = [hit(index) for index in range(20)]
    data = {"results": hits, "count": len(hits)}
    projected = project_standard_search_result(data)

    assert projected["count"] == 20
    assert 0 < projected["returned_count"] <= MAX_SEARCH_PREVIEWS
    assert "narrow by standard number" in projected["refine_search"]
    assert len(serialized(projected)) <= MAX_SEARCH_PREVIEW_BYTES
    grouped = project_standard_lookup_result({
        "count": 80, "groups": [{"query": f"问题 {index}", **data} for index in range(4)],
    })
    assert grouped["count"] == 80
    assert [group["query"] for group in grouped["groups"]] == [f"问题 {index}" for index in range(4)]
    assert all(0 < group["returned_count"] <= MAX_SEARCH_PREVIEWS for group in grouped["groups"])
    assert len(serialized(grouped)) <= MAX_SEARCH_PREVIEW_BYTES
    assert project_standard_lookup_result(grouped) == grouped


def test_empty_catalog_only_and_recovered_audit_are_distinct():
    empty = project_standard_search_result({"results": [], "status": "insufficient_evidence"})
    assert empty["count"] == empty["returned_count"] == 0
    assert "corpus_retrieval" not in empty
    catalog = project_standard_search_result({
        "results": [], "status": "insufficient_evidence", "corpus_retrieval": {
            "catalog_matches": [{"standard_number": "DEMO-1", "edition": "2026", "availability": "catalog_only",
                                 "published_clause_count": 0, "record_dump": "unused-catalog-record"}],
            "warnings": ["corpus_semantic_no_candidates"],
        },
    })
    assert catalog["count"] == catalog["returned_count"] == 0
    assert catalog["corpus_retrieval"]["catalog_matches"][0]["availability"] == "catalog_only"
    assert catalog["warnings"] == ["corpus_semantic_no_candidates"]
    assert b"unused-catalog-record" not in serialized(catalog)
    assert project_standard_search_result(catalog) == catalog
    audit = project_standard_search_result({"recovered_execution": True, "audit_only": True,
                                            "recorded_state": "failed", "references": {"evidence": [hit()]}})
    assert audit == {"recovered_execution": True, "audit_only": True, "recorded_state": "failed"}


def test_projected_duplicates_do_not_suggest_narrowing_when_all_candidates_are_accounted_for():
    projected = project_standard_search_result({"count": 3, "results": [hit()], "duplicate_candidates_omitted": 2})
    assert projected["returned_count"] == 1 and projected["duplicate_candidates_omitted"] == 2
    assert "refine_search" not in projected
    assert project_standard_search_result(projected) == projected


def test_project_search_tools_expose_previews_but_exact_read_still_returns_source(ndt, service):
    public = StandardsService(owner=service.owner, scope="public", public_write=True)
    publish(public, current(external_model=True))

    async def run():
        search = {"standard_number": "SYNTHETIC-IE"}
        tools = {tool.name: tool for tool in ndt.knowledge_tools()}
        direct = await tools["search_public_standards"].ainvoke({"search": search})
        grouped = await ndt.tool(allowed_operations={PUBLIC_STANDARDS_LOOKUP}).ainvoke({
            "action": {"operation": PUBLIC_STANDARDS_LOOKUP, "searches": [search]},
        })
        for result in (direct["data"], grouped["data"]["groups"][0]):
            candidate = result["results"][0]
            assert candidate["preview"] and "content" not in candidate
            assert candidate["current_status"]["status"] == "current"
        reference = direct["data"]["results"][0]["reference"]
        read = await tools["read_public_standard"].ainvoke({"reference": reference})
        assert read["state"] == "succeeded"
        assert read["data"]["reference"] == reference
        assert read["data"]["content"].startswith(direct["data"]["results"][0]["preview"])

    asyncio.run(run())
