from typing import Literal

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field

from app.ndt.delivery_goals import CurrentRoute, GoalResult, bind_dispatch, worker_scope
from app.ndt.integrations import WEB_TOOL_NAMES
from app.ndt.orchestrator.inputs import _STANDARD_WEB_INSTRUCTION


class LookupFollowup(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    goal_id: str = Field(min_length=1, max_length=20)
    gap: str = Field(min_length=1, max_length=500, description="指出仍会改变原问题答案的具体缺项。")
    query: str = Field(min_length=1, max_length=500, description="围绕缺项提出新的查证方向。联网时从用户原目标原样摘录查询范围。")
    source: Literal["local", "web"]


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
        description="引用本轮已完成ndt_action委派/计划的tool_call_id；professional也可引用当前批次已逐项核实且无写副作用的研究交接，formal_document仍须完成执行回执；所有实质答复均须引用相应目标的回执。")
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
    mode: Literal["direct_answer", "clarify", "delegate"]
    goals: list[CurrentRoute] = Field(default_factory=list, max_length=32)
    answer: str = Field(default="", max_length=4000)
    question: str = Field(default="", max_length=1000)


ROUTE_TOOL = StructuredTool.from_function(_lead_delivery_only, name="route_request", args_schema=IntakeRouteDecision,
    description="识别本轮目标。仅自足普通问答可填 answer，澄清只填 question，委派填写 goals。")
SUBMIT_TOOL = StructuredTool.from_function(_lead_delivery_only, name="submit_delivery", args_schema=FinalDeliveryVerdict,
    description="核对真实回执，按目标提交交付、引用与缺口。")



LEGACY_PLAN_REVIEW_TOOL = PLAN_SEMANTIC_REVIEW_TOOL.model_copy(update={"name": "ndt_plan_review"})
