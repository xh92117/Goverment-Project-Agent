from .agent import make_lead_agent
from .prompt import prime_enabled_skills_cache

# Prime only when the lead agent loads, not when executor imports thread_state.
prime_enabled_skills_cache()

__all__ = ["make_lead_agent"]
