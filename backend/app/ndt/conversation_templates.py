"""Version-pinned business templates selected for one project conversation run."""

from app.ndt.kb.schemas import LibraryReference, StrictModel

TEMPLATE_REFS_KEY = "ndt_template_refs"


class ConversationTemplates(StrictModel):
    plan: LibraryReference | None = None
    report: LibraryReference | None = None

