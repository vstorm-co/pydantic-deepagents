"""Tests for context management integration in create_deep_agent."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

from pydantic_ai.models.test import TestModel
from pydantic_ai_summarization import ContextManagerCapability, LimitWarnerCapability

from pydantic_deep import DeepAgentDeps, create_deep_agent

TEST_MODEL = TestModel()


def _minimal_agent(**kwargs: Any) -> Any:
    """Create agent with minimal toolsets for fast tests."""
    defaults = {
        "model": TEST_MODEL,
        "include_subagents": False,
        "include_skills": False,
        "cost_tracking": False,
    }
    defaults.update(kwargs)
    return create_deep_agent(**defaults)  # type: ignore[call-overload]


class TestContextManagerIntegration:
    """Tests for context_manager parameter in create_deep_agent."""

    def test_default_has_context_manager(self):
        """Default agent has ContextManagerCapability."""
        agent = _minimal_agent()
        # Context middleware is exposed on agent
        assert hasattr(agent, "_context_middleware")
        assert agent._context_middleware is not None

    def test_context_manager_disabled(self):
        """context_manager=False excludes context capability."""
        agent = _minimal_agent(context_manager=False)
        assert agent._context_middleware is None

    def test_custom_max_tokens(self):
        """context_manager_max_tokens is passed through."""
        agent = _minimal_agent(context_manager_max_tokens=128_000)
        cm = agent._context_middleware
        assert isinstance(cm, ContextManagerCapability)
        assert cm._resolved_max_tokens == 128_000

    def test_on_context_update_callback(self):
        """on_context_update callback is wired."""
        callback = MagicMock()
        agent = _minimal_agent(on_context_update=callback)
        cm = agent._context_middleware
        assert isinstance(cm, ContextManagerCapability)
        assert cm.on_usage_update is callback

    def test_no_callback_by_default(self):
        """No usage callback is set by default."""
        agent = _minimal_agent()
        cm = agent._context_middleware
        assert isinstance(cm, ContextManagerCapability)
        assert cm.on_usage_update is None

    def test_disabled_has_no_context_middleware(self):
        """Agent with context_manager=False has None context_middleware."""
        agent = _minimal_agent(context_manager=False)
        assert agent._context_middleware is None

    def test_on_before_compress_forwarded(self):
        """on_before_compress callback is wired to ContextManagerCapability."""
        callback = MagicMock()
        agent = _minimal_agent(on_before_compress=callback)
        cm = agent._context_middleware
        assert isinstance(cm, ContextManagerCapability)
        assert cm.on_before_compress is callback

    def test_on_after_compress_forwarded(self):
        """on_after_compress callback is wired to ContextManagerCapability."""
        callback = MagicMock()
        agent = _minimal_agent(on_after_compress=callback)
        cm = agent._context_middleware
        assert isinstance(cm, ContextManagerCapability)
        assert cm.on_after_compress is callback


class TestLimitWarnerIntegration:
    """Tests for LimitWarnerCapability auto-registration in create_deep_agent."""

    def _find_limit_warner(self, agent: Any) -> LimitWarnerCapability | None:
        """Find the LimitWarnerCapability in agent capabilities."""
        root = getattr(agent, "_root_capability", None)
        if root is None:
            return None
        for cap in getattr(root, "capabilities", []):
            if isinstance(cap, LimitWarnerCapability):
                return cap
        return None

    def test_default_has_limit_warner(self):
        """Default agent includes LimitWarnerCapability."""
        agent = _minimal_agent()
        lw = self._find_limit_warner(agent)
        assert lw is not None

    def test_limit_warner_uses_context_manager_max_tokens(self):
        """LimitWarner max_context_tokens matches ContextManager resolved tokens."""
        agent = _minimal_agent(context_manager_max_tokens=128_000)
        lw = self._find_limit_warner(agent)
        assert lw is not None
        assert lw.max_context_tokens == 128_000

    def test_limit_warner_default_max_tokens(self):
        """LimitWarner uses default 200K when no max_tokens specified."""
        agent = _minimal_agent()
        lw = self._find_limit_warner(agent)
        assert lw is not None
        assert lw.max_context_tokens == 200_000

    def test_limit_warner_warning_threshold(self):
        """LimitWarner warns at 70% by default."""
        agent = _minimal_agent()
        lw = self._find_limit_warner(agent)
        assert lw is not None
        assert lw.warning_threshold == 0.7

    def test_limit_warner_disabled_when_context_manager_off(self):
        """No LimitWarner when context_manager=False."""
        agent = _minimal_agent(context_manager=False)
        lw = self._find_limit_warner(agent)
        assert lw is None


class TestCrossProviderCompression:
    async def test_history_from_one_provider_compresses_with_another(self) -> None:
        """History from one provider is summarized by another, and the run goes on with a third.

        The summarizer gets a plain-text transcript, so a provider's thinking
        signature never reaches a different provider.
        """
        from pydantic_ai.messages import (
            ModelMessage,
            ModelRequest,
            ModelResponse,
            TextPart,
            ThinkingPart,
            UserPromptPart,
        )
        from pydantic_ai.models.function import AgentInfo, FunctionModel

        history: list[ModelMessage] = []
        for turn in range(6):
            history.append(ModelRequest(parts=[UserPromptPart(content=f"question {turn} " * 40)]))
            history.append(
                ModelResponse(
                    parts=[
                        ThinkingPart(
                            content="private reasoning",
                            signature="anthropic-signature",
                            provider_name="anthropic",
                        ),
                        TextPart(content=f"answer {turn} " * 40),
                    ],
                    provider_name="anthropic",
                )
            )

        summarizer_prompts: list[str] = []

        def summarize(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            summarizer_prompts.append(str(messages))
            return ModelResponse(parts=[TextPart(content="SUMMARY OF EARLIER TURNS")])

        seen_by_main: list[str] = []

        def answer(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            seen_by_main.append(str(messages))
            return ModelResponse(parts=[TextPart(content="done")])

        agent = _minimal_agent(
            model=FunctionModel(answer, model_name="main-provider"),
            summarization_model=FunctionModel(summarize, model_name="other-provider"),
            context_manager_max_tokens=400,
            include_todo=False,
            include_plan=False,
            include_teams=False,
            include_monitoring=False,
            include_memory=False,
            web_search=False,
            web_fetch=False,
            context_discovery=False,
        )

        result = await agent.run("go on", deps=DeepAgentDeps(), message_history=history)

        assert result.output == "done"
        assert len(summarizer_prompts) == 1
        assert "answer 0" in summarizer_prompts[0]
        assert "anthropic-signature" not in summarizer_prompts[0]
        assert "private reasoning" not in summarizer_prompts[0]
        assert "SUMMARY OF EARLIER TURNS" in seen_by_main[-1]
