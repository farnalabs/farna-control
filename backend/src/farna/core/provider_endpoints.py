"""Shared default provider endpoint URLs.

Single source of truth for provider API base URLs used by the model backends,
the model backend hub and the egress broker proxy. Keeping the URLs here stops
the broker's mediated-upstream map and the backend adapters from drifting.
"""

from __future__ import annotations

AI21_BASE_URL = "https://api.ai21.com/studio/v1"
ANTHROPIC_BASE_URL = "https://api.anthropic.com"
DEEPSEEK_BASE_URL = "https://api.deepseek.com/v1"
FIREWORKS_BASE_URL = "https://api.fireworks.ai/inference/v1"
GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
GROK_BASE_URL = "https://api.x.ai/v1"
GROQ_BASE_URL = "https://api.groq.com/openai/v1"
MISTRAL_BASE_URL = "https://api.mistral.ai/v1"
OPENAI_BASE_URL = "https://api.openai.com/v1"
OPENCODE_BASE_URL = "https://opencode.ai/zen/go/v1"
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
PERPLEXITY_BASE_URL = "https://api.perplexity.ai"
QWEN_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
TOGETHER_BASE_URL = "https://api.together.xyz/v1"

#: Provider id -> default API base URL, keyed the way model backends name
#: providers. ``xai`` is the OpenCode/broker alias for the ``grok`` backend.
PROVIDER_BASE_URLS: dict[str, str] = {
    "ai21": AI21_BASE_URL,
    "anthropic": ANTHROPIC_BASE_URL,
    "deepseek": DEEPSEEK_BASE_URL,
    "fireworks": FIREWORKS_BASE_URL,
    "gemini": GEMINI_BASE_URL,
    "grok": GROK_BASE_URL,
    "groq": GROQ_BASE_URL,
    "mistral": MISTRAL_BASE_URL,
    "openai": OPENAI_BASE_URL,
    "opencode": OPENCODE_BASE_URL,
    "openrouter": OPENROUTER_BASE_URL,
    "perplexity": PERPLEXITY_BASE_URL,
    "qwen": QWEN_BASE_URL,
    "togetherai": TOGETHER_BASE_URL,
    "xai": GROK_BASE_URL,
}
