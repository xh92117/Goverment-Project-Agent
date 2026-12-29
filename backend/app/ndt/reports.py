"""Deterministic report checks; these do not certify engineering correctness."""

import hashlib
import re


_INTERNAL_FIELDS = re.compile(
    r"(?<![A-Za-z0-9_])(?:source_kind|published_results?|published_result_ids?|"
    r"analysis_result_ids?|source_result_id|project_id|dataset_id|analysis_id|result_id|"
    r"version_id|deliverable_id|source_plan_version_id|content_hash|raw_sha256|output_sha256|"
    r"schema_version|recipe_id|recipe_version|adapter_version|ndt_action)(?![A-Za-z0-9_])",
    re.IGNORECASE,
)

# ponytail: finite known patterns, not a semantic judge or automatic text rewrite.
# Keep ordinary technical terms, units and equipment identifiers (e.g. SDK-300).
_IMPLEMENTATION_DETAILS = re.compile(
    r"(?P<runtime_narration>(?:未|没有|并未)\s*(?:运行|调用|执行)\s*"
    r"(?:SDK(?![A-Za-z0-9_-])|(?:工程计算|分析|检测)?软件))|"
    r"(?<![A-Za-z0-9_-])(?:impact_echo|elastic_wave|sdk|web_search|web_fetch|"
    r"draft_create|draft_update|research_review)(?![A-Za-z0-9_-])|"
    r"(?:标准检索|网页搜索|网页抓取|网页读取|联网搜索)工具|工具(?:调用|返回)|[主子]智能体|"
    r"软件开发工具包|评测端|系统内部(?:标识|字段)|"
    r"(?:所有|全部)(?:数值|数据|单位|缺项|[、，]){1,12}均按(?:源|来源)资料(?:原样)?保留|"
    r"未做(?:任何)?推断或补全",
    re.IGNORECASE,
)

# Conservative known claims, not a general semantic classifier. In particular,
# "not evidence of activity" and "activity information unavailable" are not claims of absence.
_ACTIVITY_ABSENCE = re.compile(
    r"(?:未|没有|并未)(?:实际)?(?:开展|进行|实施)(?:实际)?(?:现场)?检测(?:活动)?|"
    r"(?:未|没有|并未)(?:使用)(?:实际)?检测设备|"
    r"(?:未|没有|并未)(?:实施)(?:实际)?质量控制(?:措施)?"
)


def observation_texts(value):
    """Business result text only; provenance/warnings/disclaimers are not observations."""
    if isinstance(value, dict):
        return [text for key, child in value.items() if key not in {"disclaimer", "provenance", "warnings"}
                for text in observation_texts(child)]
    if isinstance(value, list):
        return [text for child in value for text in observation_texts(child)]
    return [value] if isinstance(value, str) else []


def unsupported_activity_claims(text, observations):
    # Exact phrase support is only an early conservative screen; the model still
    # checks the complete sentence, negation, uncertainty and source context.
    return sorted({match.group() for match in _ACTIVITY_ABSENCE.finditer(text)
                   if not any(match.group() in source for source in observations)})[:12]


def activity_grounding_feedback(phrases):
    return {"phrases": phrases, "instruction": "这些实际活动否定缺少业务来源中的对应表述。删除无依据的未实施断言，保留已确认事实及合成/缺项限制；"
            "不要换同义词继续断言未检测、未使用设备或未实施质量控制。资料未提供不等于活动未发生，也不能反推已实施；"
            "只有来源确实支持时才写相应资料未提供。修订仍须保存授权与版本校验。"}


def unsupported_table_rows(content, business_results):
    """Screen known identifier rows against record-shaped sources, not semantics."""
    records, source_lines = set(), set()

    def visit(value):
        if isinstance(value, dict):
            # ponytail: exact scalar identifiers in a business object only. A
            # match permits semantic review; it does not certify the other cells.
            records.update(v for k, v in value.items() if isinstance(v, str)
                           and k not in {"text", "summary", "description", "warnings", "disclaimer", "provenance"})
            for key, child in value.items():
                if key not in {"warnings", "disclaimer", "provenance"}:
                    visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)
        elif isinstance(value, str):
            source_lines.update(line.strip() for line in value.splitlines())

    for result in business_results:
        visit(result)
    return [number for number, line in enumerate(content.splitlines(), 1)
            if line.strip().startswith("|") and line.strip() not in source_lines
            and any(re.match(r"[A-Za-z]{1,8}\d", cell.strip().strip("*`"))
                    and cell.strip().strip("*`") not in records for cell in line.strip().strip("|").split("|"))]


def table_grounding_feedback(lines):
    return {"table_lines": lines[:12], "truncated": len(lines) > 12,
            "instruction": "这些正文表格行缺少对应的结构化记录依据。删除自行展开的编号/编号范围及其他栏位推断，"
            "改为来源原有粒度的汇总和缺项文字；不得把缺日期反推为备注已填写，也不能补造完整记录编号。"
            "若正文已有来源支持的汇总段及缺项原句，直接保留这些原句，只删除无依据的明细表。"
            "不得连同已知缺项记录编号一起删除，或概括成‘部分记录缺少字段’而丢失具体编号和缺项对应关系。"
            "保留原有数量、明确缺项、限制及合成性质，不改写其余事实。行号从1开始；修订仍须保存授权与版本校验。"}


def internal_field_names(text: str) -> set[str]:
    """Known service fields, for comparison with an explicit request for diagnostics."""
    return {match[0].casefold() for match in _INTERNAL_FIELDS.finditer(text)}


def report_body_issues(content: str, internal_values=()) -> list[str]:
    """Scan the full body; return fixed issue codes, never copied sensitive text."""
    issues = []
    if _INTERNAL_FIELDS.search(content):
        issues.append("internal_fields_in_body")
    if _IMPLEMENTATION_DETAILS.search(content):
        issues.append("implementation_details_in_body")
    if any(isinstance(value, str) and len(value) >= 8 and value in content for value in internal_values):
        issues.append("internal_identifiers_in_body")
    return issues


def report_wording_feedback(content: str, *, title: str = "") -> dict:
    """Locate known wording without echoing surrounding text or internal IDs."""
    matches = []
    truncated = False
    for field, text in (("title", title), ("content", content)):
        for match in _IMPLEMENTATION_DETAILS.finditer(text):
            if len(matches) == 12:
                truncated = True
                break
            matches.append({"field": field, "line": text.count("\n", 0, match.start()) + 1,
                            "start": match.start(), "end": match.end(),
                            "text": " ".join(match.group().split()),
                            "action": ("去除软件运行过程分句，不要换成其他软件名称；保留同句中有来源支持的业务限制。"
                                       if match.lastgroup == "runtime_narration" else
                                       "移出实现术语或工具过程，仅按来源保留业务含义；不得猜测替换。")})
        if truncated:
            break
    return {"matches": matches, "truncated": truncated,
            "instruction": "按位置只修订含命中短语的表述，不重新起草其余内容。行号从1开始，start/end为字段内字符偏移。"
                "软件运行、工具调用、评测过程和正文自检保证即使来自来源警告，也只留在交接说明，不写入报告。"
                "不要追加‘内部标识未写入’‘所有数值均按来源保留’等自我证明来代替修订。"
                "同句含合成、未复核或结果缺失等业务限制时，保留来源明确支持的部分；"
                "不能把未运行软件改成未开展检测或未提供结果，不能将登记方法改成已实施。"
                "保持数值、单位、编号、缺项及来源含义，检查全文后按原流程申请保存；不要换同义词继续描述运行过程。"
                "这里只列有限命中位置，不是完整业务复核或自动替换指令。"}


def review_stored_report(version) -> dict:
    """Review the actual immutable full text, not its page or a worker's summary."""
    lineage = version.published_result_lineage
    values = [version.project_id, version.deliverable_id, version.version_id, version.content_hash,
              version.source_plan_version_id, *version.analysis_result_ids, *version.published_result_ids]
    values.extend(value for row in [*lineage, *version.analysis_lineage] for value in row.values())
    issues = report_body_issues(version.content, values)
    if not version.published_result_ids:
        issues.append("report_publication_required")
    if set(version.published_result_ids) != {row.get("published_result_id") for row in lineage}:
        issues.append("published_lineage_unavailable")
    if not set(version.analysis_result_ids) <= {row.get("result_id") for row in lineage}:
        issues.append("unpublished_analysis_in_report")
    observed_hash = hashlib.sha256(version.content.encode("utf-8")).hexdigest()
    if observed_hash != version.content_hash:
        issues.append("content_hash_mismatch")
    if version.revalidation_reasons:
        issues.append("source_revalidation_required")
    return {"status": "needs_revision" if issues else "passed", "source": "stored_version",
            "version_id": version.version_id, "version": version.version, "content_hash": version.content_hash,
            "checked_chars": len(version.content), "full_text_checked": True, "issues": issues,
            "scope": "publication_and_known_internal_content", "business_review": "required",
            **({"wording_feedback": report_wording_feedback(version.content)} if "implementation_details_in_body" in issues else {}),
            "source_issues": sorted({reason.split(":", 1)[0] for reason in version.revalidation_reasons})}


def report_recovery(reviews: list[dict], *, repair_attempts: int = 0) -> dict:
    """Route server-observed failures; never grant publication or write authority."""
    codes = {code for review in reviews if review.get("status") != "passed" for code in review.get("issues", [])}
    automatic = False
    if not codes:
        route, instruction = "ready", "自动检查通过，仍需业务复核。"
    elif codes & {"report_effect_unknown", "content_hash_mismatch", "report_review_unavailable"}:
        route, instruction = "verify_saved_state", "先核实实际保存版本与执行记录；本轮停止自动写入，不重放结果不明的操作。"
    elif codes & {"report_publication_required", "unpublished_analysis_in_report"}:
        route, instruction = "await_publication", "请先确认并发布拟采用的检测结果，再继续编写报告。本轮已停止自动保存和继续委派，不会为补齐条件自行发布。"
    elif codes & {"source_revalidation_required", "published_lineage_unavailable"}:
        reasons = {reason for review in reviews for reason in review.get("source_issues", [])}
        route = "review_sources"
        instruction = ("已发布结果缺少完整来源信息；请先核对来源记录并确认应采用的结果。修改正文不能补齐来源。"
                       if "published_lineage_incomplete" in reasons or "published_lineage_unavailable" in codes else
                       "项目资料、来源数据、方案或证据已变化；请先确认应采用的当前版本，再更新报告引用。本轮不重复保存旧内容。")
    elif codes <= {"internal_fields_in_body", "internal_identifiers_in_body", "implementation_details_in_body", "unsupported_activity_claim", "unsupported_table_detail", "invalid_result_reference", "saved_version_changed"}:
        automatic = repair_attempts < 2
        if not automatic:
            route, instruction = "repair_limit", "本轮修订仍未通过检查，已停止自动重试。请核对具体问题后再继续，避免重复保存与授权。"
        elif "saved_version_changed" in codes:
            route, instruction = "reread_version", "重新读取当前完整版本，再决定是否修订；不要覆盖并发修改。"
        elif "invalid_result_reference" in codes:
            route, instruction = "correct_references", "重新查询当前项目已发布结果，纠正引用标识；不要自行发布或改用原始结果绕过校验。"
        elif "implementation_details_in_body" in codes:
            route, instruction = "revise_body", "按来源核对完整正文和标题，改用已确认的业务名称，删除实现术语与工具过程描述；保留数值、单位、缺项、合成资料和未复核声明，不推断缺失事实。修订仍须保存授权与版本校验。"
        elif "unsupported_activity_claim" in codes:
            route, instruction = "revise_body", "按 grounding_feedback 删除无来源支撑的活动否定，保留来源明确的事实和限制；不能由资料缺失推断活动未实施。修订仍须授权与版本校验。"
        elif "unsupported_table_detail" in codes:
            route, instruction = "revise_body", "按 grounding_feedback 将无对应记录的明细表恢复为来源原有粒度的文字；不要补造编号或其他单元格状态。修订仍须授权与版本校验。"
        else:
            route, instruction = "revise_body", "读取完整正文，清理已识别内部字段或标识后再保存修订版；修订仍遵守当前版本与保存授权。"
    else:
        route, instruction = "inspect_write", "本次修改未完成；请先核对操作结果，再决定后续修订，本轮不自动重试。"
    return {"route": route, "automatic_repair_allowed": automatic, "repair_attempts": repair_attempts, "instruction": instruction}


def report_delivery_summary(reviews: list[dict]) -> str:
    saved = [r for r in reviews if r.get("source") == "stored_version"]
    blocked = [r for r in reviews if r.get("status") != "passed"]
    lines = [f"已核对 {len(saved)} 份已保存候选报告的实际全文。" if saved else "本次尚未保存符合前置条件的报告。"]
    if blocked:
        codes = {code for review in blocked for code in review.get("issues", [])}
        if codes & {"report_publication_required", "unpublished_analysis_in_report", "published_lineage_unavailable"}:
            lines.append("检测结果尚未完整发布并关联到当前项目；请先确认发布，再保存报告。")
        if "invalid_result_reference" in codes:
            lines.append("报告引用标识不正确，需要重新查询已发布结果并纠正引用。")
        if codes & {"internal_fields_in_body", "internal_identifiers_in_body"}:
            lines.append("实际正文仍含内部字段或系统标识，需要清理后保存修订版。")
        if "implementation_details_in_body" in codes:
            lines.append("报告仍含实现术语或工具过程描述，需改为已确认的业务表述并保留事实与限制。")
        if "unsupported_activity_claim" in codes:
            lines.append("报告把资料缺失或合成性质扩写为实际活动未实施，缺少相应来源，需要修订。")
        if "unsupported_table_detail" in codes:
            lines.append("报告明细表缺少对应记录依据，需恢复来源原有的信息粒度后再保存。")
        if codes & {"content_hash_mismatch", "source_revalidation_required", "saved_version_changed", "report_review_unavailable"}:
            lines.append("保存版本或来源核验未通过，需重新读取核对。")
        if "report_effect_unknown" in codes:
            lines.append("本次保存结果尚不确定，须先核实已有版本再决定后续操作。")
        elif "report_write_failed" in codes:
            lines.append("本次修改尚未完成，不能把旧版本当作本次交付。")
        lines.append("当前报告不能作为已完成复核的交付；已有版本保留，未自动重复写入。")
    else:
        versions = "、".join(str(review["version"]) for review in saved)
        lines.append(f"候选稿版本：{versions}。发布引用及已识别内部内容检查通过，可在项目成果区打开。")
        lines.append("这不代表业务内容、工程结论或正式批准已通过复核。")
    return "\n".join(lines)
