"""Read-only inspection of NDT messages and historical tool receipts."""

import json
import re

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from app.ndt.delivery_goals import formal_draft_request
from app.ndt.roles import PUBLIC_STANDARDS_LOOKUP
from app.ndt.web_access import research_question


def extract_turn_tool_calls(turn):
    return [call for message in turn if isinstance(message, AIMessage) for call in message.tool_calls]


def _has_parallel_handoffs(messages):
    count = 0
    for message in reversed(messages):
        if isinstance(message, HumanMessage) and not message.name:
            break
        if not isinstance(message, ToolMessage) or message.name != "ndt_action":
            continue
        try:
            result = json.loads(message.content)
        except (ValueError, TypeError):
            continue
        if not isinstance(result, dict):
            continue
        data = result.get("data") or {}
        if not isinstance(data, dict):
            continue
        if "nodes" in data:
            count += sum(1 for node in data["nodes"] if node.get("data") or node.get("delegation_receipt"))
        else:
            count += int(bool(data.get("delegation_receipt") or result.get("delegation_receipt")))
        if count > 1:
            return True
    return False


def _is_public_standards_lookup(call):
    args = call.get("args")
    action = args.get("action") if isinstance(args, dict) else None
    return call.get("name") == "ndt_action" and isinstance(action, dict) and action.get("operation") == PUBLIC_STANDARDS_LOOKUP


_PROJECT_FOLLOW_UP = re.compile(
    r"(?:^|[，。！？；,;!?]|再|然后|随后|最后|并(?:且)?|还要|同时|顺便)\s*"
    r"(?:(?:请|帮我)\s*)?(?:(?:把|将)[^，。！？；,;!?]{1,24})?"
    r"(?:起草|撰写|编写|编制|生成|保存|提交|运行|重试|执行|发布|删除|修改|编辑|导出|上传|更新|联网)"
)


def _public_standards_replies(messages):
    """Identify an old, exclusively public lookup for the pending-handoff notice."""
    index = next((i for i in range(len(messages) - 1, -1, -1)
                  if isinstance(messages[i], HumanMessage) and not messages[i].name), None)
    if index is None:
        return None
    question = research_question(messages[:index + 1])
    if formal_draft_request(question) or _PROJECT_FOLLOW_UP.search(question):
        return None
    turn = messages[index + 1:]
    calls = extract_turn_tool_calls(turn)
    if not calls or not all(isinstance(call.get("id"), str) and _is_public_standards_lookup(call) for call in calls):
        return None
    call_ids = {call["id"] for call in calls}
    replies = [message for message in turn if isinstance(message, ToolMessage)
               and message.name == "ndt_action" and message.artifact == PUBLIC_STANDARDS_LOOKUP
               and message.tool_call_id in call_ids]
    return replies if {message.tool_call_id for message in replies} == call_ids else None
