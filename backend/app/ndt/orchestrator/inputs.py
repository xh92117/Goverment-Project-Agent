import asyncio
import re

from app.ndt.delegation import executable_plan_call
from app.ndt.delivery_goals import _QUOTED, operation_prohibition, worker_scope
from app.ndt.kb.retrieval import standard_number_aliases
from app.ndt.roles import READ_ONLY_OPERATIONS

_EXPLICIT_LOOKUP = re.compile(r"^\s*(?:(?:请你|请|麻烦|帮我|能否|可以)\s*){0,2}(?:查询|查找|查一下|搜索|检索|联网查)")
_ASK_FIRST = re.compile(r"(?:请)?先(?:只|仅)?(?:问我|向我(?:提问|确认|询问)|跟我确认)|(?:等我|收到).{0,16}再(?:写|起草|生成)")
_NO_ASK = re.compile(r"(?:不要|不用|无需|不必|不需要|别|避免)\s*(?:再|你)?\s*(?:先|再)?(?:追问|提问|询问|问我|向我(?:提问|确认|询问)|跟我确认)")
_ANSWERED_ASK_FIRST = re.compile(
    r"(?<![^。！？；;，,\n])\s*"
    r"(?P<premise>我(?:还)?(?:没|尚未)(?:有)?告诉你(?P<missing>[^。！？；;，,\n]{1,32})[。，,]\s*)?"
    r"(?:请)?先(?P<exclusive>只|仅)?(?:问我|向我(?:提问|确认|询问)|跟我确认)(?P<field>[^。！？；;，,\n]{1,40})"
    r"[，,]\s*(?:等我(?:回答|确认|回复)|收到(?:我的)?(?:回答|回复))后?再"
    r"(?P<followup>(?:查询|查看|核对|核验|查|处理|撰写|写|起草|生成)(?P<detail>[^。！？；;\n]*))"
    r"(?P<stop>[。！？；;]?)(?=$|(?<=[。！？；;])|\n)"
)
_CLARIFIED_TITLE = re.compile(r"\s*(?:(?:[^，。！？；;\n]{0,24}?)(?:标题|名称)(?:是|为|叫|\s*[:：])\s*)?"
                              r"(?:「([^」\n]{1,255})」|《([^》\n]{1,255})》|“([^”\n]{1,255})”)\s*[。！!]?\s*")
_SAVED_PLAN_LOOKUP = re.compile(r"(?:请\s*)?(?:只|仅)?\s*(?:核对|核验|查询|查看|确认|列出)\s*"
                                r"(?:当前|本)项目(?:的|中)?\s*(?:已保存|已归档|已入库)的?(?:检测|检验)?(?:方案|计划)"
                                r"(?:的)?(?:各|所有)?(?:有效|已保存)?版本[。！!]?")
_NO_PUBLISH = re.compile(r"(?:不要|不用|无需|不必|不需要|不能|别|不)\s*(?:先|再)?\s*(?:发布|推送)")
_NO_STANDARD_LOOKUP = re.compile(r"(?:不要|无需|不用|不必|禁止|不)\s*(?:查询|查找|查阅|检索|搜索|引用|查)"
                                 r"\s*(?:任何|相关)?(?:的)?(?:标准|规程|规范)(?:原文|条款)?")
_STANDARD_WEB_INSTRUCTION = (
    "优先核对发布机关、官方目录和可核验的公开正文。目录可以支持标准编号、版本、状态和实施日期。"
    "技术限值和适用条件须有对应版本的条款原文。仅找到部分依据时，逐项交付已核实信息与缺口。")
_STANDARD_NUMBER = re.compile(r"(?:标准(?:编号|号)?[是为：:\s]*|(?<![A-Z])(?=(?:GB|JB|NB|JGJ|DL|Q|T)(?:/|\s+\d)))"
                              r"([A-Z][A-Z0-9/－—–-]*(?:\s+\d+[.\d－—–-]*)?)", re.I)
_NUMBER_DASHES = str.maketrans("－—–", "---")


def standard_lookup(text, identified):
    topic = identified or any(word in text for word in ("规程", "规范", "标准"))
    return topic and any(word in text for word in (
        "查", "检索", "核对", "核验", "核实", "原文", "依据哪", "规定了什么", "有何要求", "有什么要求", "要求是什么", "怎么规定"))


def _resume_after_clarification(question, answered_prompts):
    """Remove only an ask-and-wait step answered by a matched clarification receipt."""
    pending = list(answered_prompts)

    def satisfied(match):
        field = match["field"].strip()
        for index, prompt in enumerate(pending):
            if field and field in prompt:
                pending.pop(index)
                premise = "" if match["missing"] == field else (match["premise"] or "")
                followup = match["followup"] + match["stop"] if match["detail"].strip() else ""
                return premise + followup
        return match[0]

    return _ANSWERED_ASK_FIRST.sub(satisfied, question).strip() or question


def _only_clarification_field(text):
    # Match the user's instruction, never an example inside quoted material.
    visible = _QUOTED.sub(lambda match: " " * len(match[0]), text)
    steps = list(_ANSWERED_ASK_FIRST.finditer(visible))
    if len(steps) == 1 and (step := steps[0])["exclusive"]:
        start, end = step.span("field")
        return text[start:end].strip()
    return ""


def _clarified_plan_lookup(original_goal, fields):
    if len(fields) != 2 or not re.search(r"标题|名称", fields[1][0]):
        return None
    title = _CLARIFIED_TITLE.fullmatch(fields[1][1])
    if not title:
        return None
    parts = [part.strip() for part in re.findall(r"[^。！!；;\n]+[。！!；;]?", original_goal) if part.strip()]
    if parts and _SAVED_PLAN_LOOKUP.fullmatch(parts[0]) and all(operation_prohibition(part) for part in parts[1:]):
        return parts[0], next(value for value in title.groups() if value)
    return None

_DELEGATION_UNAVAILABLE = "正式文稿尚未取得有效的子智能体交付，本次不能直接生成正文。请稍后重试或启用子智能体。"
_LOOKUP_UNAVAILABLE = "本轮回答未通过来源或交付核验，不能作为可靠结论。已保留执行记录和资料缺口；这不代表目标资料不存在。"
_DOCUMENT_HELP = re.compile(
    r"\s*(?:请问|请|那)?\s*(?:查看正文在哪|(?:方案|报告)?(?:正文|草稿)(?:入口)?"
    r"(?:在哪[里儿]?|在哪里|怎么(?:查看|打开|编辑)|如何(?:查看|打开|编辑))"
    r"|(?:在哪里|在哪|怎么|如何)(?:查看|打开|编辑)(?:方案|报告)?(?:正文|草稿))[？?。！!\s]*\Z"
)


def project_acknowledgement(text):
    return text.strip().rstrip("。！!").strip() in {"请继续", "继续", "可以的", "可以继续"}


_REPORT_PUBLICATION_NEEDED = (
    "本轮查询时，当前项目没有已发布的检测结果。请在分析结果中确认并发布要引用的结果，再在本对话中请我生成报告。"
)


def _observed_lookup(data, *, standard=False, clauses=(), numbers=(), pages=None):
    receipt = data.get("delegation_receipt") or {}
    if standard:
        evidence = data.get("knowledge_evidence") or {}
        if evidence.get("status") not in {"available", "paged"}:
            return False
        key = (evidence.get("handoff_id"), evidence.get("manifest_sha256"))
        sources = evidence.get("sources") or (pages or {}).get(key, [])
        standards = [
            source for source in sources
            if isinstance(source, dict) and isinstance(source.get("content"), str)
            and source["content"].strip() and source.get("kind") not in {"llm_wiki_summary", "wiki_summary"} and (
                (source.get("reference") or {}).get("schema_version") == "ndt-evidence-v1"
                or (source.get("metadata") or {}).get("standard_number")
            )
        ]
        if clauses:
            # Different delegations can supply different clauses of the same goal.
            return any(target.sources(standards) for target in clauses)
        if numbers:
            return any(numbers.intersection(standard_number_aliases(
                str(meta.get("standard_number") or "").translate(_NUMBER_DASHES), str(meta.get("edition") or "")
            )) for source in standards if (meta := source.get("metadata")))
        return bool(standards)
    controls = {"ndt_action", "stage_progress", "research_progress", "ask_clarification", "write_file", "str_replace"}
    return (bool(data.get("knowledge_evidence"))
            or any(item.get("state") == "succeeded" and item.get("operation") in READ_ONLY_OPERATIONS
                   for item in receipt.get("actions", []))
            or bool(set(receipt.get("tool_results", {}).get("by_name", {})) - controls))


async def _confirmed_empty_standard_search(control, phases, goal, clauses):
    """Use the authenticated worker's exact, current search, not its free-form conclusion."""
    if not control or not phases or len(clauses) != 1:
        return False
    clause, = clauses
    if not all((clause.standard, clause.edition, clause.clause)):
        return False
    from app.ndt.kb.handoff import knowledge_search_key
    from app.ndt.kb.runtime import standard_search_revision

    authored = "\n".join((worker_scope(goal.text), *goal.worker_context))
    libraries = {"公共": "public", "私人": "private", "个人": "private"}
    scopes = {libraries[name] for name in re.findall(r"(公共|私人|个人)(?:标准库|知识库)", authored)}
    if len(scopes) != 1:
        return False
    scope, = scopes
    operation = f"search_{scope}_standards"
    with control.state_lock:
        rows = [row for phase in phases for row in control.state["children"].get(phase, {}).get("knowledge_queries", {}).values()
                if row.get("goal_id") == goal.id and row.get("operation") == operation]
    if not rows:
        return False
    targets = set()
    for standard in standard_number_aliases(clause.standard, clause.edition):
        search = {"standard_number": standard, "edition": clause.edition, "clause_number": clause.clause}
        for filters in (search, {**search, "statuses": ["current", "unknown"]}):
            targets.add(knowledge_search_key({"name": operation, "args": {"search_request": filters}})["target"])
    exact = [row for row in rows if row["target"] in targets]
    if not exact:
        return False
    revision = await asyncio.to_thread(standard_search_revision, control.store.owner, scope)
    current = [row for row in exact if revision and row.get("source_revision") == revision]
    for row in current:
        statuses = {item.get("status") for item in row.get("source_statuses", {}).values()}
        if row.get("outcome") != "empty" or row.get("candidates") or not ("empty" in statuses <= {"empty", "not_configured"}):
            return False
    return bool(current)


# Finite fallback catches known engineering claims mislabeled as general. The
# primary boundary is typed delivery plus server receipts/mode, not intent regex.
_ENGINEERING_CONTENT = re.compile(r"无损检测|检测报告|检测方案|电杆|测点|缺陷|校准|检测(?:合格|不合格|结果)|(?:标准|规范).{0,20}(?:条款|限值)|工程判定|超声|磁粉|射线|渗透检测")


def needs_receipt(text):
    """A self-contained answer cannot imply an external read, write or professional verdict."""
    evaluation = ("检测" in text or "检验" in text) and any(
        term in text for term in ("合格", "结果", "分析", "数据", "判定", "评定", "达标", "符合", "结论"))
    return (evaluation or _ENGINEERING_CONTENT.search(text) or _STANDARD_NUMBER.search(text)
            or any(verb in text for verb in ("写入", "保存", "发布", "提交", "发送", "上传", "读取", "联网", "审批", "鉴定", "验收"))
            or any(scope in text for scope in ("本项目", "这个项目", "当前项目", "该项目", "项目中", "附件", "项目数据", "项目资料"))
            or any(verb in text for verb in ("查", "打开", "分析", "根据", "依据", "导出", "修改", "审阅"))
            and any(obj in text for obj in ("项目", "文件", "标准", "规范", "条款", "报告")))


def _dispatches_worker(call):
    action = (call.get("args") or {}).get("action")
    return (call.get("name") == "ndt_action" and isinstance(action, dict)
            and (action.get("operation") in {"delegate", "delegate_temporary"} or executable_plan_call(action)))
