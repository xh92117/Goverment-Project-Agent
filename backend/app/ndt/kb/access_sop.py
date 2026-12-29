"""Shared access procedures for the fixed-scope knowledge tools."""

STANDARD_SEARCH_OPERATIONS = frozenset({"search_public_standards", "search_private_standards"})
STANDARD_READ_OPERATIONS = frozenset({"read_public_standard", "read_private_standard"})
STANDARD_OPERATIONS = STANDARD_SEARCH_OPERATIONS | STANDARD_READ_OPERATIONS
STANDARD_SEARCH_AUDIT_VERSION = 1

ACCESS_POLICY = """标准规程通过专用工具按标准号、版本、试验方法或条款号检索，再用对应范围的标准读取工具复核原文。同一条款号可能在不同试验方法中重复，按方法与章节定位区分。
标准检索返回 next_cursor 时，用同一个检索工具只传 cursor 续读本次有限召回集，不更换查询参数；这不是全库翻页，也不代表已读原文。
pagination_status=unavailable 或游标失效时按原因重新检索，不猜测引用。source_statuses 区分正常查空、来源未启用和失败；不能都解释为没有资料。
多目标工单的新检索须填写已分配的 goal_id；单目标由服务端自动绑定。已读原文仅提供一次有限的继续探索机会，之后应交接真实结论及缺口，不能靠连续无关读取延长检索。
先选最可能回答原工单的候选并读取原文。候选标注 read_mode=excerpt_only 时原样传 reference，省略 include 和 image_key；如已收到仅可读取检索片段的许可反馈，用同一引用读取基本片段。
用户未提供标准号、版次或方法时，以原问题作为公共标准检索的 query，不猜测编号。返回待核验条款时，应复核适用范围和效力。
按编号查询的 corpus_retrieval.catalog_matches 仅描述目录及发布正文可用性，不是正文证据。catalog_only 表示已收录目录但无发布正文，不得称为未收录；空检索结果也不能证明资料不存在或没有权限。
标准正文的 pagination.truncated 表示只返回一个片段；需要前后内容时，原样复制 previous_reference 或 next_reference 单独读取并取得独立 source_call_id。不得改写片段位置或用当前片段证明整条没有其他条件。
查询标准正文、方法或条款且用户未限定效力时，省略 statuses，由服务端纳入现行及已授权的待核验资料。查询现行或核验合规依据时显式设置 statuses=["current"]；核验指定日期时填写 valid_on，查询废止或被替代版本时显式填写对应状态。unknown 只能作为待核验资料，不得据此声称现行、适用于项目或工程合格。
迁入标准的自然语言查询可用 auto 或 hybrid。只需字面检索时用 keyword。标准读取按需传入 include 选择 context、tables、formulas、rules 或 images。上下文条款在专家读取结果中仅提供导航；如影响结论，须按返回的原样 reference 单独读取，取得正文及其 source_call_id 后交接。表格、公式和抽取规则应核对条款条件、单位和截断提示，抽取规则不能替代原文作合规判定。查看一张图时使用原条款 reference 和返回的 image_key；同页图片仅是定位线索。仅在视觉输入已实际附加时才能描述图中内容。
判断项目适用性时，先读取原文，再用 applicability 核对检测对象、前置条件和排除条件。只填已知事实并复制同一引用中的连续原文。按返回的缺项补问；单项核对结果需结合其他条款、标准效力和项目事实复核。
区分说明适用条件与判定某个工程适用：用户要求条件、限制和需补充信息时，已有原文足以说明这些内容即可交接条件性结论及补问清单，不必等工程事实齐全。缺少的工程事实只能向用户补问，不能靠继续检索补齐；效力 unknown 应如实披露，不能靠反复读取变为现行。
applicability 的 unreviewed_dimensions 仅指本次单条原文未核对的维度，不要求每条都包含全部维度；先合并已读条款的依据，再补查原问题仍必需的依据。已读依据足够后调用 stage_progress 交接，不为凑齐每条的维度或补充原问题未要求的操作细节扩大检索。原问题已说明并列出限制可 complete；只有原任务必须作出、却缺工程事实的判断才 blocked 并交接补问。
模板和一般资料通过同范围的通用知识检索及读取工具访问。标准原文引用须交给同范围的标准读取工具。
RAG：具体事实、参数、资料章节优先 strategy=hybrid 或 auto；只有需要纯语义召回才用 semantic。
取得候选后用相同 public/private 范围的读取工具原样复制 reference；核对原文条件、单位和版本，再形成结论。
Graph RAG：关系、引用依赖及多步关联问题用 strategy=graph，graph_depth 按必要依赖设为1至3。
读取直接命中及影响结论的 citation_path 两端原文；路径截断、未解析引用或缺证据时明确缺口，不能把关系命中当作充分证明。
实体关联路径须逐步读取每条关系的原样 reference 核验；同一关系两端引用相同时可读一次。traversal=reverse 仅表示逆向访问，不能倒置原有主语、关系和客体；关联路径不等于因果链。
LLM Wiki：主题概览、概念组织及关联阅读用 strategy=wiki；页面 kind=llm_wiki_summary 是模型整理。
读取页面后按 wiki.links 的 reference 导航相关页，按 wiki.sources 的 reference 读取对应原文核验关键结论；
每个出处引用是独立授权，哪怕同一 anchor 的片段相邻，也须逐条原样读取；不得合并、扩大或重算 context_start/context_end。
普通知识正文返回 pagination 时，可用对应范围的读取工具原样提交 previous_reference 或 next_reference，按需读取相邻片段。未返回续读引用时才重新检索；reference_not_retrieved 表示引用未原样取得，不等于整份资料无权访问。
Wiki 主题标题不能冒充原文章节名；原文定位只用原文读取结果，未返回章节名时不得补写，逐字引文须与所读原文一致。
不得把生成页面当作标准原文或已验证检测结果。没有页面时用 RAG 查原文，不把自动回退称为 Wiki 命中。
各方法均只读已启用资料；范围由工具固定，私人资料属于当前账号。引用及其片段位置须完整复制，不能自造锚点、哈希或偏移。
只为影响本轮结论的缺口补查；许可、版本状态或原文变化时重新检索，无法核验时如实说明。"""


def access_sop(methods):
    procedures = {
        "rag": ["检索相关片段", "读取返回的原文引用", "核对条件、单位、版本后引用"],
        "graph": ["检索关系与引用路径", "读取关键路径两端原文", "核对关系条件及路径是否完整"],
        "wiki": ["检索并读取主题页面", "按 wiki.links 阅读必要关联页", "按 wiki.sources 读取原文并核验关键结论"],
    }
    selected = set("wiki" if method == "llm_wiki" else "graph" if method == "graph" else "rag" for method in methods)
    return {name: procedures[name] for name in ("rag", "graph", "wiki") if name in selected}
