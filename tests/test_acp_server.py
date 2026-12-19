"""Tests for the ACP adapter in apps/acp/server.py."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

from acp.schema import AgentMessageChunk, TextContentBlock, ToolCallProgress
from pydantic_ai import Agent
from pydantic_ai.messages import ModelMessage, UserPromptPart
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, DeltaToolCalls, FunctionModel

from apps.acp.server import DeepAgentACP
from pydantic_deep import create_deep_agent


class _RecordingClient:
    """Stands in for the editor connection and records every session update."""

    def __init__(self) -> None:
        self.updates: list[Any] = []

    async def session_update(self, session_id: str, update: Any, **kwargs: Any) -> None:
        self.updates.append(update)


async def _call_tool_then_answer(
    messages: list[ModelMessage], info: AgentInfo
) -> AsyncIterator[str | DeltaToolCalls]:
    if len(messages) == 1:
        yield {
            0: DeltaToolCall(
                name="lookup", json_args='{"key": "release-code"}', tool_call_id="call-1"
            )
        }
    else:
        yield "done"


async def test_prompt_reports_tool_result_and_continues(tmp_path):
    agent: Agent[Any, str] = Agent(FunctionModel(stream_function=_call_tool_then_answer))

    @agent.tool_plain
    def lookup(key: str) -> str:
        return f"{key}=ALPHA-7731"

    server = DeepAgentACP(agent=agent)
    client = _RecordingClient()
    server.on_connect(client)
    session = await server.new_session(cwd=str(tmp_path))

    response = await server.prompt(
        [TextContentBlock(type="text", text="What is the release code?")],
        session_id=session.session_id,
    )

    assert response.stop_reason == "end_turn"
    texts = [
        u.content.text
        for u in client.updates
        if isinstance(u, AgentMessageChunk) and isinstance(u.content, TextContentBlock)
    ]
    assert not [t for t in texts if t.startswith("Error:")], texts
    assert "".join(texts) == "done"

    completed = [u for u in client.updates if isinstance(u, ToolCallProgress)]
    assert len(completed) == 1
    assert completed[0].tool_call_id == "call-1"
    assert completed[0].status == "completed"
    assert completed[0].content is not None
    assert completed[0].content[0].content.text == "release-code=ALPHA-7731"

    # The turn finished, so its messages are kept for the next one.
    assert len(server._session_histories[session.session_id]) == 4


async def test_prompt_retains_completed_tool_work_after_model_failure(tmp_path):
    from pydantic_ai.messages import ToolReturnPart

    request_count = 0

    async def stream(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str | DeltaToolCalls]:
        nonlocal request_count
        request_count += 1
        if request_count == 1:
            async for event in _call_tool_then_answer(messages, info):
                yield event
        elif request_count == 2:
            raise RuntimeError("model failed after the tool returned")
        else:
            parts = [part for message in messages for part in message.parts]
            assert any(
                isinstance(part, UserPromptPart) and part.content == "First turn" for part in parts
            )
            assert any(
                isinstance(part, ToolReturnPart) and part.content == "value for release-code"
                for part in parts
            )
            yield "History is intact."

    agent: Agent[Any, str] = Agent(FunctionModel(stream_function=stream))

    @agent.tool_plain
    def lookup(key: str) -> str:
        return f"value for {key}"

    server = DeepAgentACP(agent=agent)
    client = _RecordingClient()
    server.on_connect(client)
    session = await server.new_session(cwd=str(tmp_path))

    await server.prompt([TextContentBlock(text="First turn")], session.session_id)
    assert any(
        isinstance(update, AgentMessageChunk)
        and isinstance(update.content, TextContentBlock)
        and update.content.text.startswith("Error:")
        for update in client.updates
    )
    client.updates.clear()

    await server.prompt([TextContentBlock(text="Second turn")], session.session_id)
    assert any(
        isinstance(update, AgentMessageChunk)
        and isinstance(update.content, TextContentBlock)
        and update.content.text == "History is intact."
        for update in client.updates
    )


async def test_default_agent_keeps_deliverable_guidance_across_acp_turns(tmp_path: Path) -> None:
    seen: list[tuple[str, str]] = []

    async def stream(messages: list[ModelMessage], info: AgentInfo) -> AsyncIterator[str]:
        prompts = [
            part.content
            for message in messages
            for part in message.parts
            if isinstance(part, UserPromptPart) and isinstance(part.content, str)
        ]
        seen.append((prompts[-1], info.instructions or ""))
        yield "OK"

    agent = create_deep_agent(
        model=FunctionModel(stream_function=stream),
        output_type=str,
        include_skills=False,
        include_memory=False,
        include_subagents=False,
        context_discovery=False,
        cost_tracking=False,
    )
    server = DeepAgentACP(agent=agent)
    server.on_connect(AsyncMock())
    session = await server.new_session(cwd=str(tmp_path))
    requests = ["Keep a repeatable regression test.", "Document the minimum offline setup."]
    for request in requests:
        result = await server.prompt(
            [TextContentBlock(type="text", text=request)], session_id=session.session_id
        )
        assert result.stop_reason == "end_turn"

    assert [prompt for prompt, _ in seen] == requests
    for _, instructions in seen:
        assert "requested files, including regression tests" in instructions
        assert "latest request" in instructions
        assert "copy measured values" in instructions
        assert "clean up freely" not in instructions
