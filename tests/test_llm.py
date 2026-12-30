from __future__ import annotations

from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from review_agent.llm import (
    PRICES_PER_MTOK,
    SUBMIT_TOOL,
    AgentLoopError,
    ModelRefusalError,
    Tool,
    run_tool_loop,
)
from tests.fakes import OneShotClient, tool_use


class Echo(BaseModel):
    message: str


SYSTEM = "You are a test assistant."


def test_default_pricing_uses_sonnet_5_5():
    assert PRICES_PER_MTOK["claude-sonnet-5-5"] == (2.0, 10.0)
    assert set(PRICES_PER_MTOK) == {"claude-haiku-4-5-20251001", "claude-sonnet-5-5"}


def test_successful_submit_on_first_turn_uses_auto_and_16000_tokens():
    calls = []

    def scripted_create(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(
            content=[tool_use(SUBMIT_TOOL, {"message": "hello"})],
            stop_reason="tool_use",
            usage=SimpleNamespace(input_tokens=10, output_tokens=5),
        )

    client = SimpleNamespace(messages=SimpleNamespace(create=scripted_create))
    result, usage = run_tool_loop(system=SYSTEM, prompt="go", output_model=Echo, client=client)
    assert result.message == "hello"
    assert usage["llm_calls"] == 1
    assert calls[0]["tool_choice"] == {"type": "auto"}
    assert calls[0]["max_tokens"] == 16000


def test_end_turn_reminds_model_and_recovers():
    """Model returns end_turn with no tool -> loop nudges it and succeeds on next turn."""
    calls = []

    def scripted_create(**kwargs):
        calls.append({**kwargs, "messages": list(kwargs["messages"])})
        if len(calls) == 1:
            return SimpleNamespace(
                content=[SimpleNamespace(type="text", text="Here is my draft answer.")],
                stop_reason="end_turn",
                usage=SimpleNamespace(input_tokens=10, output_tokens=5),
            )
        return SimpleNamespace(
            content=[tool_use(SUBMIT_TOOL, {"message": "submitted"})],
            stop_reason="tool_use",
            usage=SimpleNamespace(input_tokens=10, output_tokens=5),
        )

    client = SimpleNamespace(messages=SimpleNamespace(create=scripted_create))
    result, usage = run_tool_loop(system=SYSTEM, prompt="go", output_model=Echo, client=client, max_turns=4)
    assert result.message == "submitted"
    assert usage["llm_calls"] == 2
    nudge = calls[1]["messages"][-1]
    assert nudge["role"] == "user"
    assert SUBMIT_TOOL in nudge["content"]


def test_end_turn_exhausts_max_turns():
    """Repeated end_turn with no tools exhausts max_turns and raises AgentLoopError."""
    calls = []

    def scripted_create(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(
            content=[],
            stop_reason="end_turn",
            usage=SimpleNamespace(input_tokens=10, output_tokens=5),
        )

    client = SimpleNamespace(messages=SimpleNamespace(create=scripted_create))
    with pytest.raises(AgentLoopError, match="max_turns|after 3 turns"):
        run_tool_loop(system=SYSTEM, prompt="go", output_model=Echo, client=client, max_turns=3)
    assert len(calls) == 3


def test_refusal_raises_immediately_without_retry():
    """stop_reason='refusal' raises ModelRefusalError (not AgentLoopError) with no retry."""
    calls = []

    def scripted_create(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text="I cannot assist with that.")],
            stop_reason="refusal",
            usage=SimpleNamespace(input_tokens=10, output_tokens=5),
        )

    client = SimpleNamespace(messages=SimpleNamespace(create=scripted_create))
    with pytest.raises(ModelRefusalError, match="refusal") as exc_info:
        run_tool_loop(system=SYSTEM, prompt="go", output_model=Echo, client=client, max_turns=5)
    assert not isinstance(exc_info.value, AgentLoopError)
    assert len(calls) == 1


def test_thinking_blocks_are_passed_back_unchanged():
    """Thinking blocks in assistant content must be forwarded verbatim on the next turn."""
    thinking_block = SimpleNamespace(type="thinking", thinking="Let me inspect first.", signature="sig_123")
    calls = []

    def scripted_create(**kwargs):
        calls.append({**kwargs, "messages": list(kwargs["messages"])})
        if len(calls) == 1:
            return SimpleNamespace(
                content=[thinking_block, tool_use("ping", {})],
                stop_reason="tool_use",
                usage=SimpleNamespace(input_tokens=10, output_tokens=5),
            )
        return SimpleNamespace(
            content=[tool_use(SUBMIT_TOOL, {"message": "done"})],
            stop_reason="tool_use",
            usage=SimpleNamespace(input_tokens=10, output_tokens=5),
        )

    ping_tool = Tool(name="ping", description="ping", input_schema={"type": "object"}, fn=lambda: "pong")
    client = SimpleNamespace(messages=SimpleNamespace(create=scripted_create))
    result, _ = run_tool_loop(
        system=SYSTEM, prompt="go", output_model=Echo, tools=[ping_tool], client=client, max_turns=4
    )
    assert result.message == "done"
    assistant_msg = calls[1]["messages"][1]
    assert assistant_msg["role"] == "assistant"
    assert assistant_msg["content"][0] is thinking_block


def test_max_tokens_raises_immediately():
    """Model hits max_tokens with no tools -> raise immediately."""
    client = OneShotClient([], stop_reason="max_tokens")
    with pytest.raises(AgentLoopError, match="max_tokens"):
        run_tool_loop(system=SYSTEM, prompt="go", output_model=Echo, client=client)


def test_unknown_tool_returns_error_to_model_and_retries():
    """Calling an unknown tool sends is_error feedback; second turn submits correctly."""
    from types import SimpleNamespace

    calls = []

    def scripted_create(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return SimpleNamespace(
                content=[tool_use("nonexistent_tool", {})],
                stop_reason="tool_use",
                usage=SimpleNamespace(input_tokens=10, output_tokens=5),
            )
        return SimpleNamespace(
            content=[tool_use("submit_result", {"message": "recovered"})],
            stop_reason="tool_use",
            usage=SimpleNamespace(input_tokens=10, output_tokens=5),
        )

    fake = SimpleNamespace(messages=SimpleNamespace(create=scripted_create))
    result, usage = run_tool_loop(system=SYSTEM, prompt="go", output_model=Echo, client=fake, max_turns=4)
    assert result.message == "recovered"
    assert usage["llm_calls"] == 2
    # The message history for the second LLM call is:
    #   [user(initial), assistant(turn1), user(tool_results)]
    second_call_messages = calls[1]["messages"]
    # Find the user message that carries tool results (role=user, content is a list of dicts)
    tool_result_msgs = [m for m in second_call_messages
                        if m["role"] == "user" and isinstance(m["content"], list)]
    assert tool_result_msgs, "Expected a user message with tool results in the second call"
    error_blocks = [b for b in tool_result_msgs[-1]["content"]
                    if isinstance(b, dict) and b.get("is_error")]
    assert len(error_blocks) == 1
    assert "nonexistent_tool" in error_blocks[0]["content"]
