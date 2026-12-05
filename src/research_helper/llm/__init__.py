"""Single LLM gateway: typed JSON completions with one repair attempt, token accounting.

The MVP uses native Ollama for local models and can fall back to OpenRouter behind the
same ``LLMClient`` protocol.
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
