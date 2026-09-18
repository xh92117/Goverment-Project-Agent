"""One explicit boundary for the retired declaration application."""

from fastapi import HTTPException

from deerflow.config.business_config import legacy_declaration_enabled


def require_legacy_application() -> None:
    if not legacy_declaration_enabled():
        raise HTTPException(404, "The legacy application is disabled. Use the NDT API.")
