"""Token accounting per turn, from the provider's own usage numbers (exact, not estimated).

A LangChain callback sums `usage_metadata` over every chat-model call inside one turn. It works with tracing off, so
development runs can report cost without Langfuse, and the same totals go on the span for the submission run.
"""
from langchain_core.callbacks import BaseCallbackHandler


class UsageMeter(BaseCallbackHandler):
    def __init__(self):
        self.calls = self.input_tokens = self.output_tokens = 0

    def on_llm_end(self, response, **kwargs):
        for generations in response.generations:
            for gen in generations:
                usage = getattr(getattr(gen, "message", None), "usage_metadata", None) or {}
                self.calls += 1
                self.input_tokens += int(usage.get("input_tokens") or 0)
                self.output_tokens += int(usage.get("output_tokens") or 0)

    def totals(self) -> dict:
        return {"calls": self.calls, "input_tokens": self.input_tokens, "output_tokens": self.output_tokens}
