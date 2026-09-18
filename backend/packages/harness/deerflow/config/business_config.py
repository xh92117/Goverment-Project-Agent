"""Explicit opt-ins for archived application resources."""

import os


def legacy_declaration_enabled() -> bool:
    return os.getenv("NDT_LEGACY_ENABLED", "false").lower() == "true"


def development_skills_enabled() -> bool:
    return os.getenv("NDT_DEVELOPMENT_SKILLS_ENABLED", "false").lower() == "true"
