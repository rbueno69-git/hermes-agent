"""A ``pre_llm_call`` plugin veto ends the cron turn without any model call. The job did no work,
so it must be recorded as failed (with the veto text), not delivered as an "ok" reply."""

import pytest

from agent.turn_context import PRE_LLM_BLOCK_EXIT_REASON
from agent.turn_explainers import TurnExplainersMixin
from cron.scheduler import _final_response_from_result


class _AIAgent:
    _format_turn_completion_explanation = staticmethod(TurnExplainersMixin._format_turn_completion_explanation)


def test_plugin_veto_raises_with_the_veto_text():
    veto = 'Skill Workshop: the skill "devops/x" was not sent to the agent.'
    result = {"final_response": veto, "failed": False, "completed": True,
              "turn_exit_reason": PRE_LLM_BLOCK_EXIT_REASON, "messages": [], "api_calls": 0}
    with pytest.raises(RuntimeError, match="was not sent to the agent"):
        _final_response_from_result(result, "job1", "Weekly audit", _AIAgent)


def test_plugin_veto_without_text_still_fails():
    result = {"final_response": "", "failed": False, "completed": True,
              "turn_exit_reason": PRE_LLM_BLOCK_EXIT_REASON, "messages": [], "api_calls": 0}
    with pytest.raises(RuntimeError, match="pre_llm_call"):
        _final_response_from_result(result, "job1", "Weekly audit", _AIAgent)


def test_ordinary_turn_is_still_delivered():
    result = {"final_response": "done", "failed": False, "completed": True,
              "turn_exit_reason": "text_response(finish_reason=stop)", "messages": [], "api_calls": 1}
    assert _final_response_from_result(result, "job1", "Weekly audit", _AIAgent) == "done"
