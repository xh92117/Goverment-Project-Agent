"""Wire names shared by NDT tool bindings, audit events and public serialization."""

LEAD_TOOLS = {
    "delegate_expert": "delegate", "delegate_temporary": "delegate_temporary",
    "create_plan": "plan", "inspect_plan": "plan", "resume_plan": "plan",
}
EXPERT_TOOLS = {
    "get_project": "project", "get_capabilities": "capabilities", "list_deliverables": "deliverables",
    "read_draft": "draft_read", "create_draft": "draft_create", "update_draft": "draft_update",
    "list_published_results": "published_results", "list_demo_results": "demo_result_list",
    "read_demo_result": "demo_result_read", "check_demo_input": "demo_input_check", "calculate_demo": "demo_calculate",
    "list_datasets": "datasets", "get_dataset": "dataset", "list_analyses": "analyses",
    "list_software": "software_catalog", "match_software": "software_match", "get_software_sop": "software_sop",
    "preflight_software": "software_preflight", "submit_analysis": "submit", "get_analysis_status": "status",
    "get_analysis_result": "result", "publish_result": "result_publish", "wait_parameters": "wait_parameters",
    "resume_analysis": "resume", "cancel_analysis": "analysis_cancel", "retry_analysis": "analysis_retry",
    "list_actions": "trace",
}
EXPERT_NAMES = {operation: name for name, operation in EXPERT_TOOLS.items()}
TOOL_OPERATIONS = LEAD_TOOLS | EXPERT_TOOLS
LEAD_MESSAGES = frozenset(LEAD_TOOLS) | {"ndt_action"}
NATIVE_MESSAGES = LEAD_MESSAGES | frozenset(EXPERT_TOOLS)
