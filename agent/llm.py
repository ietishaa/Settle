"""Anthropic client setup. The key comes from ``.env`` (never committed); without one, callers fall back
to deterministic, non-LLM output so the pipeline and tests run offline."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
MODEL = os.environ.get("SETTLE_LLM_MODEL", "claude-opus-5-5")
EFFORT = os.environ.get("SETTLE_LLM_EFFORT", "medium")
# On a safety decline the API re-runs the request on a fallback model inside the same call.
FALLBACK_BETA = "server-side-fallback-2026-07-01"


def load_env() -> None:
    try:
        from dotenv import load_dotenv
    except ImportError:  # python-dotenv is optional at runtime
        return
    load_dotenv(ROOT / ".env", override=False)


def get_client() -> Any | None:
    """An ``anthropic.Anthropic`` client if ANTHROPIC_API_KEY is configured, else None."""
    load_env()
    if not os.environ.get("ANTHROPIC_API_KEY"):
        return None
    try:
        import anthropic
    except ImportError:
        return None
    return anthropic.Anthropic()


def create_message(client: Any, **kwargs: Any) -> Any:
    """One Messages API call with the project defaults (model, effort, refusal fallback)."""
    kwargs.setdefault("model", MODEL)
    kwargs.setdefault("max_tokens", 16000)
    kwargs.setdefault("output_config", {"effort": EFFORT})
    return client.beta.messages.create(betas=[FALLBACK_BETA], fallbacks="default", **kwargs)


def text_of(message: Any) -> str:
    return "\n".join(b.text for b in message.content if getattr(b, "type", None) == "text").strip()
