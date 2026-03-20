"""Configuration via environment variables and defaults."""

from pydantic_settings import BaseSettings


class Config(BaseSettings):
    model_config = {"env_prefix": "FB_REVIEW_"}

    anthropic_api_key: str = ""
    model: str = "claude-opus-4-6"
    max_turns: int = 40
    confidence_threshold: float = 0.7
    max_context_tokens: int = 180_000
    chunk_size: int = 30_000  # max chars of diff per review chunk

    # LLM provider: "anthropic" or "ollama"
    provider: str = "anthropic"
    ollama_base_url: str = "http://localhost:11434/v1"
    ollama_model: str = "qwen3:14b"

    # F3: Review memory
    memory_path: str = ""  # default: ~/.fb-review/memory.json

    # F4: Auto-severity calibration
    calibration_enabled: bool = True
    calibration_model: str = "claude-haiku-4-5-20251001"

    # Parallel chunk processing
    parallel_chunks: bool = True
    max_parallel_workers: int = 4

    @property
    def effective_model(self) -> str:
        """Return the model name for the active provider."""
        if self.provider == "ollama":
            return self.ollama_model
        return self.model

    def get_api_key(self) -> str:
        """Return the API key, checking FB_REVIEW_ANTHROPIC_API_KEY first, then ANTHROPIC_API_KEY.

        ``FB_REVIEW_ANTHROPIC_API_KEY`` is read automatically by pydantic-settings
        (via the ``FB_REVIEW_`` env prefix) into ``self.anthropic_api_key``.
        If that is empty, we fall back to the standard ``ANTHROPIC_API_KEY`` env var
        so users with a global key don't need to duplicate it.
        """
        import os

        return self.anthropic_api_key or os.environ.get("ANTHROPIC_API_KEY", "")

    def get_memory_path(self) -> "Path":
        from pathlib import Path

        if self.memory_path:
            return Path(self.memory_path)
        return Path.home() / ".fb-review" / "memory.json"
