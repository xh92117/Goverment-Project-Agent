"""Public route schemas and immutable server goal records."""

from dataclasses import dataclass, field
from typing import Annotated, Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator

from app.ndt.goal_scope import CatalogField, GoalOperation, GoalOutput, RouteRole
from app.ndt.result_refs import ResultRef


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
    delivery_requirements: tuple[tuple[str, str], ...] = ()
    execution_methods: tuple[str, ...] = ()
    outcome_basis: str = ""
    input_refs: tuple[str, ...] = ()
    delivery_target: dict | None = None
    work_order: Literal["separate", "final"] | None = None

    constraints: dict = field(default_factory=dict)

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


class DeliveryRequirement(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    kind: Literal["source", "citation", "output"]
    text: str = Field(min_length=1, max_length=12000)


class DeliveryTarget(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    kind: Literal["message", "conversation_file"] = "message"
    filename: str | None = Field(default=None, min_length=1, max_length=255)

    @model_validator(mode="after")
    def validate_destination(self):
        if self.kind == "message" and self.filename is not None:
            raise ValueError("A message delivery has no filename")
        if self.filename is not None:
            from app.ndt.conversation_files import _filename
            _filename(self.filename)
        return self


class OutcomeConstraints(BaseModel):
    """Explicit choices made during intake. These can narrow, never grant, access."""
    model_config = ConfigDict(extra="forbid", strict=True)
    all_registered: bool = False
    formal_document: bool = Field(default=False, description="仅普通正式文稿的起草交付。禁止用作项目文档写入许可。")
    library: Literal["public", "private"] | None = None
    location: list[Literal["page", "edition"]] = Field(default_factory=list, max_length=2)
    plan_selection: Literal["unique", "latest"] | None = None
    catalog_fields: list[CatalogField] = Field(default_factory=list, max_length=4)
    project_reads: list[str] = Field(default_factory=list, max_length=16,
        description="项目读取按目标逐个填写所需只读操作名，例如 project、datasets、published_results、capabilities。未绑定的项目来源不可读取。")
    table: Literal["shared", "only"] | None = None
    blank_rows: int | None = Field(default=None, ge=1, le=100)
    table_sentences: int | None = Field(default=None, ge=1, le=20, description="用户明确限定表格所附说明的句数。")
    fields_only: list[Annotated[str, Field(min_length=1, max_length=128)]] = Field(default_factory=list, max_length=32,
        description="用户限定只交付指定字段时，逐项摘录字段名称。")
    show_project_id: str | None = Field(default=None, min_length=1, max_length=256, description="原文中明确要求汇总时展示项目编号的完整指令。")
    show_field_names: str | None = Field(default=None, min_length=1, max_length=256, description="原文中明确要求汇总时展示接口字段名的完整指令。")
    list_count: int | None = Field(default=None, ge=1, le=100)
    on_miss: Literal["stop", "continue"] | None = None


class _OutcomeRoute(BaseModel):
    constraints: OutcomeConstraints = Field(default_factory=OutcomeConstraints,
        description="仅声明原文明确限制。项目只读范围填 project_reads 操作名；登记全量、库、位置、目录字段、格式、无命中停止和接管选择须明示。")
    """A user's requested outcome and the source of facts needed to fulfill it."""
    model_config = ConfigDict(extra="forbid", strict=True)
    outcome_basis: str = Field(default="", max_length=1200)
    task: str = Field(min_length=1, max_length=12000, description="原始用户问题中的连续原文，包含本目标，不得自行扩充。")
    need: Literal["self_contained", "provided_material", "public_source", "project", "standard", "expert", "unavailable"] | None = Field(default=None,
        description="self_contained 题内或常识；provided_material 会话文件；public_source 公开事实；project 项目记录或发布；standard 授权标准；expert 专业判断或软件分析。analysis/compute 运行软件须选 expert，project 只读不能运行。")
    input_refs: list[Annotated[str, Field(min_length=1, max_length=160)]] = Field(default_factory=list, max_length=16,
        description="本成果必须使用的服务端输入目录引用。只选目录已有的input_ref；输入材料本身不另拆成果。")
    delivery_target: DeliveryTarget | None = Field(default=None,
        description="普通answer的交付位置：message或conversation_file；文件名仅在有指定名称时填写。文件交付仍由子工具实际写入，不能用保存声明代替。")
    reason: str = Field(default="", max_length=1200, description="可说明所需能力；unavailable 必须说明缺少哪项输入、访问权或可执行能力。")
    clarification_inputs: list[Annotated[int, Field(ge=1)]] = Field(default_factory=list,
        description="本目标使用的澄清回复序号，从 1 起，按实际回复先后计数。多目标时指明每份补充的归属。")
    source_context: str = Field(default="", max_length=12000,
        description="可选；仅当当前 task 缺少所指主体或来源时，摘录前一个公开目标中最短的主体原文。当前 task 已写明主体时必须留空，不重复补充。不得拼接前后目标、复制整个请求或引用仅供主会话的材料。")
    output: GoalOutput | None = Field(default=None,
        description="普通文本、通知、题内计算和排表都用 answer；运行软件分析和发布分析结果都用 analysis，plan/report 是业务方案或报告。")
    operation: GoalOperation | None = Field(
        default=None, description="answer 的查阅用 read，题内写作、改写、排表用 compose，题内计算用 compute。"
                                  "使用 operation=plan 运行多节点计划并返回执行结果，用 answer/execute_plan。"
                                  "业务方案或报告仅生成正文用 preview，明确另存或新建用 create，明确改原稿用 update。")
    analysis_from_conversation: bool = Field(default=False,
        description="用户要求使用本会话刚才分析或解读的结果，或明确使用本会话当前分析数据起草报告时填 true。明确改用其他来源或仅问报告格式时填 false。")
    inspection_path: Literal["published_result", "project_data", "analyze_originals", "full_inspection"] | None = Field(
        default=None, description="单一报告目标的来源路径。复用已发布结果、按项目数据自动核对是否需要分析、明确要求分析原件、明确要求从标准到报告。普通起草预览留空。")
    source_plan_version_id: str | None = Field(
        default=None, pattern=r"^[a-f0-9]{32}$", description="只在用户原话明确给出已有方案的完整版本 ID 时照录。")
    required_rows: list[Annotated[str, Field(min_length=1, max_length=128)]] = Field(
        default_factory=list, max_length=100, description="用户要求进入方案或报告表格的各试件或测点标识，照录用户给出的值。")
    context: list[Annotated[str, Field(min_length=1, max_length=12000)]] = Field(
        default_factory=list, max_length=24, description="本目标依赖的输入和约束，逐段照录用户原文中 task 以外的内容。")
    depends_on: list[Annotated[int, Field(ge=1)]] = Field(
        default_factory=list, max_length=31, description="本目标必须先取得的其他交付，使用目标数组中从 1 开始的位置。")
    work_order: Literal["separate", "final"] | None = Field(default=None,
        description="用户明确分工时，每个岗位各建一个 separate 目标，唯一负责对用户汇总交付的岗位填 final。普通任务留空。")

    @model_validator(mode="before")
    @classmethod
    def discard_legacy_answer(cls, value):
        # Legacy route answers are never delivery evidence.
        return {k: v for k, v in value.items() if k != "answer"} if isinstance(value, dict) else value


class RouteGoal(_OutcomeRoute):
    """Normalized contract; the default preserves saved pre-role goals."""
    role: RouteRole = "outcome"
    for_goals: list[Annotated[int, Field(ge=1)]] = Field(default_factory=list, max_length=32)
    delivery_requirements: list[DeliveryRequirement] = Field(default_factory=list, max_length=24)
    execution_methods: list[Annotated[str, Field(min_length=1, max_length=12000)]] = Field(default_factory=list, max_length=24)


class CurrentRouteGoal(_OutcomeRoute):
    @model_validator(mode="before")
    @classmethod
    def discard_unused_nulls(cls, value):
        # Keep declared fields and all nonempty extra metadata subject to validation.
        if isinstance(value, dict):
            return {key: val for key, val in value.items() if key in cls.model_fields or val not in (None, "")}
        return value

    outcome_basis: str = Field(min_length=1, max_length=1200, pattern=r"\S",
        description="说明用户要求完成的独立问题、岗位工作或实质成果。去掉已知事实、执行限制、查法、出处和格式后仍须有明确请求。不可将用户的已知陈述改写为问题。本说明不替代 task 原文，不授予权限。")
    role: Literal["outcome"] = Field(description="独立事实问题或成果；去掉来源、引用和呈现方式要求后仍有独立要核实的事实或要交付的产物。")
    task: str = Field(min_length=1, max_length=12000,
        description="逐字复制用户原文中一段连续的独立结果，不改写词序、连接词或标点，不把不相邻片段拼接成新句。单独提出的来源、引用、呈现要求或查法作为带 for_goals 的要求项。")
    context: list[Annotated[str, Field(min_length=1, max_length=12000)]] = Field(default_factory=list, max_length=24,
        description="可省略。仅逐字摘录用户原文中 task 以外必需的条件或已知事实。不填运行状态、附件元数据、角色、推断或已分配的要求项。")


class RouteModifier(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    role: Literal["source_requirement", "citation_requirement", "output_requirement", "execution_method"] = Field(
        description="限定已有结果的来源、引用、呈现形式或查找方法；本项自身没有独立待回答的事实或待制作的成果。")
    task: str = Field(min_length=1, max_length=12000, description="用户原文中的来源/引用/输出要求或查法，与 outcome 的 task 不重叠。")
    for_goals: list[Annotated[int, Field(ge=1)]] = Field(min_length=1, max_length=32,
        description="所属 outcome 在目标数组中从 1 开始的位置；可属于多个结果，不得指向其他要求。")
    # A modifier's classification rationale is never an outcome or an instruction.
    reason: str = Field(default="", max_length=1200, validation_alias=AliasChoices("reason", "outcome_basis"),
                        description="可选分类说明，不授予能力或操作权限。")


CurrentRoute = Annotated[CurrentRouteGoal | RouteModifier, Field(discriminator="role")]


class GoalResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    goal_id: str = Field(min_length=1, max_length=20)
    answer: str = Field(default="", max_length=20000, description="已核验的答复。缺证据时可留空，由服务端说明缺口。")
    status: Literal["completed", "partial", "gap"] = "completed"
    source_call_ids: list[str] = Field(default_factory=list, max_length=16)
    result_ref: ResultRef | None = Field(default=None, description="接受子任务原成果时照录其已签发引用；不把summary当正文。")
    review_note: str = Field(default="", max_length=2000, description="说明原成果怎样满足目标与约束，或明确仍缺什么。")
