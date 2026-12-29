import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.ndt.conversation_inputs import ConversationInputs
from app.ndt.inspection_inputs import resolve_inspection_inputs
from app.ndt.services import NdtNotFoundError


def dataset(identifier, *, valid=True, paired=True):
    return SimpleNamespace(
        dataset_id=identifier, version=3, raw_sha256="a" * 64,
        input_manifest_sha256="b" * 64 if paired else None,
        companion=object() if paired else None,
        validation_status="valid" if valid else "needs_parameters",
    )


def attachment(row):
    return {
        "dataset_id": row.dataset_id, "dataset_version": row.version,
        "raw_sha256": row.raw_sha256, "input_manifest_sha256": row.input_manifest_sha256,
    }


def operations(*, attachments=None, rows=()):
    async def page(project_id, *, limit, offset):
        assert project_id == "project"
        return rows[offset:offset + limit]

    state = SimpleNamespace(
        project_id="project", authorize=AsyncMock(),
        datasets=SimpleNamespace(list=AsyncMock(side_effect=page), get=AsyncMock()),
        conversation_inputs=ConversationInputs(inputs=attachments) if attachments is not None else None,
    )
    return state


def test_one_current_attachment_wins_without_consulting_other_data():
    selected = dataset("attached")
    scoped = operations(attachments=[attachment(selected)], rows=[dataset("other")])
    scoped.datasets.get.return_value = selected
    expected = {"dataset": attachment(selected), "plan_version_id": None, "blocked": None}
    assert asyncio.run(resolve_inspection_inputs(scoped)) == expected
    scoped.authorize.assert_awaited_once()
    scoped.datasets.get.assert_awaited_once_with("project", "attached")
    scoped.datasets.list.assert_not_awaited()

    selected.version += 1
    blocked = asyncio.run(resolve_inspection_inputs(scoped))
    assert blocked["dataset"] is None and "版本" in blocked["blocked"]
    scoped.datasets.list.assert_not_awaited()

    ambiguous = operations(attachments=[attachment(selected), attachment(dataset("another"))])
    assert "多组" in asyncio.run(resolve_inspection_inputs(ambiguous))["blocked"]
    ambiguous.datasets.get.assert_not_awaited()


def test_project_search_requires_one_valid_pair_across_pages():
    ignored = [dataset(f"pending-{i}", valid=False) for i in range(50)] + [dataset("unpaired", paired=False)]
    first, second = dataset("first"), dataset("second")
    selected = asyncio.run(resolve_inspection_inputs(operations(rows=[*ignored, first])))
    assert selected == {"dataset": attachment(first), "plan_version_id": None, "blocked": None}
    for rows, word in [(ignored, "没有"), ([first, *ignored, second], "多组")]:
        blocked = asyncio.run(resolve_inspection_inputs(operations(rows=rows)))
        assert blocked["dataset"] is None and word in blocked["blocked"]


def test_project_authorization_happens_before_dataset_io():
    scoped = operations(rows=[dataset("first")])
    scoped.authorize.side_effect = PermissionError("not authorized")
    with pytest.raises(PermissionError):
        asyncio.run(resolve_inspection_inputs(scoped))
    scoped.datasets.get.assert_not_awaited()
    scoped.datasets.list.assert_not_awaited()


def test_reuses_only_explicit_current_plan_without_revalidation():
    scoped = operations(rows=[dataset("paired")])
    plan = SimpleNamespace(version_id="plan-version", revalidation_reasons=[])
    scoped.datasets.projects = SimpleNamespace(
        require_plan_version=AsyncMock(return_value=SimpleNamespace(deliverable_id="plan")),
        get_current_deliverable_version=AsyncMock(return_value=plan),
    )
    assert asyncio.run(resolve_inspection_inputs(scoped))["plan_version_id"] is None
    scoped.datasets.projects.require_plan_version.assert_not_awaited()

    def resolve():
        return asyncio.run(resolve_inspection_inputs(scoped, plan_version_id="plan-version"))

    assert resolve()["plan_version_id"] == "plan-version"
    scoped.datasets.projects.require_plan_version.assert_awaited_once_with("project", "plan-version")
    scoped.datasets.projects.get_current_deliverable_version.assert_awaited_once_with("plan")
    plan.revalidation_reasons = ["project_facts_changed"]
    assert "需要复核" in resolve()["blocked"]
    plan.version_id, plan.revalidation_reasons = "newer-version", []
    assert "已更新" in resolve()["blocked"]
    scoped.datasets.projects.require_plan_version.side_effect = NdtNotFoundError()
    assert "指定方案版本" in resolve()["blocked"]
