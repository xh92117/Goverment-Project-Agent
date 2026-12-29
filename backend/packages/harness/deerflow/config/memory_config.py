"""Configuration for memory mechanism."""

from typing import Annotated

from pydantic import BaseModel, Field, model_validator


class MemoryEngineeringConfig(BaseModel):
    """Independent NDT rollout flags; background model calls have a separate cap."""

    archive_enabled: bool = False
    recall_enabled: bool = False
    lifecycle_enabled: bool = False
    extraction_enabled: bool = False
    distillation_enabled: bool = False
    shadow_recall: bool = False
    active_capacity: int = Field(default=100, ge=1, le=500)
    dormant_after_tasks: int = Field(default=20, ge=1)
    promote_after_tasks: int = Field(default=3, ge=1)
    max_input_tokens: int = Field(default=272000, ge=1024)
    model_context_windows: dict[str, Annotated[int, Field(strict=True, ge=1024)]] = Field(default_factory=dict)
    reserve_output_tokens: int = Field(default=8192, ge=256)
    safety_margin_tokens: int = Field(default=13600, ge=0)
    max_calls_per_task: int = Field(default=20, ge=1, le=200)
    background_calls_per_day: int = Field(default=20, ge=0, le=1000)
    max_attempts: int = Field(default=3, ge=1, le=10)
    lease_seconds: int = Field(default=300, ge=30, le=3600)
    poll_seconds: int = Field(default=5, ge=1, le=60)
    background_concurrency: int = Field(default=2, ge=1, le=4)

    @model_validator(mode="after")
    def valid_rollout(self):
        if (self.recall_enabled or self.lifecycle_enabled or self.extraction_enabled or self.distillation_enabled) and not self.archive_enabled:
            raise ValueError("Reliable archive is required before enabling memory engineering")
        reserved = self.reserve_output_tokens + self.safety_margin_tokens
        if reserved >= self.max_input_tokens:
            raise ValueError("Input capacity must exceed output reserve and safety margin")
        for model_name, capacity in self.model_context_windows.items():
            if reserved >= capacity:
                raise ValueError(f"Context window for {model_name} must exceed output reserve and safety margin")
        return self


class MemoryConfig(BaseModel):
    """Configuration for global memory mechanism."""

    enabled: bool = Field(
        default=True,
        description="Whether to enable memory mechanism",
    )
    engineering: MemoryEngineeringConfig = Field(default_factory=MemoryEngineeringConfig)
    storage_path: str = Field(
        default="",
        description=(
            "Path to store memory data. "
            "If empty, defaults to per-user memory at `{base_dir}/users/{user_id}/memory.json`. "
            "Absolute paths are used as-is and opt out of per-user isolation "
            "(all users share the same file). "
            "Relative paths are resolved against `Paths.base_dir` "
            "(not the backend working directory). "
            "Note: if you explicitly set this to `.deer-flow/memory.json`, "
            "the file resolves as `{base_dir}/.deer-flow/memory.json`; "
            "migrate existing data or use an absolute path to preserve the old location."
        ),
    )
    storage_class: str = Field(
        default="deerflow.agents.memory.storage.FileMemoryStorage",
        description="The class path for memory storage provider",
    )
    debounce_seconds: int = Field(
        default=30,
        ge=1,
        le=300,
        description="Seconds to wait before processing queued updates (debounce)",
    )
    model_name: str | None = Field(
        default=None,
        description="Model name to use for memory updates (None = use default model)",
    )
    max_facts: int = Field(
        default=100,
        ge=10,
        le=500,
        description="Maximum number of facts to store",
    )
    fact_confidence_threshold: float = Field(
        default=0.7,
        ge=0.0,
        le=1.0,
        description="Minimum confidence threshold for storing facts",
    )
    injection_enabled: bool = Field(
        default=True,
        description="Whether to inject memory into system prompt",
    )
    max_injection_tokens: int = Field(
        default=2000,
        ge=100,
        le=8000,
        description="Maximum tokens to use for memory injection",
    )


# Global configuration instance
_memory_config: MemoryConfig = MemoryConfig()


def get_memory_config() -> MemoryConfig:
    """Get the current memory configuration."""
    return _memory_config


def set_memory_config(config: MemoryConfig) -> None:
    """Set the memory configuration."""
    global _memory_config
    _memory_config = config


def load_memory_config_from_dict(config_dict: dict) -> None:
    """Load memory configuration from a dictionary."""
    global _memory_config
    _memory_config = MemoryConfig(**config_dict)


def user_memory_config(config: MemoryConfig, user_id: str) -> MemoryConfig:
    import json

    from deerflow.config.paths import get_paths
    path = get_paths().user_dir(user_id) / "memory-preferences.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return config.model_copy(deep=True)
    enabled = data.get("enabled", config.enabled)
    if not isinstance(enabled, bool):
        raise ValueError("Invalid memory preference")
    injection = data.get("injection_enabled", enabled if "enabled" in data else config.injection_enabled)
    if not isinstance(injection, bool):
        raise ValueError("Invalid memory read preference")
    engineering = MemoryEngineeringConfig.model_validate({**config.engineering.model_dump(), **data.get("engineering", {})})
    return config.model_copy(update={"enabled": enabled, "injection_enabled": injection, "engineering": engineering})


def set_user_memory_enabled(user_id: str, enabled: bool) -> None:
    set_user_memory_preferences(user_id, {"enabled": enabled, "injection_enabled": enabled})


def memory_engineering_adopted(user_id: str) -> bool:
    from deerflow.config.paths import get_paths

    return (get_paths().user_dir(user_id) / "memory-engineering.adopted").exists()


def mark_memory_engineering_adopted(user_id: str) -> None:
    from deerflow.config.paths import get_paths

    path = get_paths().user_dir(user_id) / "memory-engineering.adopted"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(exist_ok=True)


def set_user_memory_preferences(user_id: str, updates: dict, *, engineering_base: MemoryEngineeringConfig | None = None) -> None:
    import json
    import os
    import tempfile

    from deerflow.config.paths import get_paths
    path = get_paths().user_dir(user_id) / "memory-preferences.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = {}
    updates = dict(updates)
    if "engineering" in updates:
        flags = {**data.get("engineering", {}), **updates["engineering"]}
        if engineering_base is not None:
            # Revalidate against the latest file, after the request's snapshot.
            MemoryEngineeringConfig.model_validate({**engineering_base.model_dump(), **flags})
        updates["engineering"] = flags
    data.update(updates)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        json.dump(data, handle)
        temporary = handle.name
    try:
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
