"""Adapter for OpenAI-compatible LLM APIs (Ollama, etc.)."""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field


# ---------------------------------------------------------------------------
# Response dataclasses — mirror Anthropic SDK attribute interface
# ---------------------------------------------------------------------------

@dataclass
class TextBlock:
    text: str
    type: str = "text"


@dataclass
class ToolUseBlock:
    id: str
    name: str
    input: dict
    type: str = "tool_use"


@dataclass
class NormalizedResponse:
    content: list[TextBlock | ToolUseBlock]
    stop_reason: str


# ---------------------------------------------------------------------------
# Format translators
# ---------------------------------------------------------------------------

def _anthropic_tools_to_openai(tools: list[dict]) -> list[dict]:
    """Convert Anthropic-format tool defs to OpenAI function-calling format."""
    openai_tools = []
    for tool in tools:
        openai_tools.append({
            "type": "function",
            "function": {
                "name": tool["name"],
                "description": tool.get("description", ""),
                "parameters": tool.get("input_schema", {}),
            },
        })
    return openai_tools


def _convert_messages_to_openai(
    messages: list[dict],
    system_prompt: str,
) -> list[dict]:
    """Convert Anthropic-format message history to OpenAI chat format.

    Handles:
    - system prompt → system message
    - tool_use content blocks → assistant message with tool_calls
    - tool_result content blocks → role:tool messages
    - plain text content → as-is
    """
    openai_messages: list[dict] = []

    if system_prompt:
        openai_messages.append({"role": "system", "content": system_prompt})

    for msg in messages:
        role = msg["role"]
        content = msg["content"]

        # Simple string content
        if isinstance(content, str):
            openai_messages.append({"role": role, "content": content})
            continue

        # List of content blocks (Anthropic format)
        if isinstance(content, list):
            # Check if this is a tool_result list (user message with results)
            if content and isinstance(content[0], dict) and content[0].get("type") == "tool_result":
                for block in content:
                    openai_messages.append({
                        "role": "tool",
                        "tool_call_id": block["tool_use_id"],
                        "content": block.get("content", ""),
                    })
                continue

            # Assistant message with mixed text + tool_use blocks
            if role == "assistant":
                text_parts = []
                tool_calls = []
                for block in content:
                    if isinstance(block, dict):
                        if block.get("type") == "text":
                            text_parts.append(block["text"])
                        elif block.get("type") == "tool_use":
                            tool_calls.append({
                                "id": block["id"],
                                "type": "function",
                                "function": {
                                    "name": block["name"],
                                    "arguments": json.dumps(block["input"]),
                                },
                            })

                assistant_msg: dict = {"role": "assistant"}
                assistant_msg["content"] = "\n".join(text_parts) if text_parts else None
                if tool_calls:
                    assistant_msg["tool_calls"] = tool_calls
                openai_messages.append(assistant_msg)
                continue

            # User message with text blocks
            text_parts = []
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    text_parts.append(block["text"])
            if text_parts:
                openai_messages.append({"role": role, "content": "\n".join(text_parts)})

    return openai_messages


# ---------------------------------------------------------------------------
# Lazy OpenAI client
# ---------------------------------------------------------------------------

def _get_openai_client(base_url: str):
    """Lazily import and create an OpenAI client."""
    try:
        from openai import OpenAI
    except ImportError:
        raise ImportError(
            "The 'openai' package is required for Ollama support. "
            "Install it with: pip install ya-code-review[ollama]"
        )
    return OpenAI(api_key="ollama", base_url=base_url)


# ---------------------------------------------------------------------------
# Adapter functions
# ---------------------------------------------------------------------------

def create_message_openai(
    model: str,
    max_tokens: int,
    system_prompt: str,
    tools: list[dict],
    messages: list[dict],
    base_url: str,
) -> NormalizedResponse:
    """Call an OpenAI-compatible API with tool support. Returns NormalizedResponse."""
    client = _get_openai_client(base_url)
    openai_messages = _convert_messages_to_openai(messages, system_prompt)
    openai_tools = _anthropic_tools_to_openai(tools)

    kwargs: dict = {
        "model": model,
        "max_tokens": max_tokens,
        "messages": openai_messages,
    }
    if openai_tools:
        kwargs["tools"] = openai_tools

    response = client.chat.completions.create(**kwargs)
    choice = response.choices[0]
    message = choice.message

    # Build normalized content blocks
    content: list[TextBlock | ToolUseBlock] = []

    if message.content:
        content.append(TextBlock(text=message.content))

    if message.tool_calls:
        for tc in message.tool_calls:
            tool_id = tc.id or f"call_{uuid.uuid4().hex[:8]}"
            try:
                args = json.loads(tc.function.arguments)
            except (json.JSONDecodeError, TypeError):
                args = {}
            content.append(ToolUseBlock(
                id=tool_id,
                name=tc.function.name,
                input=args,
            ))

    # Map finish_reason to Anthropic stop_reason
    stop_reason = "end_turn"
    if choice.finish_reason == "tool_calls":
        stop_reason = "tool_use"
    elif choice.finish_reason == "length":
        stop_reason = "max_tokens"

    return NormalizedResponse(content=content, stop_reason=stop_reason)


def create_message_simple_openai(
    model: str,
    max_tokens: int,
    system_prompt: str,
    messages: list[dict],
    base_url: str,
) -> str:
    """Simple text completion (no tools) via OpenAI-compatible API. Returns text."""
    client = _get_openai_client(base_url)
    openai_messages = _convert_messages_to_openai(messages, system_prompt)

    response = client.chat.completions.create(
        model=model,
        max_tokens=max_tokens,
        messages=openai_messages,
    )

    return response.choices[0].message.content or ""
