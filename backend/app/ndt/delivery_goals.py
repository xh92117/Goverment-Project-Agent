"""User-scoped goal boundaries and source coverage for the lead's final delivery."""

import re
from dataclasses import dataclass, field, replace
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.ndt.kb.retrieval import normalize_number, standard_number_aliases
from app.ndt.review_sections import explicitly_requested_section
from app.ndt.roles import EXPERT_DRAFT_KINDS, READ_ONLY_OPERATIONS

GoalOutput = Literal["answer", "standard_evidence", "plan", "analysis", "report", "review"]
GoalOperation = Literal["read", "preview", "create", "update", "compute", "review", "publish"]
_OPERATIONS_BY_OUTPUT = {
    "answer": {"read"},
    "standard_evidence": {"read"},
    "plan": {"read", "preview", "create", "update"},
    "analysis": {"read", "compute", "publish"},
    "report": {"read", "preview", "create", "update"},
    "review": {"review"},
}
_DOCUMENT_WRITE_BY_INTENT = {"create": "draft_create", "update": "draft_update"}
_DOCUMENT_OUTPUTS = set(EXPERT_DRAFT_KINDS.values())
_REGISTERED_ITEMS = r"(?:受检)?(?:试件|试样|样品|构件|工件|模型桩|桩|测点)"
_PROJECT_REGISTRY = r"(?:本项目|当前项目|本工程|当前工程)(?:中|内|里|下)?(?:的)?"
_ALL_ITEMS = r"(?:全部(?:的)?|所有(?:的)?|每(?:一)?(?:个|件|根|组|处|条)?)"
_REGISTRATION = r"(?:已登记|登记|在册)"
_REGISTERED_SCOPE = re.compile(
    rf"{_PROJECT_REGISTRY}\s*(?:{_REGISTRATION}(?:的)?\s*{_ALL_ITEMS}|{_ALL_ITEMS}\s*{_REGISTRATION}(?:的)?)\s*{_REGISTERED_ITEMS}"
    rf"|{_PROJECT_REGISTRY}\s*{_REGISTRATION}(?:的)?\s*{_REGISTERED_ITEMS}\s*(?:全部|逐一|逐件)"
    rf"|{_ALL_ITEMS}\s*{_PROJECT_REGISTRY}\s*{_REGISTRATION}(?:的)?\s*{_REGISTERED_ITEMS}"
    rf"|{_ALL_ITEMS}\s*{_REGISTERED_ITEMS}\s*(?:均)?(?:已)?登记(?:在|于){_PROJECT_REGISTRY}"
    r"|\b(?:all|each of the)\s+(?:(?:registered|recorded)\s+(?:specimens|test pieces|test points|piles)"
    r"|(?:specimens|test pieces|test points|piles)\s+(?:currently\s+)?(?:registered|recorded))"
    r"\s+(?:in|for)\s+(?:this|the current)\s+project\b",
    re.I,
)
_NEGATED_SCOPE = re.compile(
    r"(?:不要|无需|不必|不需要|不能|别|并非|不是|勿)(?:再|逐项|一一|全部|按|为|对|向|给|将|把|使用|列出|列入|纳入|包含|处理|覆盖|针对|\s)*$"
    r"|\b(?:do not|don't|need not|not to)(?:\s+(?:use|include|list|cover|process|draft|for))*\s*$",
    re.I,
)
_SCOPE_EXCEPTION = re.compile(
    rf"(?:除(?!非)[^，。；;\n]{{1,120}}(?:除外|以外|之外|外)|(?:不包括|不包含|先排除|排除)\s*(?:{_REGISTERED_ITEMS}|[A-Za-z0-9])"
    rf"|(?:仅|只)(?:处理|覆盖|列出|纳入|保留|选用|选择|针对|使用|对|为|按)\s*(?:部分|其中|下列|以下|[A-Za-z0-9]))"
    r"|\b(?:except(?: for)?|exclude|only include)\s+\w",
    re.I,
)
_AGGREGATE_ONLY = re.compile(
    r"(?:不|无需|不需要)(?:再)?(?:列示|列出|逐一列出|逐件列出)?(?:逐件明细|试件编号|试件清单|试件表)"
    r"|(?:只|仅)(?:需|要)?(?:输出|提供|列出|给出)?(?:汇总|总数|总量)|\b(?:summary|totals?) only\b",
    re.I,
)
_SCOPE_PREFIX = re.compile(
    r"(?:为|对|给|将|把|面向|针对|根据|依据|按|使用|覆盖|列出|列入|纳入|写入|包含|包括|列示|范围[：:])\s*$"
    r"|\b(?:for|cover|list|include|use|address|based on)\s*$", re.I,
)
_SCOPE_SUFFIX = re.compile(
    r"^\s*(?:(?:均|都|逐件|逐一|一并|全部|各自)?(?:须|要|应|需要|需|请)?(?:纳入|列入|列出|写入|覆盖|编制|生成|起草|更新)"
    r"|(?:must|should|shall)\s+(?:be\s+)?(?:listed|covered|included))",
    re.I,
)
_EXAMPLE_OR_CONDITION = re.compile(r"(?:如果|假如|假设|例如|譬如|举例|示例)|\b(?:if|suppose|for example)\b", re.I)

USER_SUPPLEMENT = "\n用户补充："
_WORK_STEP = "\n本次执行原请求中的步骤："
_SOURCE_CONTEXT = "\n仅用于识别所指来源的用户原文："
_SOURCE_REFERENCE = re.compile(r"(?:同一(?:份|个|篇|条|则)?|上述|前述)([\u4e00-\u9fff]{2})|\b(?:the same|aforementioned)\s+(\w+)", re.I)


SUPPLIED = re.compile(r"(?:根据|仅按|解读|摘要|总结|改写|翻译|润色|解释)(?:以下|下[面列述]|给定|题中|这[些份段条篇则组]|(?:我|已)提供)|(?:是|指|表示)什么[？?。]*$|什么是")
_NEXT_REQUEST = r"(?:另外|另行|其次|以及|然后|再[请让]?|并请|也请|还请|同时请|第[二三四五六七八九十\d]+(?:件|项|个目标))"
_LIST_ITEM = re.compile(r"(?:^|(?<=[\s。；;：:]))(?:[-*•]\s+|(?:\d+|[一二三四五六七八九十]+)[、.)）](?!\d)\s*|[（(](?:\d+|[一二三四五六七八九十]+)[）)]\s*)", re.M)
_BOUNDARY = re.compile(r"[;；\n]+|[。！？!?，,]\s*(?=" + _NEXT_REQUEST + r")|\s+(?:and then|and also|then)\s+", re.I)
_QUALIFIER = re.compile(r"^(?:请)?(?:不要|不用|不得|不必|无需|仅限|仅供|只需|如果|若|除非|即使|以便)")
_QUOTED = re.compile(r'“[^”]*”|「[^」]*」|《[^》]*》|"[^"\n]*"')
_LEAD_ONLY = re.compile(r"(?:^|[，,。；;\n])\s*(?:(?:以下|下面|后面)(?:内容|信息|材料)?(?:只|仅)?(?:留在|保留在|供|给)"
                        r"(?:主会话|主智能体)|(?:仅供|只供)(?:主会话|主智能体)(?:使用|查看)?|"
                        r"(?:keep (?:the )?following (?:in|for) (?:the )?(?:lead|parent)(?: chat)?|(?:lead|parent)[ -]only))\s*[:：]", re.I)
_ENUMERATION = re.compile(
    r"(?:(?:请你|请)?(?:分别|逐项|帮我)?(?:完成|处理|回答|做|交付)(?:以下|下面|下列|这)?"
    r"(?:(?P<zh>[两一二三四五六七八九十\d]+)[个项件](?:独立)?(?:事项|事情|任务|问题|请求|成果|目标|事)?|(?:各项|各个)?(?:任务|问题|事项))"
    r"|(?:please\s+)?(?:complete|answer|perform|address)\s+(?:(?:the|these|following|each of the)\s+)*"
    r"(?:(?P<en>\d+|both|two|three|four|five|six|seven|eight|nine|ten)\s+)?(?:independent\s+)?(?:tasks|questions|requests|deliverables))", re.I)


def _lead_only_boundary(text):
    masked = _QUOTED.sub(lambda m: "字" * len(m[0]), text)
    return _LEAD_ONLY.search(masked)


def worker_scope(text):
    boundary = _lead_only_boundary(text)
    return text[:boundary.start()].strip() if boundary else text


def _ordinal_number(value):
    if value.isdecimal():
        return int(value) if len(value) < 4 else 1000
    digits = ("零", "一", "二", "三", "四", "五", "六", "七", "八", "九")
    tens, separator, units = value.replace("两", "二").partition("十")
    if separator and (not tens or tens in digits) and (not units or units in digits):
        return (digits.index(tens) if tens else 1) * 10 + (digits.index(units) if units else 0)
    return digits.index(tens) if not separator and tens in digits else 0


def _outer_list_items(question):
    """Keep indented materials and continuations with their parent deliverable."""
    markers = []
    for match in re.finditer(r"(?m)^([^\S\n]*)(?=\S)", question):
        marker = _LIST_ITEM.match(question, match.end())
        if marker:
            markers.append((len(match[1].expandtabs()), match.start(), marker.end()))
    if not markers:
        return []
    outer = min(row[0] for row in markers)
    starts = [(start, end) for indent, start, end in markers if indent == outer]
    return [question[end:following].strip() for (_, end), (following, _) in zip(starts, [*starts[1:], (len(question), 0)])]


def declared_goal_count(question):
    header = re.split(r"[。.!?！？：:；;\n]", question, maxsplit=1)[0].strip()
    match = _ENUMERATION.fullmatch(header)
    if not match:
        return 0
    number = (match["zh"] or match["en"] or "").casefold().replace("两", "二")
    if match["en"] and not number.isdecimal():
        return 2 if number == "both" else ("two", "three", "four", "five", "six", "seven", "eight", "nine", "ten").index(number) + 2
    if number:
        return _ordinal_number(number)
    return len(_outer_list_items(question)) or len(_LIST_ITEM.findall(question))


@dataclass(frozen=True)
class UserGoal:
    id: str
    text: str
    need: str = "unclassified"
    reason: str = ""
    clarification_inputs: tuple[int, ...] = ()
    source_context: str = ""
    output: GoalOutput | None = None
    operation: GoalOperation | None = None
    required_rows: tuple[str, ...] = ()
    context: tuple[str, ...] = ()
    depends_on: tuple[str, ...] = ()
    worker_context: tuple[str, ...] = ()
    registered_specimen_scope: bool = False

    @property
    def web(self):
        return self.need == "public_source"

    @property
    def direct(self):
        return self.need == "self_contained"

    @property
    def gap(self):
        if self.need == "unavailable" and self.reason:
            return f"{self.text}：{self.reason}"
        return f"{self.text}：本轮尚未取得该项目标的可核验结果。"


class RouteGoal(BaseModel):
    """A user's requested outcome and the source of facts needed to fulfill it."""
    model_config = ConfigDict(extra="forbid", strict=True)
    task: str = Field(min_length=1, max_length=12000, description="原始用户问题中的连续原文，包含本目标，不得自行扩充。")
    need: Literal["self_contained", "public_source", "project", "standard", "expert", "unavailable"] = Field(
        description="仅凭题中材料或稳定常识可答；须核对外部公开事实；须读取项目、文件或执行；须授权标准原文；须专业判断或指定角色。")
    reason: str = Field(default="", max_length=1200, description="可说明所需能力；unavailable 必须说明缺少哪项输入、访问权或可执行能力。")
    clarification_inputs: list[Annotated[int, Field(ge=1)]] = Field(default_factory=list,
        description="本目标使用的澄清回复序号，从 1 起，按实际回复先后计数。多目标时指明每份补充的归属。")
    source_context: str = Field(default="", max_length=12000,
        description="本项目标指代前一公开来源时，摘录前项原文中足以识别该来源的最短片段。独立目标留空。")
    output: GoalOutput | None = Field(default=None, description="用户所需产物的类型。")
    operation: GoalOperation | None = Field(
        default=None, description="用户要求的操作。只生成正文用 preview，明确另存或新建用 create，明确改原稿用 update。")
    analysis_from_conversation: bool = Field(default=False,
        description="用户要求使用本会话刚才分析或解读的结果，或明确使用本会话当前分析数据起草报告时填 true。明确改用其他来源或仅问报告格式时填 false。")
    required_rows: list[Annotated[str, Field(min_length=1, max_length=128)]] = Field(
        default_factory=list, max_length=100, description="用户要求进入方案或报告表格的各试件或测点标识，照录用户给出的值。")
    context: list[Annotated[str, Field(min_length=1, max_length=12000)]] = Field(
        default_factory=list, max_length=24, description="本目标依赖的输入和约束，逐段照录用户原文中 task 以外的内容。")
    depends_on: list[Annotated[int, Field(ge=1)]] = Field(
        default_factory=list, max_length=31, description="本目标必须先取得的其他交付，使用 routes 中从 1 开始的位置。")

    @model_validator(mode="before")
    @classmethod
    def discard_legacy_answer(cls, value):
        # Old clients can still submit a route. Its candidate answer is never a delivery.
        return {k: v for k, v in value.items() if k != "answer"} if isinstance(value, dict) else value


def _explicit_registered_specimen_scope(inputs):
    visible = _QUOTED.sub(" ", "\n".join(inputs))
    if _AGGREGATE_ONLY.search(visible) or _SCOPE_EXCEPTION.search(_REGISTERED_SCOPE.sub(" ", visible)):
        return False
    for part in re.split(r"[。！!?？；;\n]", visible):
        for match in _REGISTERED_SCOPE.finditer(part):
            prefix = re.split(r"[，,]", part[:match.start()])[-1]
            if _NEGATED_SCOPE.search(prefix) or _EXAMPLE_OR_CONDITION.search(prefix):
                continue
            if _SCOPE_PREFIX.search(prefix) or _SCOPE_SUFFIX.match(part[match.end():]) or match.group() == part.strip():
                return True
    return False


def assess_request(question, routes, *, supplements=(), clarification_prompts=(), honor_registered_scope=True):
    """Bind the lead's semantic decision to the original turn before allowing execution."""
    def canonical(text):
        return re.sub(r"[\s，。；、！？,:;!?：]+", "", text).casefold()
    original = canonical(question)
    if supplements:
        # Clarification adds input to an existing goal. Only user-authored spans of
        # the original request can identify a new delivery in this turn.
        supplied = [canonical(USER_SUPPLEMENT + text) for text in supplements]
        scoped = []
        for route in routes:
            anchor = canonical(route.task)
            if anchor not in original and any(anchor in item for item in supplied):
                if any(r.depends_on for r in routes):
                    raise ValueError("A dependency must refer to a goal of the original request")
                continue
            task = route.task if anchor in original else route.task.partition(USER_SUPPLEMENT.strip())[0].strip()
            scoped.append(route.model_copy(update={"task": task}) if task != route.task else route)
        routes = scoped
    tasks = [canonical(r.task) for r in routes]
    if not tasks or len(tasks) != len(set(tasks)) or any(not task or task not in original for task in tasks):
        raise ValueError("Each goal must have a distinct anchor in the user's request")
    declared = declared_goal_count(question)
    if declared and (outer := _outer_list_items(question)) and len(outer) == declared:
        if len(routes) != len(outer) or any(sum(task in canonical(item) or canonical(item) in task for task in tasks) != 1
                                             for item in outer):
            raise ValueError("A separately requested outcome is missing or its supporting materials were split")
    if len(routes) < declared:
        raise ValueError("A separately requested outcome is missing from the routing decision")
    # Cover the original text, including its constraints. A set of individually
    # valid excerpts is insufficient when one of the requested outcomes is missing.
    # Formatting and grammatical list separators carry no work of their own.
    remaining = question
    contexts_to_cover = {fragment for route in routes for fragment in route.context}
    if any(not canonical(fragment) for fragment in contexts_to_cover):
        raise ValueError("Context must quote a distinct source span of the original request")
    for fragment in sorted([*(route.task for route in routes), *contexts_to_cover], key=len, reverse=True):
        before, anchor, after = remaining.partition(fragment)
        if not anchor:
            raise ValueError("Goal and context excerpts must be distinct, nonoverlapping spans of the original request")
        remaining = before + "\n" + after
    remaining = _LIST_ITEM.sub("", remaining)
    for fragment in re.split(r"[\n，。；、！？,:;!?：]+", remaining):
        fragment = fragment.strip()
        if fragment and not (_ENUMERATION.fullmatch(fragment) or re.fullmatch(_NEXT_REQUEST, fragment)
                             or re.fullmatch(r"并且?|和|同时|以及|and(?: also| then)?|also|as well as", fragment, re.I)):
            raise ValueError("A separately requested outcome or constraint is missing from the routing decision")
    if any(r.need == "unavailable" and not r.reason.strip() for r in routes):
        raise ValueError("An unavailable goal must explain its missing prerequisite")
    dependencies = {i: tuple(dict.fromkeys(route.depends_on)) for i, route in enumerate(routes, 1)}
    resolved = set()
    while len(resolved) < len(dependencies):
        ready = {i for i, upstream in dependencies.items() if i not in resolved and all(j in resolved for j in upstream)}
        if not ready:
            raise ValueError("Goal dependencies must be acyclic and refer to other goals in the request")
        resolved.update(ready)
    contexts = {}
    positions = sorted(question.index(route.task) for route in routes)
    visible_context = {}
    for fragment in contexts_to_cover:
        start = question.index(fragment)
        previous = max((position for position in positions if position < start), default=0)
        visible_context[fragment] = "" if _lead_only_boundary(question[previous:start]) else worker_scope(fragment)
    previous_public = []
    for route in sorted(routes, key=lambda item: question.index(item.task)):
        excerpt = route.source_context.strip()
        if excerpt and (route.need != "public_source" or not any(excerpt in text for text in previous_public)):
            raise ValueError("Source context must quote an earlier public goal within its worker-visible scope")
        if route.need == "public_source":
            if not excerpt and (ref := _SOURCE_REFERENCE.search(worker_scope(route.task))):
                noun = (ref[1] or ref[2]).casefold()
                matching = [text for text in previous_public if noun in text.casefold()]
                if len(matching) == 1:
                    excerpt = matching[0]
                elif previous_public:
                    raise ValueError("Resolve the referenced source with an exact source_context or group its dependent fields")
            previous_public.append(worker_scope(route.task))
        contexts[route.task] = excerpt
    goals = tuple(UserGoal(id=f"g{i}", text=r.task, need=r.need, reason=r.reason if r.need == "unavailable" else "",
        clarification_inputs=tuple(dict.fromkeys(r.clarification_inputs)), source_context=contexts[r.task],
        output=r.output, operation=r.operation, required_rows=tuple(dict.fromkeys(r.required_rows)),
        context=tuple(dict.fromkeys(r.context)), depends_on=tuple(f"g{j}" for j in dependencies[i]),
        worker_context=tuple(dict.fromkeys(visible_context[fragment] for fragment in r.context if visible_context[fragment])))
        for i, r in enumerate(routes, 1))
    if any(index > len(supplements) for g in goals for index in g.clarification_inputs):
        raise ValueError("A clarification must refer to an answered field of this request")
    owners = clarification_owners(goals, question, clarification_prompts or [""] * len(supplements))
    if len(goals) > 1 and any(worker_scope(value) and not group for value, group in zip(supplements, owners, strict=True)):
        raise ValueError("Assign each answered clarification to its original goal")
    checked = []
    for g in goals:
        if g.output and g.operation and g.operation not in _OPERATIONS_BY_OUTPUT[g.output]:
            raise ValueError("The proposed operation is incompatible with the expected output")
        if g.required_rows and g.output not in _DOCUMENT_OUTPUTS:
            raise ValueError("Required rows need a document delivery")
        inputs = [worker_scope(g.text), *g.worker_context,
                  *(worker_scope(value) for value, group in zip(supplements, owners, strict=True) if len(goals) == 1 or g.id in group)]
        for row in g.required_rows:
            pattern = re.escape(row)
            if re.fullmatch(r"[A-Za-z0-9._-]+", row):
                pattern = rf"(?<![A-Za-z0-9._-]){pattern}(?![A-Za-z0-9._-])"
            if row != row.strip() or not any(re.search(pattern, value) for value in inputs):
                raise ValueError("Required rows must quote identifiers supplied for this goal")
        if honor_registered_scope and _document_delivery(g) and _explicit_registered_specimen_scope(inputs):
            g = replace(g, registered_specimen_scope=True)
        checked.append(g)
    return tuple(checked)


def resolve_registered_project_specimens(goals, registered_ids, *, previously_bound=None):
    """Use only the authenticated project's registration to bind an explicit all-items request."""
    rows = tuple(registered_ids or ())
    result = []
    for goal in goals:
        if not goal.registered_specimen_scope or goal.need == "unavailable":
            result.append(goal)
            continue
        if not rows:
            reason = "本项目尚未登记试件编号，请先登记试件或明确本次所需的试件编号。"
        elif previously_bound is not None and set(previously_bound.get(goal.id, ())) != set(rows):
            reason = "项目登记的试件范围已变化，请按当前登记重新发起本次方案或报告任务。"
        elif set(goal.required_rows) - set(rows):
            reason = "请求中的试件编号与本项目登记清单不一致，请确认本次试件范围。"
        else:
            result.append(replace(goal, required_rows=rows, need="project"))
            continue
        result.append(replace(goal, need="unavailable", reason=reason))
    blocked = {goal.id for goal in result if goal.need == "unavailable" and goal.registered_specimen_scope}
    if blocked:
        while newly_blocked := {goal.id for goal in result if goal.id not in blocked and blocked.intersection(goal.depends_on)}:
            blocked.update(newly_blocked)
        result = [replace(goal, need="unavailable", reason="前置交付的试件范围尚未确认，当前目标须等待该范围明确。")
                  if goal.id in blocked and goal.need != "unavailable" else goal for goal in result]
    return tuple(result)


def user_goals(text):
    """Conservative segmentation for older handoffs without a persisted goal contract."""
    if declared_goal_count(text) and (outer := _outer_list_items(text)):
        return tuple(UserGoal(f"g{i}", part) for i, part in enumerate(outer, 1))
    masked = _QUOTED.sub(lambda m: "字" * len(m[0]), text)
    spans = sorted({(m.start(), m.end()) for pattern in (_BOUNDARY, _LIST_ITEM) for m in pattern.finditer(masked)})
    parts, start = [], 0
    for end, following in [*spans, (len(text), len(text))]:
        if end < start:
            continue
        piece = text[start:end].strip(" ，,。；;")
        start = following
        if parts and _QUALIFIER.match(piece):
            parts[-1] += "；" + piece
        elif piece:
            parts.append(piece)
    if len(parts) < 2:
        return (UserGoal("g1", text),)
    intro, separator, first = parts[0].partition("。")
    if separator and first and _ENUMERATION.fullmatch(intro):
        parts[0] = first
    return tuple(UserGoal(f"g{i}", part) for i, part in enumerate(parts, 1))


class GoalResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    goal_id: str = Field(min_length=1, max_length=20)
    answer: str = Field(default="", max_length=20000, description="已核验的答复。缺证据时可留空，由服务端说明缺口。")
    status: Literal["completed", "partial", "gap"] = "completed"
    source_call_ids: list[str] = Field(default_factory=list, max_length=16)


def assigned_goals(goals, assignment, *, web, declared, bound=False):
    """New assignments carry explicit IDs. Recover unambiguous older assignments from their task."""
    candidates = [g for g in goals if bound and declared or g.need == "unclassified" or g.web == web]
    known = {g.id for g in goals}
    if declared and (not isinstance(declared, list) or not all(isinstance(i, str) and i in known for i in declared)):
        return []
    matches = [g.id for g in candidates if (not declared or g.id in declared) and (bound and declared or _has_scope(assignment, g.text))]
    return matches if declared or len(matches) == 1 else []


def _has_scope(task, goal):
    scope = re.sub(r"[^\w]+", "", goal).casefold()
    assigned = re.sub(r"[^\w]+", "", task).casefold()
    return bool(scope and scope in assigned)


_PLAN_ID = re.compile(r"(?<![0-9a-f])[0-9a-f]{32}(?![0-9a-f])", re.I)
_TAKEOVER = re.compile(r"(?:^|[，,。；;\n])\s*(?:请(?:你|帮我)?|麻烦|帮我|现在|我想|我希望|please\s+)*"
                       r"(?:接手|接续|接着|接管|继续|恢复|续办|完成|复核|交付|resume\b|continue\b|take\s+over\b|finish\b|deliver\b)", re.I)
_LATEST_PLAN = re.compile(r"上(?:次|一[次个轮份]?|个|轮)|最近|最新|\b(?:previous|last|latest|most recent)\b", re.I)
_PLAN_REFERENCE = re.compile(r"(?:上[次一轮个]|最近|最新|之前|前[次一个]|原(?:有|来)?|旧|已[有存]|未完成|中断|该|这个|那[个份]|"
                             r"previous|last|latest|recent|existing|interrupted|unfinished|that|the)\s*.{0,18}?(?:计划|任务|工作|plan\b|task\b)", re.I)


def takeover_reference(goals, plan_id):
    """Resolve the user's plan reference independently of the proposed resume call."""
    matches = []
    for goal in goals:
        ids = {value.lower() for value in _PLAN_ID.findall(goal.text)}
        if _TAKEOVER.search(goal.text) and (ids == {plan_id} if ids else _PLAN_REFERENCE.search(goal.text)):
            selection = "id" if ids else "latest" if _LATEST_PLAN.search(goal.text) else "unique"
            matches.append((goal.id, selection))
    return matches[0] if len(matches) == 1 else (None, None)


def clarification_owners(goals, original, prompts):
    """Resolve an issued field against the original order, even if intake reordered the goals."""
    ordered = sorted(goals, key=lambda goal: original.find(goal.text))
    result = []
    for index, prompt in enumerate(prompts, 1):
        owners = set()
        remaining = prompt
        for goal in sorted(ordered, key=lambda g: len(g.text), reverse=True):
            if goal.text in remaining:
                owners.add(goal.id)
                remaining = remaining.replace(goal.text, "\n")
        if not owners:
            # Older questions may name a list position instead of quoting the goal.
            for label in re.findall(r"第\s*([\d零一二两三四五六七八九十]+)\s*(?:项|个(?:目标|问题|任务))", prompt):
                position = _ordinal_number(label)
                if 1 <= position <= len(ordered):
                    owners.add(ordered[position - 1].id)
        routed = {g.id for g in goals if index in g.clarification_inputs}
        if owners and routed - owners:
            raise ValueError("The proposed recipient differs from the issued clarification")
        result.append(routed or (owners if len(owners) == 1 else set()))
    return result


def bind_dispatch(goals, action, *, supplements=(), supplement_owners=(), continuations=None, routed=False, failed_research=None,
                  untried_public=()):
    """Bind direct jobs and persisted plan nodes before their tool call is recorded."""
    operation = action.get("operation")
    nodes = action.get("nodes") if operation == "plan" else [action] if operation in {"delegate", "delegate_temporary"} else []
    if not nodes:
        return action
    if not isinstance(nodes, list) or any(not isinstance(node, dict) for node in nodes):
        raise ValueError("Expected a list of plan nodes")
    by_id = {goal.id: goal for goal in goals}
    private_fragments = set()
    if operation == "plan" or any(node.get("research_id") for node in nodes):
        private_context = (item for g in goals for item in g.context if item not in g.worker_context)
        for item in [*(g.text for g in goals), *supplements, *private_context]:
            if boundary := _lead_only_boundary(item):
                private_fragments.update(re.findall(r"[^\s，。；;：:、]+", item[boundary.end():]))
    bound = []
    for node in nodes:
        node = {key: value for key, value in node.items() if key not in {"document_acceptance", "report_source"}}
        task = node.get("task", "")
        if not isinstance(task, str) or not task.strip():
            raise ValueError("A delegation needs a bounded task")
        ids = node.get("user_goal_ids")
        continued = None
        if node.get("research_id"):
            continued = (continuations or {}).get(node["research_id"]) if isinstance(node["research_id"], str) else None
            if not continued:
                raise ValueError("A continued research job needs its authenticated assignment in this turn")
        if not ids:
            ids = list(continued) if continued else [goal.id for goal in goals if len(goals) == 1 or _has_scope(task, goal.text)]
            if not continued and len(ids) != 1:
                raise ValueError("Ambiguous goals require explicit IDs")
        if not ids or not isinstance(ids, list) or not all(isinstance(i, str) and i in by_id for i in ids):
            raise ValueError("A delegation must refer to this turn's goals")
        selected = [by_id[i] for i in dict.fromkeys(ids)]
        context = "\n".join(dict.fromkeys(g.source_context for g in selected if g.source_context
                           and not any(g.source_context in worker_scope(item.text) for item in selected)))
        suffix = _SOURCE_CONTEXT + context if context else ""
        if suffix:
            task = task.removesuffix(suffix)
        if any(g.id not in ids and _has_scope(task, g.text) and not any(_has_scope(own.text, g.text) for own in selected) for g in goals):
            raise ValueError("A work order contains a different, unassigned user goal")
        if continued and set(continued) != set(ids):
            raise ValueError("A continuation cannot change its assigned user goals")
        if any(g.need == "unavailable" for g in selected):
            raise ValueError("This goal is unavailable")
        if any(g.direct for g in selected) and not (operation == "delegate_temporary" or node.get("worker") == "temporary"):
            raise ValueError("A self-contained goal requires a temporary worker")
        if all(g.output and g.operation for g in selected):
            operations = [node.get(name) or [] for name in ("write_operations", "required_operations")]
            if any(not isinstance(group, list) or not all(isinstance(name, str) for name in group) for group in operations):
                raise ValueError("Expected a list of authorized operation names")
            document_writes = {name for group in operations for name in group if name in _DOCUMENT_WRITE_BY_INTENT.values()}
            permitted_writes = {_DOCUMENT_WRITE_BY_INTENT.get(g.operation) for g in selected if g.output in _DOCUMENT_OUTPUTS}
            if document_writes - permitted_writes:
                raise ValueError("The requested document operation does not permit this write")
        research_goals = node.get("research_goals") or []
        scopes = [worker_scope(g.text) for g in selected]
        if not all(scopes):
            raise ValueError("A lead-only note is not a worker assignment")
        extra_inputs = list(dict.fromkeys(value for g in selected for value in g.worker_context))
        for index, item in enumerate(supplements):
            value = worker_scope(item)
            owners = supplement_owners[index] if index < len(supplement_owners) else set()
            if value and (len(goals) == 1 or owners.intersection(ids)):
                extra_inputs.append(value)
        permitted = scopes + extra_inputs
        if (review_documents := node.get("review_documents")) and isinstance(review_documents, list):
            # A review request can narrow the quality verdict only through the author's
            # exact, explicit heading. The proposed work step cannot narrow it.
            heading = explicitly_requested_section("\n".join(permitted)) if len(selected) == 1 else None
            node["review_documents"] = [
                {**{key: value for key, value in document.items() if key != "section_heading"},
                 **({"section_heading": heading} if heading else {})}
                if isinstance(document, dict) else document for document in review_documents
            ]
        grouped_web = (len(selected) > 1 and all(g.web for g in selected) and not continued
                       and not node.get("write_operations") and set(node.get("tools") or ()) <= {"web_search", "web_fetch"})
        if not isinstance(research_goals, list) or not all(isinstance(item, str) and item.strip() for item in research_goals):
            raise ValueError("Expected a list of research questions")
        if grouped_web:
            # The parent owns the fields. Preserve a separate local evidence slot for
            # each even when one work order reads a shared source.
            questions = []
            for scope in scopes:
                anchors = [item for item in research_goals if item in scope and len(item) <= 500
                           and sum(item in other for other in scopes) == 1]
                if len(scope) <= 500:
                    questions.append(scope)
                elif len(anchors) == 1:
                    questions.append(anchors[0])
                else:
                    raise ValueError("Provide one short exact research question per long public goal or split the job")
            if len(questions) > 8:
                raise ValueError("Split this research assignment into groups of at most eight goals")
            node = {**node, "research_goals": questions}
            research_goals = questions
        if any(not any(item.strip() in text for text in permitted) for item in research_goals):
            if len(selected) != 1 or len(research_goals) != 1:
                raise ValueError("Extra research goals must come from the assigned user's request")
            # One paraphrased auxiliary question has no independent authority.
            # The ledger already defaults to the bounded job (or its original
            # questions on continuation). Never send an unanchored extension.
            node = {**node, "research_goals": []}
            if not continued and _has_scope(task, selected[0].text):
                task = selected[0].text
        # A classified plan may decompose a goal. The user scope and operation
        # grants remain authoritative; the node step only describes how to work.
        source = "\n".join(scopes)
        prefix, marker, quoted = task.partition(_WORK_STEP)
        classified_plan = operation == "plan" and all(g.need != "unclassified" for g in selected)
        if marker and prefix == source:
            task = quoted.partition(USER_SUPPLEMENT)[0]
        excerpt = len(selected) == 1 and task.strip() in scopes[0]
        includes_scope = all(_has_scope(task, scope) for scope in scopes)
        if not (excerpt or includes_scope or continued or classified_plan):
            # A validated route already owns the complete read-only assignment. Discard an
            # unanchored rewrite; never use it to authorize a new step, tool or side effect.
            canonical_direct = (routed and operation in {"delegate", "delegate_temporary"}
                                and len(selected) == 1 and node.get("user_goal_ids") == [selected[0].id]
                                and not node.get("tools") and not node.get("write_operations"))
            if not (canonical_direct or routed and grouped_web):
                raise ValueError("Quote the assigned goal in the work order or route a bounded plan")
        if (excerpt or classified_plan or continued) and task.strip() != source:
            step = worker_scope(task.partition(USER_SUPPLEMENT)[0]).strip()
            if any(fragment in step and not any(fragment in text for text in permitted) for fragment in private_fragments):
                raise ValueError("A plan step contains lead-only input")
            if any(owners and owners.isdisjoint(ids) and (value := worker_scope(item)) and value not in source and value in step
                   for item, owners in zip(supplements, supplement_owners)):
                raise ValueError("A plan step contains another goal's clarification")
            if step and step != source:
                source += _WORK_STEP + step
        task = source
        task += "".join(USER_SUPPLEMENT + text for text in extra_inputs if text not in task)
        task += suffix
        if len(task) > 12000:
            raise ValueError("The bounded delegation is too long; split the work")
        if failed_research and not node.get("write_operations") and not node.get("required_operations") and set(node.get("tools") or ()) <= {"web_search", "web_fetch"}:
            for rid, (failed_ids, failed_task) in failed_research.items():
                if set(ids) != failed_ids:
                    continue
                if operation != "plan" and untried_public:
                    raise ValueError(f"先派发尚未尝试的公开目标 {', '.join(sorted(untried_public))}，再根据已读正文决定是否续查。")
                new_plan_step = classified_plan and (node.get("depends_on") or _WORK_STEP in task and task != failed_task)
                if not new_plan_step and (not node.get("research_id") or node.get("research_id") == rid and task == failed_task):
                    raise ValueError(f"此项目标已有失败回执 {rid}。先处理其他目标并复核已读正文；确有新路径时沿用该 research_id，写明不同的步骤。")
        if operation in {"plan", "delegate"}:
            producers = [g for g in selected if _is_document_producer(g, node, direct=operation == "delegate")]
            if len(producers) > 1:
                raise ValueError("Separate document deliveries into distinct assignments")
            worker = node.get("worker" if operation == "plan" else "expert")
            document_kind = EXPERT_DRAFT_KINDS.get(worker) if isinstance(worker, str) else None
            writes = node.get("required_operations" if operation == "plan" else "write_operations") or ()
            draft_writes = {name for name in _DOCUMENT_WRITE_BY_INTENT.values() if name in writes}
            if draft_writes and any(_document_delivery(g) and g.output == document_kind for g in selected):
                if not producers or draft_writes != {_DOCUMENT_WRITE_BY_INTENT.get(producers[0].operation)}:
                    raise ValueError("Draft write differs from the user's requested document operation")
            if producers:
                g = producers[0]
                node["document_acceptance"] = {"kind": g.output, "intent": g.operation, "required_rows": list(g.required_rows)}
                if getattr(g, "registered_specimen_scope", False):
                    node["document_acceptance"]["registered_specimen_scope"] = True
        bound.append({**node, "user_goal_ids": [g.id for g in selected], "task": task})
    if any(g.depends_on for g in goals):
        _verify_dispatch_dependencies(by_id, bound, operation=operation)
    return {**action, "nodes": bound} if operation == "plan" else bound[0]


def _document_delivery(goal):
    return goal.output in _DOCUMENT_OUTPUTS and goal.operation in {"preview", *_DOCUMENT_WRITE_BY_INTENT}


def _is_document_producer(goal, node, *, direct=False):
    worker = node.get("expert" if direct else "worker")
    if not _document_delivery(goal) or not isinstance(worker, str) or EXPERT_DRAFT_KINDS.get(worker) != goal.output:
        return False
    if goal.operation == "preview":
        if direct:
            return not node.get("write_operations")
        acceptance = node.get("acceptance", "delivery")
        required = node.get("required_operations") or []
        return acceptance == "delivery" or (acceptance == "ndt_action_verified" and bool(required)
                                            and all(name in READ_ONLY_OPERATIONS for name in required))
    return _DOCUMENT_WRITE_BY_INTENT[goal.operation] in (node.get("write_operations" if direct else "required_operations") or [])


def _verify_dispatch_dependencies(goals, nodes, *, operation):
    """A dependent goal may start only through a plan with its required upstream goals."""
    by_node = {node["node_id"]: node for node in nodes if isinstance(node.get("node_id"), str)}
    for node in nodes:
        required = {upstream for goal_id in node["user_goal_ids"] for upstream in goals[goal_id].depends_on}
        if not required:
            continue
        if operation != "plan":
            raise ValueError("Use an execution plan for a goal with required upstream results")
        seen, supplied = {node.get("node_id")}, set()
        pending = [node]
        while pending:
            current = pending.pop()
            dependencies = current.get("depends_on") or []
            if not isinstance(dependencies, list) or not all(isinstance(key, str) for key in dependencies):
                raise ValueError("Expected a list of plan node dependencies")
            for key in dependencies:
                if key not in seen and key in by_node:
                    seen.add(key)
                    upstream = by_node[key]
                    supplied.update(key for key in upstream["user_goal_ids"] if not _document_delivery(goals[key])
                                    or _is_document_producer(goals[key], upstream))
                    pending.append(upstream)
        if required - supplied or required.intersection(node["user_goal_ids"]):
            raise ValueError("Link each required upstream goal to its dependent plan node")


def assemble_goals(goals, declaration, bindings, *, web_enabled, web_notice, ground):
    """Render only accepted goal sections; an uncovered sibling cannot remove a completed one."""
    submitted = {}
    for item in declaration.goal_results:
        submitted[item.goal_id] = None if item.goal_id in submitted else item
    rows = []
    for goal in goals:
        items = bindings.get(goal.id, {})
        item = submitted.get(goal.id)
        gap = goal.gap
        if goal.need == "unavailable":
            body, ids, status = gap, [], "gap"
        elif goal.web and not web_enabled:
            body, ids, status = web_notice, [], "gap"
        elif item and item.status == "gap":
            body, ids, status = gap, [], "gap"
        elif item and item.status in {"completed", "partial"} and item.source_call_ids and set(item.source_call_ids) <= items.keys():
            ids = list(dict.fromkeys(item.source_call_ids))
            body, status = item.answer.strip(), item.status
        else:
            ids, body, status = [], gap, "gap"
        if status != "gap":
            try:
                if not body:
                    raise ValueError("Empty goal result")
                body = ground(goal, body, ids)
            except ValueError:
                # A bad section cannot invalidate independently accepted siblings.
                ids, body, status = [], gap, "gap"
        # Model submission limits do not truncate the verified original recovered by the server.
        rows.append(GoalResult.model_construct(goal_id=goal.id, answer=body, status=status, source_call_ids=ids))
    return "\n\n".join(dict.fromkeys(row.answer for row in rows)), rows


_LOCATOR_PART = r"(?:[\dA-Za-zＡ-Ｚａ-ｚ零〇一二两三四五六七八九十百千万亿壹贰叁肆伍陆柒捌玖拾佰仟廿卅甲乙丙丁某×?？]+|待定|未知|若干)"
_LOCATOR = re.compile(rf"{_LOCATOR_PART}(?:[.．]{_LOCATOR_PART})*")
_CLAUSE_LIST = re.compile(r"、|，|,|以及|和|与|及")
# Keep a single explicitly delimited, unfamiliar identifier as a gap. Ordinary measure words
# such as “第一份报告” and “第一个条件” do not introduce a clause identifier.
_OPAQUE_LOCATOR = r"(?![零〇一二两三四五六七八九十百千\d]+(?:个|份|步|次|页|项|章|节|批|组|种))[^第条的\s，,、。；;：:！？()（）《》]{1,24}"
_CLAUSE = re.compile(rf"第\s*(?:({_LOCATOR.pattern}(?:\s*(?:条\s*)?(?:{_CLAUSE_LIST.pattern}|至|到|[~～–—-])\s*(?:第\s*)?{_LOCATOR.pattern})*)"
                     rf"|(?P<opaque>{_OPAQUE_LOCATOR}))\s*条(?!件)(?:之(?P<addition>{_LOCATOR_PART}))?")
_STANDARD = re.compile(r"(?<![A-Za-z0-9])(?:[A-Z][A-Z0-9]*(?:[/－—–-][A-Z0-9]+)+(?:\s+(?!\d{4}\s*年?版)\d+[.\d－—–-]*)?|[A-Z]{1,12}\s*\d+[.\d－—–-]*)", re.I)
_EDITION = re.compile(r"(\d{4})\s*(?:年)?版")
_NAMED_STANDARD = re.compile(r"《([^》\n]+)》")
_EXPLICIT_CODE = re.compile(r"(?:标准(?:编号|号)|标准\s+)\s*[为是：:\s]*([A-Za-z][A-Za-z0-9@_/.－—–:+-]*(?:\s+[A-Z]*\d[\w./－—–:-]*)?)")
_DASHES = str.maketrans("－—–", "---")
_HAN_DIGITS = str.maketrans("零〇一二两三四五六七八九壹贰叁肆伍陆柒捌玖拾佰仟", "001223456789123456789十百千")
_HAN_ORDINAL = re.compile(r"(?:([1-9])千)?(?:0?([1-9])百)?(?:0?([1-9]?)十)?(?:0?([1-9]))?")
_EDITION_FIELD = r"版本|版次|版号|哪(?:一|个)?版"
_PAGE_FIELD = r"页码|页号|第几页|所在页|哪(?:一|几)?页"
_LOCATION_FIELD = rf"(?:{_EDITION_FIELD}|{_PAGE_FIELD})"
_OMITTED_LOCATION = re.compile(rf"(?:无需|不用|不必|不需要|不要|省略)(?:注明|标注|列出|提供|写明|附上)?"
                               rf"{_LOCATION_FIELD}(?:\s*(?:{_CLAUSE_LIST.pattern})\s*{_LOCATION_FIELD})*")


def normalize_clause_number(value):
    value = normalize_number(str(value)).removeprefix("第").removesuffix("条").translate(_HAN_DIGITS)
    if "条之" in value:
        parent, addition = value.split("条之", 1)
        if not re.fullmatch(_LOCATOR_PART, addition):
            return None
        parent, addition = normalize_clause_number(parent), normalize_clause_number(addition)
        return f"{parent}条之{addition}" if parent and addition else None
    if re.fullmatch(r"[A-Z](?:\.[0-9]+)+", value):
        return value
    parts = []
    for part in value.split("."):
        if part.isascii() and part.isdecimal():
            parts.append(part)
            continue
        match = _HAN_ORDINAL.fullmatch(part)
        if not part or not match:
            return None
        thousands, hundreds, tens, ones = match.groups()
        tens_value = 1 if tens == "" else int(tens or 0)
        number = int(thousands or 0) * 1000 + int(hundreds or 0) * 100 + tens_value * 10 + int(ones or 0)
        parts.append(str(number))
    return ".".join(parts)


def _clause_range(group, addition=None):
    spellings = _LOCATOR.findall(group)
    if addition:
        # A range ending in an inserted article needs the edition's table of contents.
        label = "至".join(spellings) + "条之" + addition
        return [(normalize_clause_number(label) or label, label)]
    numbers = [normalize_clause_number(s) for s in spellings]
    if len(numbers) == 1:
        return [(numbers[0] or spellings[0], spellings[0])]
    if len(numbers) == 2 and all(numbers):
        first, _, start = numbers[0].rpartition(".")
        last, _, end = numbers[1].rpartition(".")
        padded = any(len(part) > 1 and part.startswith("0") for part in (start, end))
        if (first == last and max(len(start), len(end)) <= 4 and (not padded or len(start) == len(end))
                and 0 <= int(end) - int(start) <= 100):
            prefix = first + "." if first else ""
            expanded = [prefix + str(i).zfill(len(start) if padded else 0) for i in range(int(start), int(end) + 1)]
            labels = dict(zip(numbers, spellings))
            return [(number, labels.get(number, number)) for number in expanded]
    # Preserve opaque locators and cross-chapter intervals as one outstanding request.
    label = "至".join(spellings)
    return [(label, label)]


def _source_page(metadata):
    return metadata.get("page_start") or metadata.get("page") or (metadata.get("pages") or [None])[0]


@dataclass(frozen=True)
class ClauseGoal:
    standard: str
    edition: str
    clause: str
    title: str = ""
    spelling: str = field(default="", compare=False)
    want_edition: bool = field(default=False, compare=False)
    want_page: bool = field(default=False, compare=False)

    @property
    def label(self):
        locator = self.spelling or self.clause
        return f"第{locator}" if "条之" in locator else f"第{locator}条"

    def missing_location(self, source):
        meta = source.get("metadata") or {}
        return (self.want_edition and not meta.get("edition")) or (self.want_page and not _source_page(meta))

    def matches(self, source):
        meta = source.get("metadata") or {}
        aliases = standard_number_aliases(str(meta.get("standard_number") or "").translate(_DASHES), str(meta.get("edition") or ""))
        locator = normalize_clause_number(meta.get("number") or meta.get("clause_number") or "")
        return (locator == self.clause and (not self.standard or self.standard in aliases)
                and (not self.title or self.title == normalize_number(str(meta.get("title") or meta.get("standard_name") or "")))
                and (not self.edition or self.edition == str(meta.get("edition") or "")))

    def sources(self, rows):
        matches = [s for s in rows if self.matches(s) and str(s.get("content") or "").strip()]
        identities = set()
        for s in matches:
            meta = s.get("metadata") or {}
            edition = str(meta.get("edition") or "")
            aliases = standard_number_aliases(str(meta.get("standard_number") or meta.get("title") or ""), edition)
            identities.add((min(aliases, key=len), edition))
        return matches if len(identities) <= 1 else []


def clause_goals(text):
    standards = [m for m in _STANDARD.finditer(text) if any(ch.isdigit() for ch in m[0])]
    names = list(_NAMED_STANDARD.finditer(text))
    location_request = _OMITTED_LOCATION.sub("", text)
    want_edition = bool(re.search(_EDITION_FIELD, location_request))
    want_page = bool(re.search(_PAGE_FIELD, location_request))
    goals = []
    for clause in _CLAUSE.finditer(text):
        ref = next((m for m in reversed(standards) if m.start() < clause.start()), None)
        if ref is None and len(standards) == 1:
            ref = standards[0]
        scope = text[ref.end():clause.start()] if ref else text[:clause.start()]
        editions = _EDITION.findall(scope)
        if ref and (year := re.match(r"\s*[:：]\s*(\d{4})(?!\d)", scope)):
            editions.insert(0, year[1])
        standard = normalize_number(ref[0].translate(_DASHES)) if ref else ""
        if not standard and (code := list(_EXPLICIT_CODE.finditer(scope))):
            standard = normalize_number(code[-1][1].translate(_DASHES))
        name = next((m for m in reversed(names) if m.end() <= clause.start() and (ref is None or m.end() >= ref.start())), None)
        title = normalize_number(name[1]) if name and not standard else ""
        if opaque := clause["opaque"]:
            if clause["addition"]:
                opaque += "条之" + clause["addition"]
            locators = [(normalize_clause_number(opaque) or opaque, opaque)]
        else:
            groups = _CLAUSE_LIST.split(clause[1])
            locators = [item for index, group in enumerate(groups)
                        for item in _clause_range(group, clause["addition"] if index == len(groups) - 1 else None)]
        goals.extend(ClauseGoal(standard, editions[-1] if editions else "", number, title, spelling, want_edition, want_page)
                     for number, spelling in locators)
    return tuple(dict.fromkeys(goals))


def ground_clauses(answer, goals, sources):
    """On incomplete coverage, render verified originals and explicit per-clause gaps."""
    if not goals:
        return answer
    covered = {goal: goal.sources(sources) for goal in goals}
    unknown = {goal.clause for goal, rows in covered.items() if not rows}
    explicit = clause_goals(answer)
    mentioned = {goal.clause for goal in explicit}
    requested = {g.clause for g in goals}
    unexpected = mentioned - requested - {
        str((s.get("metadata") or {}).get("number")) for s in sources}
    # A bare locator cannot distinguish two editions or standards sharing that locator.
    all_addressed = len(goals) == 1 or (requested <= mentioned and (
        len(requested) == len(goals) or all(g in explicit for g in goals)))
    mismatched_reference = any((ref.standard or ref.edition or ref.title) and not any(ref.matches(s) for s in sources)
                               for ref in explicit if ref.clause not in unknown)
    # A matching locator establishes identity only. Keep concise wording if its
    # substantive text is present in the original for that very same locator.
    sentences = [s.strip() for s in re.split(r"[。！？；;\n]+", answer) if s.strip()]
    def accounted(sentence):
        refs = clause_goals(sentence)
        if len(refs) != 1:
            return False
        ref = refs[0]
        if ref.clause in unknown:
            return bool(re.fullmatch(r"第\s*\d+(?:\.\d+)*\s*条\s*(?:未取得|未查到|未找到|缺少)(?:可核验的?)?原文", sentence))
        match = _CLAUSE.match(sentence)
        if not match:
            return False
        statement = re.sub(r"^(?:要求|规定|指出)?[：:\s]*", "", sentence[match.end():]).strip()
        for target, rows in covered.items():
            if target.clause != ref.clause:
                continue
            for source in rows:
                if not ref.matches(source):
                    continue
                original = str(source.get("content") or "").strip().rstrip("。！？；;")
                if original and original in {sentence, statement}:
                    return True
        return False
    if (not any(g.want_edition or g.want_page or g.spelling != g.clause and g.label not in answer for g in goals)
            and not unexpected and not mismatched_reference and all_addressed and len(requested) == len(goals)
            and unknown <= mentioned and sentences and all(accounted(sentence) for sentence in sentences)):
        return answer
    lines = []
    for goal, rows in covered.items():
        label = " ".join(filter(None, [goal.standard or goal.title, goal.edition + "版" if goal.edition else "", goal.label]))
        if not rows:
            lines.append(f"{label}：匹配到多个标准或版本，请指明所需版本。" if any(goal.matches(s) and str(s.get("content") or "").strip() for s in sources)
                         else f"{label}：本轮未取得可核验原文。")
            continue
        for row in rows:
            meta = row.get("metadata") or {}
            page = _source_page(meta)
            edition = goal.edition or str(meta.get("edition") or "")
            edition_label = edition + "版" if edition else ("版本待核" if goal.want_edition else "")
            page_label = f"（第 {page} 页）" if page else ("（页码待核）" if goal.want_page else "")
            source_label = " ".join(filter(None, [goal.standard or goal.title or meta.get("standard_number"), edition_label, goal.label]))
            lines.append(source_label + page_label + "：" + str(row.get("content") or "").strip())
    return "\n\n".join(dict.fromkeys(lines))
