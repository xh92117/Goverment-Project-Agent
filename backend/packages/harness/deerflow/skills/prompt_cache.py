"""Refresh an existing optional prompt cache without importing another agent."""

import sys


async def refresh_skills_system_prompt_cache_async() -> None:
    # NDT loads its bound skills on every run. Only the optional generic agent
    # owns this cache, so a skills API call must not initialize that agent.
    prompt = sys.modules.get("deerflow.agents.lead_agent.prompt")
    if prompt is not None:
        await prompt.refresh_skills_system_prompt_cache_async()
