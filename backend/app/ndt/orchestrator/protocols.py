from typing import Literal
from uuid import uuid4

from langchain.agents.middleware.types import ModelResponse
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field

from app.ndt.delivery_goals import CurrentRoute, GoalResult, bind_dispatch, worker_scope
from app.ndt.integrations import WEB_TOOL_NAMES
from app.ndt.kb.access_sop import STANDARD_READ_OPERATIONS, STANDARD_SEARCH_OPERATIONS
from app.ndt.tool_protocol import dispatch_call

_STANDARD_WEB_INSTRUCTION = (
    "优先核对发布机关、官方目录和可核验的公开正文。目录可以支持标准编号、版本、状态和实施日期。"
    "技术限值和适用条件须有对应版本的条款原文。仅找到部分依据时，逐项交付已核实信息与缺口。")


class LookupFollowup(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    goal_id: str = Field(min_length=1, max_length=20)
    gap: str = Field(min_length=1, max_length=500, description="指出仍会改变原问题答案的具体缺项。")
    query: str = Field(min_length=1, max_length=500, description="围绕缺项提出新的查证方向。联网时从用户原目标原样摘录查询范围。")
    source: Literal["local", "web"]


def _web_allowed(ctx, goal):
    return (ctx.web_search_enabled and not ctx.local_only and ctx.standard_web_available
            and not goal.constraints.get("library") and goal.constraints.get("on_miss") != "stop"
            and ctx.delegation_enabled and ctx.action_available and ctx.research_run is not None
            and ctx.research_run.can_continue_work()
            and not any(ctx.dispatches[key].get("standard_web_goal") == goal.id for key in ctx.bound_calls))


def _lookup_order(ctx, action, **metadata):
    return ModelResponse(result=[AIMessage(content="", tool_calls=[
        dispatch_call(ctx, action, uuid4().hex)],
        additional_kwargs={"ndt_delivery_validated": True, "ndt_dispatch_scope": ctx.scope_key, **metadata})])


def standard_web_order(ctx, goal):
    scope = worker_scope(goal.text)
    if not _web_allowed(ctx, goal) or not scope or len(scope) + len(_STANDARD_WEB_INSTRUCTION) + 1 > 12000:
        return None
    return _lookup_order(ctx, {"operation": "delegate_temporary", "role": "公开标准资料核验",
        "task": scope + "\n" + _STANDARD_WEB_INSTRUCTION, "tools": sorted(WEB_TOOL_NAMES),
        "user_goal_ids": [goal.id]}, ndt_standard_web_goal=goal.id)


def standard_observations(data):
    """Knowledge tools and business actions record their audited reads in separate fields."""
    receipt = data.get("delegation_receipt", {})
    if receipt.get("schema_version") != "ndt-delegation-receipt-v1":
        return set()
    tools = receipt.get("tool_results") or {}
    observed = ({a.get("operation") for a in receipt.get("actions", []) if a.get("state") == "succeeded"}
                | set(tools.get("by_name", {})) | set(tools.get("failed_by_name", {})))
    return observed & (STANDARD_READ_OPERATIONS | STANDARD_SEARCH_OPERATIONS)


def lookup_followup(ctx, verdict, rows):
    """Continue a real gap once. Do not repeat the completed siblings or export the review notes."""
    from app.ndt.orchestrator.delivery import branch_value

    if not ctx.action_available or ctx.formal_draft or ctx.review_retry:
        return None
    history = [m for key in ctx.bound_calls if (m := ctx.dispatches[key].get("lookup"))]
    for mark in history:
        for row in rows:
            saved = mark.get("completed", {}).get(row.goal_id)
            current = {b["call_id"]: b["digest"] for b in ctx.branches(row.goal_id, completed=True)}
            if saved and saved.get("digests") and all(current.get(k) == v for k, v in saved["digests"].items()):
                row.answer, row.source_call_ids, row.status = saved["answer"], list(saved["digests"]), "completed"
            if row.goal_id == mark["goal_id"] and row.status == "partial":
                row.answer += "\n补查后仍有部分依据待核实，相关结论仍待核验。"
    followup = verdict.lookup_followup
    if not followup or any(m["goal_id"] == followup.goal_id for m in history):
        return None
    gid = followup.goal_id
    goal = next((g for g in ctx.goals if g.id == gid and g.need in {"standard", "unclassified"}), None)
    if (not goal or goal.constraints.get("on_miss") == "stop"
            or not all(any(r.goal_id == gid and r.status != "completed" for r in group) for group in (rows, verdict.goal_results))):
        return None
    records = {(m.id, m.tool_call_id): m for m in ctx.turn if isinstance(m, ToolMessage)}
    searches = {op for b in ctx.branches(gid) if b["call_id"] in ctx.bound_calls
                for op in standard_observations(branch_value(b, records)) if op in STANDARD_SEARCH_OPERATIONS}
    if not searches:
        return None
    action = _lookup_followup_action(goal, followup, goals=ctx.goals, local_searches=searches, web_allowed=_web_allowed(ctx, goal),
                                     supplements=ctx.active_inputs[1:], supplement_owners=ctx.supplement_owners)
    if action:
        completed = {r.goal_id: {"answer": r.answer, "digests": {
            b["call_id"]: b["digest"] for b in ctx.branches(r.goal_id, completed=True) if b["call_id"] in r.source_call_ids}}
            for r in rows if r.status == "completed" and r.source_call_ids}
        return _lookup_order(ctx, action, ndt_lookup_followup={"goal_id": gid, "completed": completed},
                             ndt_standard_web_goal=gid if followup.source == "web" else None)


def _lookup_followup_action(goal, followup, *, goals, local_searches, web_allowed, supplements, supplement_owners):
    original = worker_scope(goal.text)
    if not original:
        return None
    if followup.source == "web":
        # Only authored public scope can cross the local/web boundary.
        if web_allowed and followup.query in original:
            return {"operation": "delegate_temporary", "role": "公开标准资料核验",
                    "task": followup.query + "\n" + _STANDARD_WEB_INSTRUCTION,
                    "tools": sorted(WEB_TOOL_NAMES), "user_goal_ids": [goal.id]}
        return None
    if not local_searches or " ".join(followup.query.split()).casefold() == " ".join(original.split()).casefold():
        return None
    tools = local_searches | {read for search, read in (
        ("search_public_standards", "read_public_standard"),
        ("search_private_standards", "read_private_standard")) if search in local_searches}
    action = {"operation": "delegate_temporary", "role": "本地标准证据补查",
              "task": original, "tools": sorted(tools), "user_goal_ids": [goal.id]}
    try:
        action = bind_dispatch(goals, action, supplements=supplements, supplement_owners=supplement_owners)
    except ValueError:
        return None
    action["task"] += (f"\n只查本地知识库，禁止联网。\n本次只补核以下缺项：{followup.gap}"
                       f"\n可尝试的新检索条件：{followup.query}")
    return action


class FinalDeliveryVerdict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    kind: Literal["general", "professional", "formal_document"] = Field(description="交付主智能体已核对的子任务结果。")
    answer: str = Field(default="", max_length=20000, description="单目标答复；多目标使用 goal_results 逐项作答。")
    source_call_ids: list[str] = Field(default_factory=list, max_length=16,
        description="引用本轮已完成委派/计划的tool_call_id；professional也可引用当前批次已逐项核实且无写副作用的研究交接，formal_document仍须完成执行回执；所有实质答复均须引用相应目标的回执。")
    goal_results: list[GoalResult] = Field(default_factory=list, max_length=32,
        description="有多个独立目标时逐项给出服务器列出的 goal_id、答复和对应的委派编号。缺证据写 gap。")
    lookup_followup: LookupFollowup | None = Field(default=None,
        description="仅在标准查询仍有影响答案的缺项，且有可行的新检索方向时填写。证据充分即可提交交付。")


LeadReview = FinalDeliveryVerdict


class LeadDelivery(LeadReview):
    kind: Literal["route", "general", "professional", "formal_document"]
    routes: list[CurrentRoute] = Field(default_factory=list, max_length=32,
        description="kind=route 时区分独立结果、交付要求和执行方法，逐段摘录原文并明确归属；其他类型留空。")


def _lead_delivery_only(**kwargs):
    raise RuntimeError("Lead delivery is consumed before tool execution")


LEAD_DELIVERY_TOOL = StructuredTool.from_function(_lead_delivery_only, name="ndt_delivery", args_schema=LeadDelivery,
    description="声明目标，或复核并交付绑定真实委派回执的答复。服务端验证后显示answer，不执行写入，不授予工程批准。")
LEAD_REVIEW_TOOL = StructuredTool.from_function(_lead_delivery_only, name="ndt_delivery", args_schema=LeadReview,
    description="复核本轮实际子任务回执，以对应来源编号提交已核验的结果。缺证据的目标标为 gap。")


class PlanSemanticReview(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["accept", "hold"] = Field(description="符合原工单和验收要求填 accept，有缺口填 hold。")
    note: str = Field(min_length=10, max_length=1000, pattern=r"\S", description="根据交付原文说明具体符合项或缺口。")


PLAN_SEMANTIC_REVIEW_TOOL = StructuredTool.from_function(_lead_delivery_only, name="submit_plan_review", args_schema=PlanSemanticReview,
    description="只复核当前已核对原文的一个计划节点，提交明确判断和依据，不填写计划编号、哈希或修订。")

class IntakeRouteDecision(BaseModel):
    """One routing declaration. The server checks task scope before any direct answer."""

    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    mode: Literal["direct_answer", "clarify", "delegate", "document_help"]
    clarification_field: Literal["plan_title"] | None = Field(default=None,
        description="仅在询问当前项目中要查阅的已存方案名称时使用。")
    goals: list[CurrentRoute] = Field(default_factory=list, max_length=32,
        description="一次列全独立成果及依赖。仅无依赖的单一本地自足答复或单个文件交付可用 task=@current_request。"
                    "多个目标、项目操作、标准核验或外部取证必须分别摘录用户原文。")
    answer: str = Field(default="", max_length=4000)
    question: str = Field(default="", max_length=1000)


ROUTE_TOOL = StructuredTool.from_function(_lead_delivery_only, name="route_request", args_schema=IntakeRouteDecision,
    description="仅从用户原文提取目标。自足普通问答可填 answer，澄清只填 question，委派填写 goals。多目标禁止 @current_request。")
SUBMIT_TOOL = StructuredTool.from_function(_lead_delivery_only, name="submit_delivery", args_schema=FinalDeliveryVerdict,
    description="核对真实回执，按目标提交交付、引用与缺口。")


LEGACY_PLAN_REVIEW_TOOL = PLAN_SEMANTIC_REVIEW_TOOL.model_copy(update={"name": "ndt_plan_review"})
