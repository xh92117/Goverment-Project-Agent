"""Build the SDK-independent stages needed for a report from original project data."""

import json

from app.ndt.delivery_goals import worker_scope


def inspection_stage_goals(goals):
    """Recognize a single report chain without absorbing independent user goals."""
    if len(goals) < 2:
        return {}
    # Computing and publishing are separate stages with distinct user grants.
    by_output = {("publish" if goal.output == "analysis" and goal.operation == "publish" else goal.output): goal for goal in goals}
    outputs = set(by_output)
    if (len(by_output) != len(goals) or not {"analysis", "report"} <= outputs
            or outputs - {"standard_evidence", "plan", "analysis", "publish", "report"}
            or ("publish" in outputs and (by_output["analysis"].need != "expert" or by_output["publish"].need != "project"))
            or ("standard_evidence" in outputs and "plan" not in outputs)):
        return {}
    stage_order = [by_output[kind] for kind in ("standard_evidence", "plan", "analysis", "publish", "report") if kind in by_output]
    if any(upstream.id not in downstream.depends_on for upstream, downstream in zip(stage_order, stage_order[1:])):
        return {}
    expected = {"standard_evidence": {"read"}, "plan": {"preview", "create"}, "analysis": {"compute"},
                "publish": {"publish"}, "report": {"preview", "create"}}
    return by_output if all(goal.operation in expected[stage] for stage, goal in by_output.items()) else {}


def _stage_task(goal):
    return "\n".join(text for item in (goal.text, *goal.worker_context) if (text := worker_scope(item)))


def inspection_report_plan(goal, inputs, *, include_plan, supplements=(), stage_goals=None):
    task = _stage_task(goal)
    task += "".join("\n用户的补充要求：" + text for item in supplements if (text := worker_scope(item)))
    if not task or len(task) > 5600 or goal.operation not in {"preview", "create"}:
        return None

    nodes = []
    stage_goals = stage_goals or {}
    if any(len(_stage_task(stage)) > 5600 for stage in stage_goals.values()):
        return None
    shared = {"acceptance": "ndt_action_verified", "user_goal_ids": [goal.id], "max_attempts": 1}
    plan_dependencies = []
    plan_goal = stage_goals.get("plan")
    standard_goal = stage_goals.get("standard_evidence")
    analysis_goal = stage_goals.get("analysis")
    publication = stage_goals.get("publish")
    if include_plan and (plan_goal or not inputs.get("plan_version_id")):
        plan_intent = plan_goal.operation if plan_goal else "create"
        plan_task = _stage_task(plan_goal) if plan_goal else task
        nodes.extend([
            {
                **shared,
                "node_id": "standards",
                "worker": "ndt-standards-expert",
                "user_goal_ids": [standard_goal.id] if standard_goal else shared["user_goal_ids"],
                "task": (_stage_task(standard_goal) if standard_goal else task)
                        + "\n用 get_project 读取当前项目登记，查阅授权的适用标准及条文，提交实际采用的依据与方法限制。",
                "required_operations": ["project"],
                "require_standard_evidence": True,
                "review_answer": True,
            },
            {
                **shared,
                "node_id": "inspection-plan",
                "worker": "ndt-plan-engineer",
                "user_goal_ids": [plan_goal.id] if plan_goal else shared["user_goal_ids"],
                "task": plan_task + "\n用 get_project 读取项目条件，结合上游已核验的标准编制检测方案。"
                        + ("按授权保存，交回与所存版本完全一致的方案正文。" if plan_intent == "create" else "交回只读方案正文，供主智能体核对。"),
                "depends_on": ["standards"],
                "required_operations": ["draft_create"] if plan_intent == "create" else ["project"],
                "review_answer": plan_intent == "preview",
                "document_acceptance": {"kind": "plan", "intent": plan_intent,
                                        "required_rows": list(plan_goal.required_rows) if plan_goal else [],
                                        **({"registered_specimen_scope": True} if plan_goal and plan_goal.registered_specimen_scope else {})},
            },
        ])
        plan_dependencies = ["inspection-plan"]

    dataset = inputs["dataset"]
    nodes.extend([
        {
            **shared,
            "node_id": "submit-analysis",
            "worker": "ndt-data-analyst",
            "user_goal_ids": [analysis_goal.id] if analysis_goal else shared["user_goal_ids"],
            "task": (_stage_task(analysis_goal) if analysis_goal else task) + "\n只使用下列数据。匹配可用操作，读取其 SOP 并预检，确认兼容后提交分析；遇到歧义或缺项则澄清。"
                    "\n数据：" + json.dumps(dataset, ensure_ascii=False),
            "dataset_source": dataset,
            "source_plan_version_id": inputs.get("plan_version_id") if not plan_dependencies else None,
            "depends_on": plan_dependencies,
            "required_operations": ["submit"],
        },
        {
            **shared,
            "node_id": "accept-analysis",
            "worker": "ndt-data-analyst",
            "max_attempts": 2,
            "user_goal_ids": [analysis_goal.id] if analysis_goal else shared["user_goal_ids"],
            "task": (_stage_task(analysis_goal) if analysis_goal else task)
                    + "\n等待上游任务的已接纳分析结果，读取结构化数据及使用限制。",
            "depends_on": ["submit-analysis"],
            "acceptance": "analysis_succeeded",
            "required_operations": ["result"],
        },
        {
            **shared,
            "node_id": "publish-result",
            "worker": "ndt-data-analyst",
            "user_goal_ids": [publication.id] if publication else shared["user_goal_ids"],
            "task": (_stage_task(publication) if publication else task) + "\n对上游已接纳结果发起发布确认。按项目审批处理，执行结果只有在确认后才可交给报告专家。",
            "depends_on": ["accept-analysis"],
            "required_operations": ["result_publish"],
        },
        {
            **shared,
            "node_id": "write-report",
            "worker": "ndt-report-writer",
            "task": task + "\n读取本次绑定的已发布检测结果，使用实际字段和相应依据编写报告。"
                    "达到本次交付要求后交回标记完整的报告正文。",
            "depends_on": ["publish-result"],
            "required_operations": ["published_results", "draft_create"] if goal.operation == "create" else ["published_results"],
            "document_acceptance": {"kind": "report", "intent": goal.operation, "required_rows": list(goal.required_rows),
                                    **({"registered_specimen_scope": True} if goal.registered_specimen_scope else {})},
        },
    ])
    return {"operation": "plan", "nodes": nodes}
