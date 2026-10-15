import logging
import os

from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)


class GatewayConfig(BaseModel):
    """Configuration for the API Gateway."""

    host: str = Field(default="0.0.0.0", description="Host to bind the gateway server")
    port: int = Field(default=8001, description="Port to bind the gateway server")
    enable_docs: bool = Field(default=True, description="Enable Swagger/ReDoc/OpenAPI endpoints")
    enable_local_auth: bool = Field(
        default=True,
        description="Enable built-in local user authentication, setup, and owner isolation",
    )


_gateway_config: GatewayConfig | None = None


def get_gateway_config() -> GatewayConfig:
    """Get gateway config, loading from environment if available."""
    global _gateway_config
    if _gateway_config is None:
        local_auth = os.getenv("GATEWAY_ENABLE_LOCAL_AUTH", "true").strip().lower()
        if local_auth not in {"true", "false"}:
            raise ValueError("GATEWAY_ENABLE_LOCAL_AUTH must be true or false")
        _gateway_config = GatewayConfig(
            host=os.getenv("GATEWAY_HOST", "0.0.0.0"),
            port=int(os.getenv("GATEWAY_PORT", "8001")),
            enable_docs=os.getenv("GATEWAY_ENABLE_DOCS", "true").lower() == "true",
            enable_local_auth=local_auth == "true",
        )
        if not _gateway_config.enable_local_auth:
            logger.warning("SECURITY: Local authentication is disabled; use GATEWAY_ENABLE_LOCAL_AUTH=false only in a controlled development environment")
    return _gateway_config
