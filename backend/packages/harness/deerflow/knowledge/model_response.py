"""Text projection used by knowledge model JSON parsers."""

from typing import Any


def response_text(content: Any) -> str:
    """Keep provider text block order without reading nested or non-text fields."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and isinstance(block.get("text"), str):
                parts.append(block["text"])
        return "\n".join(parts)
    return str(content or "")
