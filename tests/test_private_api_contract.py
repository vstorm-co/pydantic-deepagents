"""Contracts for the private APIs pydantic-deep still imports, and a guard against new ones.

Two private APIs remain, each without a public equivalent:

- `pydantic_ai._function_schema`: `SkillResource` and `SkillScript` expose a
  `FunctionSchema` field and build it with `function_schema(...)`.
- `subagents_pydantic_ai.toolset._compile_subagent`: the team toolset compiles
  each member the same way `SubAgentToolset` compiles a subagent.

The tests pin exactly the behavior pydantic-deep relies on, so an upstream
change fails here rather than in a skill or team at run time.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import pytest
from pydantic_ai import Agent, RunContext
from pydantic_ai._function_schema import FunctionSchema, function_schema
from pydantic_ai.models.test import TestModel
from pydantic_ai.tools import GenerateToolJsonSchema
from subagents_pydantic_ai import CompiledSubAgent, SubAgentConfig
from subagents_pydantic_ai.toolset import _compile_subagent

from tests.workspaces import run_context

ROOT = Path(__file__).resolve().parent.parent
SCANNED_DIRS = ("pydantic_deep", "apps", "tests", "examples")
GUARDED_PACKAGES = frozenset(
    {
        "pydantic_ai",
        "pydantic_graph",
        "pydantic_ai_harness",
        "pydantic_ai_backends",
        "pydantic_ai_todo",
        "pydantic_ai_shields",
        "pydantic_ai_summarization",
        "subagents_pydantic_ai",
    }
)
ALLOWED_PRIVATE_IMPORTS = frozenset(
    {
        ("pydantic_deep/features/skills/types.py", "pydantic_ai._function_schema"),
        (
            "pydantic_deep/features/teams/toolset.py",
            "subagents_pydantic_ai.toolset._compile_subagent",
        ),
        ("tests/test_private_api_contract.py", "pydantic_ai._function_schema.FunctionSchema"),
        ("tests/test_private_api_contract.py", "pydantic_ai._function_schema.function_schema"),
        (
            "tests/test_private_api_contract.py",
            "subagents_pydantic_ai.toolset._compile_subagent",
        ),
    }
)


def _private_imports(path: Path) -> list[str]:
    """Dotted names imported from a guarded package through a `_`-prefixed segment."""
    names: list[str] = []
    for node in ast.walk(ast.parse(path.read_text(), str(path))):
        if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            if node.module.split(".")[0] in GUARDED_PACKAGES:
                names.extend(f"{node.module}.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Import):
            names.extend(
                alias.name for alias in node.names if alias.name.split(".")[0] in GUARDED_PACKAGES
            )
    return [n for n in names if any(part.startswith("_") for part in n.split(".")[1:])]


def test_no_new_private_imports() -> None:
    found = {
        (path.relative_to(ROOT).as_posix(), name)
        for directory in SCANNED_DIRS
        for path in (ROOT / directory).rglob("*.py")
        for name in _private_imports(path)
    }

    assert found - ALLOWED_PRIVATE_IMPORTS == set()


def test_private_import_scan_sees_both_import_forms(tmp_path: Path) -> None:
    source = tmp_path / "module.py"
    source.write_text(
        "import pydantic_ai._utils\n"
        "from pydantic_ai import _griffe\n"
        "from pydantic_ai.models import Model\n"
        "from .local import _helper\n"
        "import json\n"
    )

    assert sorted(_private_imports(source)) == ["pydantic_ai._griffe", "pydantic_ai._utils"]


class TestFunctionSchemaContract:
    """What `SkillResource` / `SkillScript` use from `pydantic_ai._function_schema`."""

    @staticmethod
    def _schema(func: Any) -> FunctionSchema:
        return function_schema(
            func,
            schema_generator=GenerateToolJsonSchema,
            takes_ctx=None,
            docstring_format="auto",
            require_parameter_descriptions=False,
        )

    async def test_context_function(self) -> None:
        async def lookup(ctx: RunContext[str], key: str, limit: int = 3) -> str:
            """Look a key up.

            Args:
                key: The key to look up.
                limit: How many results to return.
            """
            return f"{ctx.deps}:{key}:{limit}"

        schema = self._schema(lookup)

        assert schema.takes_ctx is True
        assert schema.description == "Look a key up."
        assert schema.json_schema["properties"]["key"]["description"] == "The key to look up."
        assert schema.json_schema["required"] == ["key"]
        assert await schema.call({"key": "a"}, run_context(deps="d")) == "d:a:3"

    async def test_plain_sync_function(self) -> None:
        def shout(text: str) -> str:
            return text.upper()

        schema = self._schema(shout)

        assert schema.takes_ctx is False
        assert schema.description is None
        assert await schema.call({"text": "hi"}, run_context()) == "HI"


class TestCompileSubagentContract:
    """What the team toolset uses from `subagents_pydantic_ai.toolset._compile_subagent`."""

    def test_factory_builds_the_agent(self) -> None:
        built: Agent[Any, str] = Agent(TestModel())
        seen: list[SubAgentConfig] = []

        def factory(config: SubAgentConfig) -> Agent[Any, str]:
            seen.append(config)
            return built

        config = SubAgentConfig(
            name="researcher",
            description="Finds things",
            instructions="Research.",
            agent_factory=factory,
        )

        compiled = _compile_subagent(config, None)

        assert isinstance(compiled, CompiledSubAgent)
        assert compiled.agent is built
        assert seen == [config]

    def test_default_model_builds_an_agent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("subagents_pydantic_ai.toolset.Agent", Agent)
        model = TestModel()
        config = SubAgentConfig(name="writer", description="Writes", instructions="Write.")

        compiled = _compile_subagent(config, model)

        assert compiled.name == "writer"
        assert isinstance(compiled.agent, Agent)
        assert compiled.agent.model is model
