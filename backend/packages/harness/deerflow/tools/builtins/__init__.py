"""Lazy built-in exports; importing one tool does not activate other applications."""

from importlib import import_module

_EXPORTS = {
    "ask_clarification_tool": ("clarification_tool", "ask_clarification_tool"),
    "knowledge_incremental_update_tool": ("knowledge_tools", "knowledge_incremental_update_tool"),
    "knowledge_list_images_tool": ("knowledge_tools", "knowledge_list_images_tool"),
    "knowledge_read_evidence_tool": ("knowledge_tools", "knowledge_read_evidence_tool"),
    "knowledge_read_file_tool": ("knowledge_tools", "knowledge_read_file_tool"),
    "knowledge_search_evidence_tool": ("knowledge_tools", "knowledge_search_evidence_tool"),
    "knowledge_search_index_tool": ("knowledge_tools", "knowledge_search_index_tool"),
    "present_file_tool": ("present_file_tool", "present_file_tool"),
    "proposal_save_markdown_tool": ("proposal_workspace_tool", "proposal_save_markdown_tool"),
    "setup_agent": ("setup_agent_tool", "setup_agent"),
    "task_tool": ("task_tool", "task_tool"),
    "update_agent": ("update_agent_tool", "update_agent"),
    "view_image_tool": ("view_image_tool", "view_image_tool"),
}
__all__ = list(_EXPORTS)


def __getattr__(name):
    if name not in _EXPORTS:
        raise AttributeError(name)
    module, attribute = _EXPORTS[name]
    value = getattr(import_module(f".{module}", __name__), attribute)
    globals()[name] = value
    return value
