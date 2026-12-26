"""Optional LLM interpretation providers. Credentials stay server-side."""

from app.services.llm.provider import (
    LlmProviderError,
    LlmProviderResult,
    build_provider,
)

__all__ = [
    "LlmProviderError",
    "LlmProviderResult",
    "build_provider",
    "create_proposal",
]


def __getattr__(name: str):
    if name == "create_proposal":
        from app.services.llm.assisted_planner import create_proposal

        return create_proposal
    raise AttributeError(name)
