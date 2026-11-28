"""Single LLM gateway: typed JSON completions with one repair attempt, token accounting.

The first backend is ollama for local models (ADR-0006); litellm for API models comes later
behind the same ``LLMClient`` protocol.
"""

from research_helper.llm.client import ChatMessage, LLMClient, LLMResult, OllamaClient
from research_helper.llm.prompts import PromptTemplate, load_prompt

__all__ = [
    "ChatMessage",
    "LLMClient",
    "LLMResult",
    "OllamaClient",
    "PromptTemplate",
    "load_prompt",
]
