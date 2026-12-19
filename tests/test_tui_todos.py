"""Todo changes from an agent run must reach all three CLI surfaces."""

from collections.abc import AsyncIterator, Iterator

import pytest
from pydantic_ai.messages import ModelMessage
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, DeltaToolCalls, FunctionModel
from textual.widgets import Static

from apps.cli.app import DeepApp
from apps.cli.commands import dispatch_command
from apps.cli.screens.chat import ChatScreen
from apps.cli.widgets.status_bar import StatusBar
from apps.cli.widgets.todos_panel import TodosWidget
from pydantic_deep import DeepAgentDeps, create_deep_agent
from pydantic_deep.types import Todo


async def test_todo_tool_results_update_panel_status_and_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    steps: Iterator[DeltaToolCall | str] = iter(
        [
            DeltaToolCall(
                name="write_todos",
                json_args='{"todos":[{"id":"a","content":"Pack","active_form":"Packing"}]}',
            ),
            "planned",
            DeltaToolCall(
                name="update_todo_status", json_args='{"todo_id":"a","status":"completed"}'
            ),
            "packed",
            DeltaToolCall(name="remove_todo", json_args='{"todo_id":"a"}'),
            "removed",
        ]
    )

    async def stream(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str | DeltaToolCalls]:
        step = next(steps)
        yield step if isinstance(step, str) else {0: step}

    deps = DeepAgentDeps()
    agent = create_deep_agent(
        model=FunctionModel(stream_function=stream),
        include_memory=False,
        include_skills=False,
        include_subagents=False,
        cost_tracking=False,
        context_discovery=False,
    )
    app = DeepApp(agent=agent, deps=deps, model="test")
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        chat = app.screen
        assert isinstance(chat, ChatScreen)
        panel = chat.query_one(TodosWidget)
        bar = chat.query_one(StatusBar)
        notices: list[str] = []
        monkeypatch.setattr(app, "notify", lambda message, **kwargs: notices.append(message))

        for prompt, done, total in [("plan", 0, 1), ("finish", 1, 1), ("remove", 0, 0)]:
            chat._run_agent(prompt)
            assert app.agent_task is not None
            await app.agent_task
            await pilot.pause()
            assert len(deps.todos) == total
            assert panel.todos == deps.todos
            assert panel.display == bool(total)
            assert (bar.active_todos, bar.total_todos) == (done, total)
            await dispatch_command(app, "/todos")
            if total:
                assert chat.query_one("#activity-dock").display
                assert "Pack" in str(panel.query_one("#todos-list", Static).render())
                assert f"{done}/{total} todos" in str(
                    bar.query_one("#status-content", Static).content
                )
                assert notices[-1].startswith(f"{done}/{total} todos complete")
            else:
                assert notices[-1] == "No todos yet"


async def test_initial_todos_and_queued_changes_are_snapshots() -> None:
    todo = Todo(content="Check [bold]label[/bold]", status="pending", active_form="Checking")
    deps = DeepAgentDeps(todos=[todo])
    app = DeepApp(deps=deps, model="test")
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        chat = app.screen
        assert isinstance(chat, ChatScreen)
        panel = chat.query_one(TodosWidget)
        assert panel.todos == [todo]
        assert "[bold]label[/bold]" in str(panel.query_one("#todos-list", Static).render())
        todo.status = "completed"
        assert panel.todos[0].status == "pending"
        chat._post_todos(deps)
        chat._post_todos(DeepAgentDeps())
        await pilot.pause()
        assert chat.query_one(StatusBar).active_todos == 1
