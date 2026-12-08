"""Milestone 1: one model call, one tool call, one more model call.

    .venv\\Scripts\\python -m fellowship_curator.agent.hello "What day of the week is it?"
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from datetime import date

from fellowship_curator.agent.providers import LLMProvider, ProviderError
from fellowship_curator.agent.providers.ollama import OllamaProvider
from fellowship_curator.agent.types import Message, ToolSpec

SYSTEM = (
    "You are a helpful assistant. You don't know today's date unless a tool tells you. "
    "Use a tool when it helps; otherwise answer directly and briefly."
)

GET_TODAY = ToolSpec(
    name="get_today",
    description="Today's date (YYYY-MM-DD) and the day of the week.",
    parameters={"type": "object", "properties": {}, "required": []},
)


def get_today() -> str:
    today = date.today()
    return json.dumps({"date": today.isoformat(), "weekday": today.strftime("%A")})


# Tool name -> the function that runs it. Results are strings: the model only reads text.
FAKE_TOOLS: dict[str, Callable[..., str]] = {"get_today": get_today}


def round_trip(provider: LLMProvider, question: str) -> list[Message]:
    """Ask `question` with `get_today` available. If the model calls the tool, run it,
    send the result back, and ask the model again. Returns the whole transcript, ending
    with the model's last reply."""
    messages = [Message.system(SYSTEM), Message.user(question)]
    result = provider.chat(messages, [GET_TODAY])
    messages.append(result.message)


    today = "{}"
    is_any_tool_calls = False
    for toolCall in result.message.tool_calls:
        is_any_tool_calls = True
        if toolCall.name == GET_TODAY.name:
            today = get_today()
            messages.append(Message(
                role="tool",
                content=today,
                tool_call_id=toolCall.id,
                tool_name=toolCall.name
            ))
    if is_any_tool_calls:
        result = provider.chat(messages, [GET_TODAY])
        messages.append(result.message)


    return messages


def show(message: Message) -> str:
    if message.tool_calls:
        calls = ", ".join(f"{c.name}({json.dumps(c.arguments)})" for c in message.tool_calls)
        return f"[{message.role}] calls {calls}"
    label = f"tool:{message.tool_name}" if message.role == "tool" else message.role
    return f"[{label}] {message.content}"


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    question = " ".join(args) or "What day of the week is it today?"
    try:
        transcript = round_trip(OllamaProvider(), question)
    except ProviderError as e:
        print(e, file=sys.stderr)
        return 1
    for message in transcript:
        print(show(message))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
