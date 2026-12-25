"""Which LLM is used, what it costs, and a scripted stand-in for tests."""

import json
from collections.abc import Callable
from dataclasses import dataclass

from agno.metrics import MessageMetrics
from agno.models.base import Model
from agno.models.google import Gemini
from agno.models.response import ModelResponse

MODEL_ID = "gemini-3.5-flash-lite"
# Both run at Groq, and only in the evals. The judge has another maker than the models it scores.
SECOND_MODEL_ID = "openai/gpt-oss-120b"
JUDGE_MODEL_ID = "qwen/qwen3.8-27b"
# Thinking included. The longest reply in 987 real calls had 242 tokens.
MAX_REPLY_TOKENS = 2048

# USD per million tokens (input, output), checked 23 December 2026. On the free tier nothing is
# charged, so the recorded cost is what a run would cost. Groq's prices: 24 December 2026.
PRICES = {
    MODEL_ID: (0.30, 2.50),
    SECOND_MODEL_ID: (0.33, 0.71),
    JUDGE_MODEL_ID: (0.80, 4.00),
    "scripted": (0.0, 0.0),
}


def build_model(api_key: str) -> Gemini:
    # Google's library would otherwise ask again by itself while a reply is unfinished, with no
    # maximum and out of sight of our guards.
    once = {"automatic_continuation": False}
    return Gemini(
        id=MODEL_ID,
        api_key=api_key,
        timeout=30,
        max_output_tokens=MAX_REPLY_TOKENS,
        generative_model_kwargs=once,
    )


def build_groq_model(model_id: str, api_key: str) -> Model:
    # Loaded here, because the website never uses it and would start more slowly.
    from agno.models.openai.like import OpenAILike

    return OpenAILike(
        id=model_id,
        name="Groq",
        api_key=api_key,
        base_url="https://api.groq.com/openai/v1",
        timeout=30,
        # The library would otherwise ask twice more by itself, out of sight of our guards.
        max_retries=0,
        max_tokens=MAX_REPLY_TOKENS,
    )


def tokens_out(model_id: str, usage: MessageMetrics) -> int:
    if model_id in (SECOND_MODEL_ID, JUDGE_MODEL_ID):
        return usage.output_tokens  # Groq has already added the thinking tokens.
    # Gemini reports thinking tokens separately, and charges them as output.
    return usage.output_tokens + usage.reasoning_tokens


def cost_of(model_id: str, usage: MessageMetrics) -> float:
    price_in, price_out = PRICES[model_id]
    return (usage.input_tokens * price_in + tokens_out(model_id, usage) * price_out) / 1_000_000


def highest_cost(model_id: str, characters: int) -> float:
    """For a call that may be charged, but whose token counts never arrived.

    Counts every character as a token, which is about four times too many for English.
    """
    return cost_of(
        model_id, MessageMetrics(input_tokens=characters, output_tokens=MAX_REPLY_TOKENS)
    )


@dataclass
class ScriptedModel(Model):
    """A class because Agno requires one. Follows a script, and calls no real LLM."""

    id: str = "scripted"
    script: Callable[[int], str | list[tuple[str, dict]]] = lambda turn: ""
    turn: int = 0

    def invoke(self, *args, **kwargs) -> ModelResponse:
        self.turn += 1
        reply = self.script(self.turn)
        response = ModelResponse(role="assistant")
        response.response_usage = MessageMetrics(
            input_tokens=100, output_tokens=10, reasoning_tokens=5, total_tokens=110
        )
        if isinstance(reply, str):
            response.content = reply
        else:
            response.tool_calls = [
                {
                    "id": f"call_{self.turn}_{i}",
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(arguments)},
                }
                for i, (name, arguments) in enumerate(reply)
            ]
        return response

    async def ainvoke(self, *args, **kwargs):
        raise NotImplementedError

    def invoke_stream(self, *args, **kwargs):
        raise NotImplementedError

    def ainvoke_stream(self, *args, **kwargs):
        raise NotImplementedError

    def _parse_provider_response(self, response, **kwargs):
        return response

    def _parse_provider_response_delta(self, response):
        return response


def scripted_model(script: Callable[[int], str | list[tuple[str, dict]]]) -> ScriptedModel:
    """The script gets the turn number and returns text, or a list of (tool name, arguments)."""
    return ScriptedModel(script=script)
