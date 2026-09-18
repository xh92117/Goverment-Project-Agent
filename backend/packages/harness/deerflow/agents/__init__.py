from .features import Next, Prev, RuntimeFeatures
from .thread_state import SandboxState, ThreadState


def __getattr__(name):
    # Loading thread_state must not initialize tools that import the executor.
    if name == "create_deerflow_agent":
        from .factory import create_deerflow_agent

        return create_deerflow_agent
    if name == "make_lead_agent":
        from .lead_agent import make_lead_agent

        return make_lead_agent
    raise AttributeError(name)


__all__ = [
    "create_deerflow_agent",
    "RuntimeFeatures",
    "Next",
    "Prev",
    "make_lead_agent",
    "SandboxState",
    "ThreadState",
]
