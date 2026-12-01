"""Registered synthetic data calculation through the real versioned project tools."""

import asyncio

import pytest
from sqlalchemy import func, select
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage4 import upload
from test_ndt_stage7 import ndt as ndt

from app.gateway.routers import ndt_datasets
from app.ndt.conversation_inputs import ConversationInputs, DatasetAttachment
from app.ndt.delegation import DelegationTrace
from app.ndt.demo_results import demo_report_table_present, parse_observations, render_demo_result_table
from app.ndt.expert_handoff import DemoResult, _observed_targets
from app.ndt.models import NdtActionRow, NdtPublishedAnalysisResultRow
from app.ndt.roles import EXPERT_OPERATIONS_BY_ROLE
from app.ndt.tools import NdtTools

RAW = (
    b"specimen_id,record_index,wave_speed_m_s,round_trip_ms,data_origin\n"
    b"DEMO-P01,0,4000,5.00,synthetic\n"
    b"DEMO-P02,1,4000,5.20,synthetic\n"
    b"DEMO-P03,2,4000,,synthetic\n"
)
RESULTS = "/api/ndt/projects/ndt-project/demo-results"


def test_demo_observation_units_missing_and_source_rows():
    result = parse_observations(RAW)
    assert [(row["source_row"], row["specimen_id"], row["distance_m"]) for row in result["rows"]] == [
        (2, "DEMO-P01", "10.00"), (3, "DEMO-P02", "10.40"), (4, "DEMO-P03", None),
    ]
    assert result["rows"][2]["missing_reason"] == "round_trip_ms_missing"
    assert (result["valid_count"], result["missing_count"], result["mean_distance_m"]) == (2, 1, "10.20")
    document = {"notice": "仅用于教学", **result}
    table = render_demo_result_table(document)
    assert demo_report_table_present("# 草稿\n\n" + table, document)
    assert not demo_report_table_present(table.replace("10.40", "10.60"), document)
    assert not demo_report_table_present("<!--\n" + table + "\n-->", document)
    assert not demo_report_table_present("\n".join("    " + line for line in table.splitlines()), document)
    assert not demo_report_table_present("```markdown\n" + table + "\n```", document)

    zero_count = parse_observations(RAW.replace(b"5.00", b"").replace(b"5.20", b""))
    assert zero_count["valid_count"] == 0 and zero_count["mean_distance_m"] is None


@pytest.mark.parametrize("old,new", [
    (b"round_trip_ms", b"round_trip_s"), (b"5.00", b"NaN"),
    (b"DEMO-P02,1", b"DEMO-P01,1"), (b"DEMO-P03,2", b"DEMO-P03,1"),
    (b"5.20,synthetic", b"5.20,measured"),
])
def test_demo_observation_rejects_unregistered_or_invalid_rows(old, new):
    with pytest.raises(ValueError):
        parse_observations(RAW.replace(old, new))


def test_demo_result_cross_session_receipt_and_readonly_report(ndt, gateway):
    gateway.client.app.include_router(ndt_datasets.demo_router)
    dataset = upload(gateway, raw=RAW, filename="reads.csv").json()
    waveform = upload(gateway, key="waveform", raw=b"record,sample,ch1,ch2\n0,0,0.1,0.2\n", filename="waveform.csv").json()
    assert dataset["version"] == 1 and not dataset["analysis_ready"]
    request = {
        "dataset_id": dataset["dataset_id"], "dataset_version": 1, "raw_sha256": dataset["raw_sha256"],
        "input_format": "pile-round-trip-csv-v1",
    }
    plan = gateway.client.post(
        "/api/ndt/projects/ndt-project/deliverables", json={"kind": "plan", "title": "教学方案", "content": "合成读数"},
        headers={"Idempotency-Key": "demo-plan"},
    )
    assert plan.status_code == 200, plan.text
    versions = gateway.client.get(f"/api/ndt/deliverables/{plan.json()['deliverable_id']}/versions")
    request["source_plan_version_id"] = versions.json()[0]["version_id"]

    async def run():
        attachments = ConversationInputs(inputs=[
            DatasetAttachment(dataset_id=item["dataset_id"], dataset_version=item["version"], raw_sha256=item["raw_sha256"])
            for item in [dataset, waveform]
        ])
        data = NdtTools(ndt.datasets, ndt.sf, thread_id="demo-data", project_id=ndt.project_id,
                        expert_role="ndt-data-analyst", assigned_operations=["demo_calculate"], conversation_inputs=attachments)
        input_request = {key: request[key] for key in ("dataset_id", "dataset_version", "raw_sha256", "input_format")}
        candidate = await data.execute({"operation": "demo_input_check", "request": input_request})
        assert candidate["state"] == "succeeded" and candidate["data"]["observation_count"] == 3
        other = await data.execute({"operation": "demo_input_check", "request": {
            **input_request, "dataset_id": waveform["dataset_id"], "raw_sha256": waveform["raw_sha256"],
        }})
        assert other["error_code"] == "demo_input_invalid"
        action = {"operation": "demo_calculate", "request": request}
        write = await data.execute(action)
        assert write["state"] == "succeeded", write
        result_id = write["data"]["demo_result_id"]
        assert write["data"]["source_plan_version_id"] == request["source_plan_version_id"]
        assert "result_id" not in write["data"]

        report = NdtTools(ndt.datasets, ndt.sf, thread_id="demo-report", project_id=ndt.project_id,
                          expert_role="ndt-report-writer", preview_only=True)
        read = await report.execute({"operation": "demo_result_read", "demo_result_id": result_id})
        assert read["state"] == "succeeded", read
        assert read["data"]["mean_distance_m"] == "10.20"
        assert "DEMO-P03 | 缺测 | —" in read["data"]["report_results_markdown"]
        async with ndt.sf() as session:
            receipt = (await session.get(NdtActionRow, read["action_id"])).references
            assert await session.scalar(select(func.count()).select_from(NdtPublishedAnalysisResultRow)) == 0
        assert receipt["demo_rows_range"] == {"start": 0, "end": 3, "total": 3}
        trace = DelegationTrace("demo-read")
        trace.record(action_id="demo-r", state="succeeded", operation="demo_result_read",
                     references=receipt, error_code=None, elapsed_ms=0)
        observed = _observed_targets({}, trace.snapshot())
        assert isinstance(observed[result_id], DemoResult)
        assert observed[result_id].source_plan_version_id == request["source_plan_version_id"]
        assert "demo_calculate" not in EXPERT_OPERATIONS_BY_ROLE["ndt-report-writer"]
        denied = await report.execute(action)
        assert denied["state"] != "succeeded"
        return result_id

    result_id = asyncio.run(run())
    first = gateway.client.get(f"{RESULTS}/{result_id}")
    assert first.status_code == 200, first.text
    assert first.json()["demo_result_id"] == result_id and first.json()["data_origin"] == "synthetic"
    assert gateway.client.post(RESULTS, json=request).json() == first.json()
    assert len(gateway.client.get(RESULTS).json()) == 1
    assert gateway.client.post(RESULTS, json={**request, "raw_sha256": "f" * 64}).status_code == 409
    gateway.current_owner["id"] = "owner-b"
    assert gateway.client.get(f"{RESULTS}/{result_id}").status_code == 404
