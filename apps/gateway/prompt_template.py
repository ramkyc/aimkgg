"""
prompt_template.py
──────────────────
Assembles the final augmented prompt payload for each supported model API style.
Reads model routing config from config/models.yaml to determine API style.
"""

from __future__ import annotations

import logging
from pathlib import Path

import yaml

from schemas.prompts import (
    AugmentedPrompt,
    PromptTemplate,
    OllamaChatPayload,
    OllamaMessage,
    OpenAIChatPayload,
    OpenAIMessage,
)

logger = logging.getLogger(__name__)

_MODELS_CONFIG_PATH = Path(__file__).parents[2] / "config" / "models.yaml"

_template = PromptTemplate()


def _load_models_config() -> dict:
    with open(_MODELS_CONFIG_PATH) as f:
        return yaml.safe_load(f)


def resolve_endpoint(target_model: str) -> tuple[str, str]:
    """
    Returns (endpoint_key, base_url) for the given model name.
    Falls back to Ollama if no prefix rule matches.
    """
    cfg = _load_models_config()
    rules = cfg.get("routing_rules", [])
    endpoints = cfg.get("endpoints", {})

    for rule in rules:
        if "prefix" in rule and target_model.startswith(rule["prefix"]):
            ep_key = rule["endpoint"]
            return ep_key, endpoints.get(ep_key, {}).get("base_url", "")
        if "default" in rule:
            ep_key = rule["default"]
            return ep_key, endpoints.get(ep_key, {}).get("base_url", "")

    # Hard fallback
    return "ollama", endpoints.get("ollama", {}).get("base_url", "http://localhost:11434")


def build_augmented_prompt(
    user_prompt: str,
    memory_block: str,
    target_model: str = "llama3.2:latest",
) -> AugmentedPrompt:
    """
    Assemble the AugmentedPrompt struct from the user prompt and retrieved memory block.
    """
    system = _template.render(memory_block)
    return AugmentedPrompt(
        system_prompt=system,
        user_prompt=user_prompt,
        memory_block=memory_block,
        context_token_estimate=len(memory_block) // 4,
    )


def to_ollama_payload(augmented: AugmentedPrompt, model: str) -> OllamaChatPayload:
    return OllamaChatPayload(
        model=model,
        messages=[
            OllamaMessage(role="system", content=augmented.system_prompt),
            OllamaMessage(role="user", content=augmented.user_prompt),
        ],
        stream=False,
    )


def to_openai_payload(augmented: AugmentedPrompt, model: str) -> OpenAIChatPayload:
    return OpenAIChatPayload(
        model=model,
        messages=[
            OpenAIMessage(role="system", content=augmented.system_prompt),
            OpenAIMessage(role="user", content=augmented.user_prompt),
        ],
        stream=False,
    )
