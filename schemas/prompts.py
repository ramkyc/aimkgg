"""
Pydantic v2 models for prompt assembly — the augmented system prompt
sent to the target model after memory injection.
"""

from __future__ import annotations

from pydantic import BaseModel, Field


MEMORY_BLOCK_OPEN = "[MEMORY CONTEXT]"
MEMORY_BLOCK_CLOSE = "[END MEMORY CONTEXT]"


class AugmentedPrompt(BaseModel):
    """
    The fully assembled prompt that gets forwarded to the target model.
    Separating system and user parts lets callers adapt to different API styles
    (Ollama /api/chat, OpenAI messages[], Anthropic messages[]).
    """
    system_prompt: str
    user_prompt: str
    memory_block: str           # the raw injected context block, for logging/debug
    context_token_estimate: int = 0


class PromptTemplate(BaseModel):
    """
    Configurable template for the injected system prompt.
    The {memory_block} placeholder is replaced at assembly time.
    """
    preamble: str = Field(
        default=(
            "You are a personal AI assistant with access to a persistent memory system. "
            "The memory block below contains facts, decisions, and context retrieved from "
            "previous conversations. Always prioritise this retrieved context over general "
            "assumptions. If the context contradicts your training knowledge, defer to the context."
        )
    )
    memory_section_header: str = "{memory_block}"
    postamble: str = Field(
        default=(
            "Answer the user's question using the context above where relevant. "
            "If the context is not relevant to the question, answer from your general knowledge."
        )
    )

    def render(self, memory_block: str) -> str:
        """Return the full system prompt string with memory injected."""
        parts = [self.preamble, "", memory_block, "", self.postamble]
        return "\n".join(parts)


class OllamaMessage(BaseModel):
    role: str       # "system" | "user" | "assistant"
    content: str


class OllamaChatPayload(BaseModel):
    """Payload shape for Ollama /api/chat endpoint."""
    model: str
    messages: list[OllamaMessage]
    stream: bool = False
    options: dict = Field(default_factory=dict)


class OpenAIMessage(BaseModel):
    role: str
    content: str


class OpenAIChatPayload(BaseModel):
    """Payload shape for OpenAI-compatible /v1/chat/completions."""
    model: str
    messages: list[OpenAIMessage]
    stream: bool = False
    temperature: float | None = None
    max_tokens: int | None = None
