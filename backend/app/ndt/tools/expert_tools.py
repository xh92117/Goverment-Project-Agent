"""Role-filtered project tools. NdtTools.execute owns the durable action and trace."""

from app.ndt.tools.lead_tools import flat_tool
from deerflow.tools.ndt_protocol import EXPERT_NAMES, EXPERT_TOOLS

_DESCRIPTIONS = {
    "project": "读取当前项目登记内容、方法和试件。",
    "capabilities": "查看当前项目可用的分析能力。",
    "deliverables": "列出当前项目的成果和版本。",
    "draft_read": "按成果和版本分页读取不可变正文。续页沿用同一 version_id。",
    "draft_create": "创建已获派的草稿，正文不含显示边界。重试沿用原幂等键。",
    "draft_update": "按预期版本修改已获派的草稿，重试沿用原幂等键。",
    "published_results": "读取已发布到当前项目的分析结果。",
    "demo_result_list": "分页列出演示结果，不能作为真实检测数据。",
    "demo_result_read": "按演示结果编号分页读取测点。",
    "demo_input_check": "校验单份演示观测数据。顶层填写 dataset_id、dataset_version、raw_sha256 和 input_format，无 inputs 列表。",
    "demo_calculate": "仅按明确要求计算并保存单份演示结果。顶层填写 dataset_id、dataset_version、raw_sha256、input_format，可选 source_plan_version_id，无 inputs 列表。",
    "datasets": "分页查找当前项目的数据集和版本。",
    "dataset": "按固定版本读取数据集元数据。",
    "analyses": "分页列出当前项目的分析任务。",
    "software_catalog": "列出可用的软件和操作。",
    "software_match": "按顶层 goal 和 inputs 列表匹配分析软件。每项填写已绑定的 dataset_id、dataset_version 和 raw_sha256。",
    "software_sop": "用目录返回的 software_id、software_version、package_sha256、operation_id 读取执行规程。",
    "software_preflight": "逐项预检，可能需要审批。顶层填写 software_id、software_version、package_sha256、operation_id 和 inputs 列表，每项绑定一个数据版本。",
    "submit": "提交一项通过预检的输入。数据字段、配方版本、软件版本、包摘要及 idempotency_key 均放顶层，无 inputs 列表。排队后仍须核验结果。",
    "status": "查看分析状态。",
    "result": "获取分析服务接纳的结果，可限时等待。",
    "result_publish": "将已接纳的分析结果发布到指定项目。",
    "wait_parameters": "登记缺失的分析参数，等待用户提供。",
    "resume": "按原等待记录继续处理参数。",
    "analysis_cancel": "按预期修订取消分析。",
    "analysis_retry": "按预期修订重试分析。",
    "trace": "分页查询本会话的操作记录。",
}


def audited_ndt_tool(operation_name):
    """A flat binding can reach business handlers only via the durable action ledger."""
    def register(authorize):
        async def run(action, runtime):
            if action.operation != operation_name:
                raise PermissionError("Project operation mismatch")
            operations, scope = await authorize(action)
            return await operations.execute(action, allowed_operations=scope, runtime=runtime)

        return run

    return register


def expert_tools(operations, scope, draft_kind):
    def project_tool(op):
        @audited_ndt_tool(op)
        async def authorize(action):
            # Bound workers already enforce their assigned role inside execute.
            if draft_kind and operations.expert_role is None and op in {"draft_create", "draft_update"}:
                await operations.check_action_permissions(action, allowed_operations=scope, draft_kind=draft_kind)
            return operations, scope

        return flat_tool(EXPERT_NAMES[op], op, _DESCRIPTIONS[op], authorize, draft_kind=draft_kind)

    return [project_tool(op) for op in EXPERT_TOOLS.values() if op in scope] + [
        tool for tool in operations.knowledge_tools() if tool.name in scope]
