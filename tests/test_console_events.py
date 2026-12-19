"""Integration of deep agent console tools with Harness file observations."""

import json
from collections.abc import AsyncIterator

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, DeltaToolCalls, FunctionModel
from pydantic_ai.workspaces import WorkspaceRef
from pydantic_ai_backends import StateBackend, StateWorkspace
from pydantic_ai_harness.report_stale_files import ReportStaleFiles, StaleFilesPart

from pydantic_deep import DeepAgentDeps, create_deep_agent
from pydantic_deep.features.hooks import Hook, HookEvent, HookInput, HookResult


@pytest.mark.parametrize("operation", ["read_file", "write_file"])
@pytest.mark.parametrize("changed", [True, False])
async def test_console_tracks_changes_before_the_next_request(
    operation: str, changed: bool
) -> None:
    state = StateBackend()
    state.write_bytes("/notes.md", b"original")
    args = {"path": "notes.md"}
    if operation == "write_file":
        args["content"] = "new text"

    async def respond(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str | DeltaToolCalls]:
        turn = sum(isinstance(m, ModelResponse) for m in messages)
        if turn == 0:
            yield {0: DeltaToolCall(name=operation, json_args=json.dumps(args))}
        elif turn == 1:
            if changed:
                state.write_bytes("/notes.md", b"changed outside the agent")
            yield {0: DeltaToolCall(name="ls", json_args='{"path": "/"}')}
        else:
            yield "done"

    completed: list[str] = []

    async def record(hook_input: HookInput) -> HookResult:
        completed.append(hook_input.tool_name)
        return HookResult()

    agent = create_deep_agent(
        hooks=[Hook(event=HookEvent.POST_TOOL_USE, handler=record)],
        model=FunctionModel(stream_function=respond),
        workspace=StateWorkspace(store={"session": state}),
        capabilities=[ReportStaleFiles()],
        include_skills=False,
        include_memory=False,
        include_subagents=False,
        context_discovery=False,
        cost_tracking=False,
        interrupt_on={},
    )
    result = await agent.run(
        "Check notes", deps=DeepAgentDeps(), workspace=WorkspaceRef(provider="state", id="session")
    )
    assert completed == [operation, "ls"]
    notices = [
        part.changed
        for message in result.all_messages()
        for part in message.parts
        if isinstance(part, StaleFilesPart)
    ]
    assert notices == ([("notes.md",)] if changed else [])
