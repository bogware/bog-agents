"""A turn that ends on an empty assistant message is asked for its answer."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from langchain.agents import create_agent
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from bog_agents.middleware.stop_gate import (
    EMPTY_REPLY_NUDGES,
    STOP_GATE_MESSAGE_SOURCE,
    StopContext,
    StopGateMiddleware,
    empty_reply_stop_check,
)

if TYPE_CHECKING:
    from langchain_core.messages import AnyMessage


class TestEmptyReply:
    def test_an_empty_final_message_is_refused(self) -> None:
        decision = empty_reply_stop_check(StopContext(messages=[HumanMessage("do it"), AIMessage("")], continuation=0))

        assert decision is not None
        assert decision.block is True
        assert "empty" in decision.reason

    @pytest.mark.parametrize("content", ["   \n", [], [{"type": "text", "text": "  "}], [{"type": "thinking", "thinking": "the answer is 4"}]])
    def test_whitespace_and_reasoning_alone_count_as_empty(self, content: object) -> None:
        decision = empty_reply_stop_check(StopContext(messages=[AIMessage(content=content)], continuation=0))  # type: ignore[arg-type]

        assert decision is not None
        assert decision.block is True

    @pytest.mark.parametrize(
        "content", ["Done: 4.", [{"type": "text", "text": "Done."}], [{"type": "thinking", "thinking": "x"}, {"type": "text", "text": "4"}]]
    )
    def test_a_reply_with_text_ends_the_turn(self, content: object) -> None:
        assert empty_reply_stop_check(StopContext(messages=[AIMessage(content=content)], continuation=0)) is None  # type: ignore[arg-type]

    def test_a_message_that_calls_a_tool_is_not_a_reply(self) -> None:
        message = AIMessage(content="", tool_calls=[{"name": "ls", "args": {}, "id": "c1"}])

        assert empty_reply_stop_check(StopContext(messages=[message], continuation=0)) is None

    def test_only_an_assistant_message_is_judged(self) -> None:
        assert empty_reply_stop_check(StopContext(messages=[ToolMessage(content="", tool_call_id="c1")], continuation=0)) is None
        assert empty_reply_stop_check(StopContext(messages=[], continuation=0)) is None

    def test_it_stops_asking_after_two_nudges(self) -> None:
        context = StopContext(messages=[AIMessage("")], continuation=EMPTY_REPLY_NUDGES)

        assert empty_reply_stop_check(context) is None

    def test_the_gate_loops_the_model_with_the_reason(self) -> None:
        gate = StopGateMiddleware([empty_reply_stop_check])

        update = gate.after_agent({"messages": [HumanMessage("do it"), AIMessage("")]}, None)  # type: ignore[arg-type]

        assert update is not None
        assert update["jump_to"] == "model"
        assert "received no answer" in update["messages"][0].content
        assert gate.after_agent({"messages": [AIMessage("The answer is 4.")]}, None) is None  # type: ignore[arg-type]

    @staticmethod
    def _run(replies: list[str]) -> list[AnyMessage]:
        """Run one turn of a real agent graph whose model gives `replies` in order."""
        model = GenericFakeChatModel(messages=iter([AIMessage(content=reply) for reply in replies]))
        agent = create_agent(model, tools=[], middleware=[StopGateMiddleware([empty_reply_stop_check])])
        return agent.invoke({"messages": [HumanMessage("What is 2 + 2?")]})["messages"]

    def test_a_real_turn_ends_on_the_answer_given_after_the_nudge(self) -> None:
        messages = self._run(["", "The answer is 4."])

        assert [m.type for m in messages] == ["human", "ai", "human", "ai"]
        assert messages[2].name == STOP_GATE_MESSAGE_SOURCE
        assert messages[-1].content == "The answer is 4."

    def test_a_real_turn_with_an_answer_is_not_touched(self) -> None:
        messages = self._run(["The answer is 4."])

        assert [m.type for m in messages] == ["human", "ai"]

    def test_a_model_that_stays_silent_still_ends_the_turn(self) -> None:
        messages = self._run([""] * (EMPTY_REPLY_NUDGES + 1))

        assert [m.type for m in messages] == ["human"] + ["ai", "human"] * EMPTY_REPLY_NUDGES + ["ai"]
