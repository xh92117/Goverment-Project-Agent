"""Published report evidence works across the supported SDK output shapes."""

import asyncio
from types import SimpleNamespace

from test_ndt_document_preview import finished_iae as finished_iae
from test_ndt_sdk_plugins import analyze, install_plugin
from test_ndt_software import SOFTWARE, pole_operation, upload_pair
from test_ndt_software import software_gateway as software_gateway
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import call
from test_ndt_stage7 import ndt as ndt

from app.gateway.routers import ndt_datasets
from app.ndt.analysis.worker import NativeAnalysisWorker
from app.ndt.report_sources import analysis_report_plan, find_project_report_source, find_report_analysis_source
from app.ndt.tools import NdtTools


def test_report_source_reuses_either_sdk_but_requires_an_exact_choice_when_ambiguous(ndt, software_gateway, finished_iae):
    install_plugin("telegraphpole")
    g = software_gateway
    uploaded = upload_pair(g)
    assert uploaded.status_code == 200, uploaded.text
    package, _ = pole_operation(g.client.get(SOFTWARE).json())
    pole = analyze(g, ndt, uploaded.json(), package, conversation=True, key="pole-report")["analysis_id"]
    worker = NativeAnalysisWorker(g.session_factory, g.paths, lambda _owner: ndt_datasets.get_dataset_service())
    assert asyncio.run(worker.run_once())

    def resolve(text, **kwargs):
        return asyncio.run(find_report_analysis_source(ndt, text, **kwargs))

    pole_result = call(ndt, operation="result", analysis_id=pole)["data"]
    pole_source, _ = resolve("用刚才的电杆分析起草报告")
    assert pole_source.result_id == pole_result["result_id"]
    assert resolve("用刚才的 IAE 分析起草报告") is None

    iae_result = call(ndt, operation="result", analysis_id=finished_iae)["data"]
    assert resolve("根据检测数据出报告") is None
    assert resolve("用刚才的电杆分析起草报告")[0] == pole_source
    assert resolve(f"根据分析任务 {pole} 出报告")[0] == pole_source
    assert resolve(f"根据结果 {iae_result['result_id']} 出报告")[0].analysis_id == finished_iae
    assert resolve("根据指定的执行结果出报告", source=pole_source)[0] == pole_source
    assert resolve("根据指定的执行结果出报告", source=pole_source.model_copy(update={"output_sha256": "0" * 64})) is None

    sibling = NdtTools(ndt.datasets, ndt.sf, thread_id="other-report-thread", project_id=ndt.project_id)
    generic = "请根据当前项目已发布的结果出报告"
    pole_report = "请根据当前项目已发布的电杆分析结果出报告"
    assert asyncio.run(find_report_analysis_source(sibling, generic)) is None

    iae_publication = call(ndt, operation="result_publish", analysis_id=finished_iae, target_project_id=ndt.project_id, idempotency_key="publish-iae-report")
    assert iae_publication["state"] == "succeeded", iae_publication
    assert asyncio.run(find_project_report_source(sibling, generic)).analysis_id == finished_iae
    assert asyncio.run(find_project_report_source(sibling, pole_report)) is None
    assert asyncio.run(find_project_report_source(sibling, "根据发布结果 " + "0" * 32 + " 出报告")) is None

    published = call(ndt, operation="result_publish", analysis_id=pole, target_project_id=ndt.project_id, idempotency_key=pole_source.idempotency_key)
    assert published["state"] == "succeeded", published
    assert published["data"]["source_result_id"] == pole_source.result_id
    assert published["data"]["metrics"] == pole_result["vendor_result"]
    assert asyncio.run(find_project_report_source(sibling, pole_report)) == pole_source
    assert asyncio.run(find_project_report_source(sibling, generic)) is None
    assert asyncio.run(find_project_report_source(sibling, f"根据结果 {pole_source.result_id} 出报告")) is None
    published_id = published["data"]["published_result_id"]
    goal = SimpleNamespace(text=f"根据发布结果 {published_id} 出报告", id="g1", required_rows=[], registered_specimen_scope=False)
    assert asyncio.run(find_project_report_source(sibling, goal.text)) == pole_source
    assert asyncio.run(find_project_report_source(sibling, f"根据分析任务 {pole} 出报告")) == pole_source
    plan = asyncio.run(analysis_report_plan(sibling, goal, source=pole_source, project_published=True, allow_publication=False))
    assert [node["node_id"] for node in plan["nodes"]] == ["draft-report"]
    assert plan["nodes"][0]["report_source"] == pole_source.model_dump()
    assert plan["nodes"][0]["document_acceptance"]["intent"] == "preview"

    goal.operation = "create"
    plan = asyncio.run(analysis_report_plan(sibling, goal, source=pole_source, project_published=True, allow_publication=False))
    assert plan["nodes"][0]["required_operations"] == ["published_results", "draft_create"]
    assert plan["nodes"][0]["document_acceptance"]["intent"] == "create"

    iae_status = asyncio.run(ndt.analysis.status(ndt.project_id, finished_iae))
    asyncio.run(ndt.analysis.delete(ndt.project_id, finished_iae, expected_revision=iae_status.revision))
    assert asyncio.run(find_project_report_source(sibling, generic)) == pole_source
