from dataclasses import dataclass
from datetime import datetime, timezone
import logging
import os
import re
import time
from typing import Any

import requests
from pydantic import BaseModel
from backend.infrastructure.database.database import MongoDB

logger = logging.getLogger("uvicorn.error")

DEFAULT_COMPACT_RESERVE_RATIO = 0.25  # 25% reserved headroom (within 20%-30% band)
MIN_COMPACT_RESERVE_RATIO = 0.20
MAX_COMPACT_RESERVE_RATIO = 0.30
DEFAULT_CONTEXT_WINDOW_FALLBACK = 32_768
_CONTEXT_CACHE_TTL_SECONDS = 900  # 15 minutes for live provider probes
_OPENROUTER_MODELS_CACHE_TTL_SECONDS = 3600  # 60 minutes

_live_context_cache: dict[tuple[str, str], tuple[float, int, str]] = {}
_openrouter_catalog_cache: tuple[float, dict[str, int]] = (0.0, {})
_last_resolved_slot_models: dict[str, tuple[str, str]] = {}


def invalidate_context_window_cache(provider: str | None = None, model: str | None = None) -> None:
    """Invalidate cached context window probes (for one provider/model or all)."""
    if provider is None and model is None:
        _live_context_cache.clear()
        return
    clean_prov = str(provider or "").strip().lower()
    clean_mod = str(model or "").strip().lower()
    if clean_prov and clean_mod:
        _live_context_cache.pop((clean_prov, clean_mod), None)
        return
    for key in list(_live_context_cache.keys()):
        if (clean_prov and key[0] == clean_prov) or (clean_mod and key[1] == clean_mod):
            _live_context_cache.pop(key, None)


@dataclass(frozen=True)
class ContextWindowBudget:
    """Resolved context window & automatic compaction thresholds for a provider/model."""

    provider: str
    model: str
    context_window: int
    reserve_ratio: float
    compact_trigger_tokens: int
    target_after_compact: int
    reserved_tokens: int
    source: str

    @property
    def assistant_context_max_tokens(self) -> int:
        return max(4_096, int(round(self.compact_trigger_tokens * 0.85)))

    @property
    def direct_chat_context_max_tokens(self) -> int:
        return max(2_048, int(round(self.compact_trigger_tokens * 0.65)))

    @property
    def summarize_source_max_tokens(self) -> int:
        return max(4_096, int(round(self.compact_trigger_tokens * 0.90)))

    @property
    def recommended_max_messages(self) -> int:
        return max(20, min(200, self.context_window // 1200))

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "model": self.model,
            "context_window": self.context_window,
            "reserve_ratio": self.reserve_ratio,
            "reserved_tokens": self.reserved_tokens,
            "compact_trigger_tokens": self.compact_trigger_tokens,
            "target_after_compact": self.target_after_compact,
            "assistant_context_max_tokens": self.assistant_context_max_tokens,
            "direct_chat_context_max_tokens": self.direct_chat_context_max_tokens,
            "summarize_source_max_tokens": self.summarize_source_max_tokens,
            "recommended_max_messages": self.recommended_max_messages,
            "source": self.source,
        }


# Ordered pattern registry (first match wins) for all 7 supported providers.
_MODEL_CONTEXT_REGISTRY: list[tuple[str, int]] = [
    # Google Gemini (1M - 2M)
    (r"gemini-1\.5-pro", 2_097_152),
    (r"gemini-(?:1\.5|2\.0|2\.5|3(?:\.\d+)?)", 1_048_576),
    # OpenAI (GPT-4.1 1M, GPT-5 400K, o1/o3/o4 200K, GPT-4o 128K, GPT-3.5 16K)
    (r"gpt-4\.1", 1_047_576),
    (r"gpt-5", 400_000),
    (r"(?:^|/)(?:o1|o3|o4)(?:-|$)", 200_000),
    (r"gpt-4o|gpt-4-turbo", 128_000),
    (r"gpt-4(?!o|\.)", 8_192),
    (r"gpt-3\.5", 16_385),
    # Anthropic Claude (1M beta/tag or standard 200K)
    (r"claude-.*1m", 1_000_000),
    (r"claude-(?:opus-4|sonnet-4|haiku-4|3-7|3\.7|3-5|3\.5|3-)", 200_000),
    (r"claude", 200_000),
    # MiniMax
    (r"minimax-text-01", 1_000_000),
    (r"minimax-m2", 204_800),
    (r"minimax", 204_800),
    # DeepSeek / Qwen / Gemma / Llama / Mistral / Nemotron / Kimi / GLM
    (r"kimi-k2|moonshot-v1-128k", 131_072),
    (r"qwen3|qwen2\.5|qwq", 131_072),
    (r"gemma4|gemma-4|gemma3|gemma-3", 131_072),
    (r"gemma2|gemma-2", 8_192),
    (r"llama-?3\.[123]|llama3\.[123]|llama-?4", 131_072),
    (r"llama-?3(?:-|:|$)", 8_192),
    (r"deepseek-(?:r1|v3|v4|chat|reasoner)", 131_072),
    (r"nodecode-cyber|nodecode", 131_072),
    (r"nemotron|mistral-large|mistral-small|devstral|codestral", 131_072),
    (r"mixtral|mistral", 32_768),
    (r"glm-4|glm4|phi-4|phi4", 131_072),
]

_PROVIDER_DEFAULT_WINDOWS: dict[str, int] = {
    "google": 1_048_576,
    "anthropic": 200_000,
    "openai": 128_000,
    "minimax": 204_800,
    "openrouter": 128_000,
    "nodecode": 131_072,
    "nvidia": 128_000,
    "ollama": 32_768,
}


def _clamp_reserve_ratio(reserve_ratio: float | None = None) -> float:
    raw = reserve_ratio
    if raw is None:
        env_raw = (os.getenv("REPLY_COMPACT_RESERVE_RATIO") or "").strip()
        if env_raw:
            try:
                raw = float(env_raw)
            except ValueError:
                raw = DEFAULT_COMPACT_RESERVE_RATIO
        else:
            raw = DEFAULT_COMPACT_RESERVE_RATIO
    return max(MIN_COMPACT_RESERVE_RATIO, min(MAX_COMPACT_RESERVE_RATIO, float(raw)))


def _probe_ollama_context_window(base_url: str, model: str, timeout: float = 3.0) -> int | None:
    clean_base = (base_url or "").strip().rstrip("/")
    clean_model = (model or "").strip()
    if not clean_base or not clean_model:
        return None
    try:
        resp = requests.post(
            f"{clean_base}/api/show",
            json={"name": clean_model},
            timeout=timeout,
        )
        if not resp.ok:
            return None
        data = resp.json() if resp.content else {}
        if not isinstance(data, dict):
            return None

        # Check explicit parameter override (`num_ctx`) first if set in Modelfile
        params_text = str(data.get("parameters") or "")
        m_ctx = re.search(r"\bnum_ctx\s+(\d+)\b", params_text)
        num_ctx_override = int(m_ctx.group(1)) if m_ctx else None

        # Check model_info["<arch>.context_length"]
        model_info = data.get("model_info")
        arch_ctx: int | None = None
        if isinstance(model_info, dict):
            for k, v in model_info.items():
                if str(k).endswith(".context_length") and isinstance(v, int) and v > 0:
                    arch_ctx = v
                    break

        if num_ctx_override and num_ctx_override > 0:
            return min(num_ctx_override, arch_ctx) if arch_ctx else num_ctx_override
        if arch_ctx and arch_ctx > 0:
            return arch_ctx
    except Exception as exc:
        logger.debug("Ollama /api/show context probe skipped for %s: %s", clean_model, exc)
    return None


def _probe_openrouter_context_window(model: str, timeout: float = 4.0) -> int | None:
    global _openrouter_catalog_cache
    clean_model = (model or "").strip()
    if not clean_model:
        return None

    now = time.monotonic()
    cached_at, catalog = _openrouter_catalog_cache
    if not catalog or (now - cached_at) > _OPENROUTER_MODELS_CACHE_TTL_SECONDS:
        try:
            resp = requests.get("https://openrouter.ai/api/v1/models", timeout=timeout)
            if resp.ok:
                payload = resp.json()
                items = payload.get("data") if isinstance(payload, dict) else []
                fresh: dict[str, int] = {}
                for item in items or []:
                    if not isinstance(item, dict):
                        continue
                    mid = str(item.get("id") or "").strip().lower()
                    ctx = item.get("context_length")
                    if mid and isinstance(ctx, int) and ctx > 0:
                        fresh[mid] = ctx
                if fresh:
                    _openrouter_catalog_cache = (now, fresh)
                    catalog = fresh
        except Exception as exc:
            logger.debug("OpenRouter model catalog probe skipped: %s", exc)

    return catalog.get(clean_model.lower())


def _probe_google_context_window(api_key: str, model: str, timeout: float = 3.5) -> int | None:
    clean_key = (api_key or "").strip()
    clean_model = (model or "").strip()
    if not clean_key or not clean_model:
        return None
    model_path = clean_model if clean_model.startswith("models/") else f"models/{clean_model}"
    try:
        resp = requests.get(
            f"https://generativelanguage.googleapis.com/v1beta/{model_path}",
            params={"key": clean_key},
            timeout=timeout,
        )
        if not resp.ok:
            return None
        data = resp.json()
        limit = data.get("inputTokenLimit") if isinstance(data, dict) else None
        if isinstance(limit, int) and limit > 0:
            return limit
    except Exception as exc:
        logger.debug("Google Gemini context probe skipped for %s: %s", clean_model, exc)
    return None


def resolve_model_context_window(
    provider: str,
    model: str,
    *,
    ollama_base_url: str = "",
    google_api_key: str = "",
    reserve_ratio: float | None = None,
    allow_live_probe: bool = True,
    force_refresh: bool = False,
    context_window_override: int | None = None,
) -> ContextWindowBudget:
    """Resolve full context window and 20-30% compaction reserve for any configured provider/model."""
    clean_provider = str(provider or "").strip().lower() or "default"
    clean_model = str(model or "").strip()
    ratio = _clamp_reserve_ratio(reserve_ratio)

    def _build(ctx_len: int, src: str) -> ContextWindowBudget:
        safe_ctx = max(4_096, int(ctx_len))
        reserved = max(1_024, int(round(safe_ctx * ratio)))
        trigger = max(2_048, safe_ctx - reserved)
        target = max(1_536, int(round(safe_ctx * 0.45)))
        return ContextWindowBudget(
            provider=clean_provider,
            model=clean_model or "default",
            context_window=safe_ctx,
            reserve_ratio=ratio,
            compact_trigger_tokens=trigger,
            target_after_compact=min(target, trigger - 512) if trigger > 2_048 else target,
            reserved_tokens=reserved,
            source=src,
        )

    if isinstance(context_window_override, int) and context_window_override >= 4_096:
        return _build(context_window_override, "override")

    env_override = (os.getenv("LLM_CONTEXT_WINDOW_OVERRIDE") or "").strip()
    if env_override.isdigit() and int(env_override) >= 4_096:
        return _build(int(env_override), "env:LLM_CONTEXT_WINDOW_OVERRIDE")

    cache_key = (clean_provider, clean_model.lower())
    now = time.monotonic()
    if force_refresh:
        _live_context_cache.pop(cache_key, None)
    cached = _live_context_cache.get(cache_key)
    if not force_refresh and cached and (now - cached[0]) < _CONTEXT_CACHE_TTL_SECONDS:
        return _build(cached[1], cached[2])

    # 1. Live provider probes (best accuracy for local Ollama, OpenRouter catalog, Google Gemini)
    if allow_live_probe and clean_model:
        probed_ctx: int | None = None
        probed_src = ""
        if clean_provider == "ollama" and ollama_base_url:
            probed_ctx = _probe_ollama_context_window(ollama_base_url, clean_model)
            probed_src = "live:ollama"
        elif clean_provider == "openrouter":
            probed_ctx = _probe_openrouter_context_window(clean_model)
            probed_src = "live:openrouter"
        elif clean_provider == "google" and google_api_key:
            probed_ctx = _probe_google_context_window(google_api_key, clean_model)
            probed_src = "live:google"

        if probed_ctx and probed_ctx >= 2_048:
            _live_context_cache[cache_key] = (now, probed_ctx, probed_src)
            return _build(probed_ctx, probed_src)

    # 2. Pattern registry matching model name (works across OpenRouter prefixes & all providers)
    lower_model = clean_model.lower()
    for pattern, ctx_len in _MODEL_CONTEXT_REGISTRY:
        if re.search(pattern, lower_model):
            _live_context_cache[cache_key] = (now, ctx_len, f"registry:{pattern}")
            return _build(ctx_len, f"registry:{pattern}")

    # 3. Provider-level default fallback
    fallback_ctx = _PROVIDER_DEFAULT_WINDOWS.get(clean_provider, DEFAULT_CONTEXT_WINDOW_FALLBACK)
    return _build(fallback_ctx, f"provider_default:{clean_provider}")


def estimate_text_tokens(text: str) -> int:
    """Fast deterministic token estimator (~3.6 chars/token conservative for ID+EN+JSON)."""
    if not text:
        return 0
    return max(1, int(len(text) / 3.6) + 1)


def estimate_messages_tokens(messages: list[Any], extra_text: str = "") -> int:
    """Estimate total tokens across a LangChain message list plus system/context overhead."""
    total = estimate_text_tokens(extra_text) if extra_text else 0
    for msg in messages or []:
        total += 6  # role + framing overhead
        content = getattr(msg, "content", msg)
        if isinstance(content, str):
            total += estimate_text_tokens(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, str):
                    total += estimate_text_tokens(part)
                elif isinstance(part, dict):
                    if part.get("type") == "image_url":
                        total += 768  # typical multimodal image tile cost
                    else:
                        total += estimate_text_tokens(str(part.get("text") or part))
        else:
            total += estimate_text_tokens(str(content or ""))
        tool_calls = getattr(msg, "tool_calls", None)
        if tool_calls:
            total += estimate_text_tokens(str(tool_calls))
    return total


DEFAULT_OLLAMA_EMBED_MODEL = (os.getenv("OLLAMA_EMBED_MODEL") or "embeddinggemma-2:latest").strip()
DEFAULT_OPENAI_EMBED_MODEL = (os.getenv("OPENAI_EMBED_MODEL") or "text-embedding-3-small").strip()
DEFAULT_NVIDIA_EMBED_MODEL = (os.getenv("NVIDIA_EMBED_MODEL") or "nvidia/nemotron-3.5-embed-1b").strip()


class OpenRouterConfig(BaseModel):
    config_name: str = "openrouter"  # MongoDB document identifier
    base_url: str = "https://openrouter.ai/api"
    api_key: str
    model: str
    
class OllamaConfig(BaseModel):
    config_name: str = "ollama"  # MongoDB document identifier
    base_url: str
    model: str
    embed_model: str = DEFAULT_OLLAMA_EMBED_MODEL

class NvidiaConfig(BaseModel):
    config_name: str = "nvidia"  # MongoDB document identifier
    api_key: str
    model: str
    embed_api_key: str = ""
    embed_model: str = DEFAULT_NVIDIA_EMBED_MODEL

class AnthropicConfig(BaseModel):
    config_name: str = "anthropic"  # MongoDB document identifier
    base_url: str
    api_key: str
    model: str
    auth_token: str = ""

class GoogleConfig(BaseModel):
    config_name: str = "google"  # MongoDB document identifier
    api_key: str
    img_model: str
    model: str

class MinimaxConfig(BaseModel):
    config_name: str = "minimax"  # MongoDB document identifier
    api_key: str
    group_id: str
    img_model: str
    model: str

class OpenAIConfig(BaseModel):
    config_name: str = "openai"  # MongoDB document identifier
    base_url: str = "https://api.openai.com/v1"
    api_key: str
    img_model: str
    img_quality: str = "medium"
    model: str
    embed_api_key: str = ""
    embed_model: str = DEFAULT_OPENAI_EMBED_MODEL

class NodeCodeConfig(BaseModel):
    config_name: str = "nodecode"
    base_url: str = "https://api.nodecode.ai"
    img_model: str = "nodecode-image-v1"
    img_quality: str = ""
    api_key: str
    model: str = "nodecode-cyber-v1"

class AgentProvidersAndModel(BaseModel):
    agent_provider: str
    agent_model: str

class AgentConfigModels(BaseModel):
    config_name: str = "agent_config"
    agent_model: AgentProvidersAndModel = AgentProvidersAndModel(agent_provider="default", agent_model="default")
    agent_code_model: AgentProvidersAndModel = AgentProvidersAndModel(agent_provider="default", agent_model="default")
    research_model: AgentProvidersAndModel = AgentProvidersAndModel(agent_provider="default", agent_model="default")
    reply_model: AgentProvidersAndModel = AgentProvidersAndModel(agent_provider="default", agent_model="default")
    embed_model: AgentProvidersAndModel = AgentProvidersAndModel(agent_provider="ollama", agent_model="default")

class AIModelConfigManager:
    def __init__(self):
        self.db = MongoDB()
        self.collection = self.db.get_collection(MongoDB.MONGO_MANAGER_BOT_CONFIG_COLLECTION)
    
    def get_openrouter_config(self) -> OpenRouterConfig:
        config = self.collection.find_one({"config_name": "openrouter"})
        default_base_url = (os.getenv("OPENROUTER_BASE_URL") or "https://openrouter.ai/api").strip()
        if config is None:
            config = OpenRouterConfig(
                config_name="openrouter",
                base_url=default_base_url,
                api_key='',
                model='openrouter/free'
            ).model_dump()
            self.collection.insert_one(config)
        elif "base_url" not in config:
            resolved_base_url = str(config.get("openrouter_base_url") or default_base_url).strip()
            self.collection.update_one(
                {"config_name": "openrouter"},
                {"$set": {"base_url": resolved_base_url}},
            )
            config["base_url"] = resolved_base_url
        return OpenRouterConfig(
            config_name=config.get("config_name", "openrouter"),
            base_url=str(config.get("base_url") if config.get("base_url") is not None else default_base_url).strip(),
            api_key=config.get("api_key", ""),
            model=config.get("model", "openrouter/free")
        )
    
    def get_nvidia_config(self) -> NvidiaConfig:
        config = self.collection.find_one({"config_name": "nvidia"})
        if config is None:
            config = NvidiaConfig(
                config_name="nvidia",
                api_key='',
                model='nvidia/llama3-70b',
                embed_api_key='',
                embed_model=DEFAULT_NVIDIA_EMBED_MODEL,
            ).model_dump()
            self.collection.insert_one(config)
        elif "embed_model" not in config:
            self.collection.update_one(
                {"config_name": "nvidia"},
                {"$set": {"embed_model": DEFAULT_NVIDIA_EMBED_MODEL, "embed_api_key": config.get("embed_api_key", "")}},
            )
            config["embed_model"] = DEFAULT_NVIDIA_EMBED_MODEL
        return NvidiaConfig(
            config_name=config.get("config_name", "nvidia"),
            api_key=config.get("api_key", ""),
            model=config.get("model", "nvidia/llama3-70b"),
            embed_api_key=str(config.get("embed_api_key") or "").strip(),
            embed_model=str(config.get("embed_model") or DEFAULT_NVIDIA_EMBED_MODEL).strip(),
        )

    def get_ollama_config(self) -> OllamaConfig:
        config = self.collection.find_one({"config_name": "ollama"})
        if config is None:
            config = OllamaConfig(
                config_name="ollama",
                base_url='http://localhost:11434',
                model='gemma4:31b-cloud',
                embed_model=DEFAULT_OLLAMA_EMBED_MODEL,
            ).model_dump()
            self.collection.insert_one(config)
        elif "embed_model" not in config:
            self.collection.update_one(
                {"config_name": "ollama"},
                {"$set": {"embed_model": DEFAULT_OLLAMA_EMBED_MODEL}},
            )
            config["embed_model"] = DEFAULT_OLLAMA_EMBED_MODEL
        # OLLAMA_BASE_URL env var (set by docker-compose) takes priority over the
        # persisted DB value, so the deployment owns the service address, not the DB.
        # Falls back to the stored/default value for local dev (Ollama on localhost).
        env_base_url = (os.getenv("OLLAMA_BASE_URL") or "").strip()

        return OllamaConfig(
            config_name=config.get("config_name", "ollama"),
            base_url=env_base_url or config.get("base_url", "http://localhost:11434"),
            model=config.get("model", "gemma4:31b-cloud"),
            embed_model=str(config.get("embed_model") or DEFAULT_OLLAMA_EMBED_MODEL).strip(),
        )
    
    def get_anthropic_config(self) -> AnthropicConfig:
        config = self.collection.find_one({"config_name": "anthropic"})
        if config is None:
            config = AnthropicConfig(
                config_name="anthropic",
                base_url='',
                api_key='',
                model='',
                auth_token='',
            ).model_dump()
            self.collection.insert_one(config)
            
        return AnthropicConfig(
            config_name=config.get("config_name", "anthropic"),
            base_url=config.get("base_url", ""),
            api_key=config.get("api_key", ""),
            model=config.get("model", ""),
            auth_token=config.get("auth_token", ""),
        )
    
    def get_google_config(self) -> GoogleConfig:
        config = self.collection.find_one({"config_name": "google"})
        if config is None:
            config = GoogleConfig(
                config_name="google",
                api_key='',
                img_model='gemini-2.5-flash',
                model='gemini-2.5-flash'
            ).model_dump()
            self.collection.insert_one(config)
        return GoogleConfig(
            config_name=config.get("config_name", "google"),
            api_key=config.get("api_key", ""),
            img_model=config.get("img_model", "gemini-2.5-flash"),
            model=config.get("model", "gemini-2.5-flash"),
        )
    
    def get_minimax_config(self) -> MinimaxConfig:
        config = self.collection.find_one({"config_name": "minimax"})
        if config is None:
            config = MinimaxConfig(
                config_name="minimax",
                api_key='',
                group_id='',
                img_model='image-01',
                model='MiniMax-M2.7'
            ).model_dump()
            self.collection.insert_one(config)
        return MinimaxConfig(
            config_name=config.get("config_name", "minimax"),
            api_key=config.get("api_key", ""),
            group_id=config.get("group_id", ""),
            img_model=config.get("img_model", "image-01"),
            model=config.get("model", "MiniMax-M2.7"),
        )
    
    def get_openai_config(self) -> OpenAIConfig:
        config = self.collection.find_one({"config_name": "openai"})
        default_base_url = (os.getenv("OPENAI_BASE_URL") or "https://api.openai.com/v1").strip()
        if config is None:
            config = OpenAIConfig(
                config_name="openai",
                base_url=default_base_url,
                api_key='',
                model='gpt-5',
                img_model='gpt-image-2-2026-04-21',
                img_quality='medium',
                embed_api_key='',
                embed_model=DEFAULT_OPENAI_EMBED_MODEL,
            ).model_dump()
            self.collection.insert_one(config)
        else:
            updates: dict[str, Any] = {}
            if "embed_model" not in config:
                updates["embed_model"] = DEFAULT_OPENAI_EMBED_MODEL
                updates["embed_api_key"] = config.get("embed_api_key", "")
                config["embed_model"] = DEFAULT_OPENAI_EMBED_MODEL
            if "base_url" not in config:
                updates["base_url"] = default_base_url
                config["base_url"] = default_base_url
            if updates:
                self.collection.update_one({"config_name": "openai"}, {"$set": updates})
        return OpenAIConfig(
            config_name=config.get("config_name", "openai"),
            base_url=str(config.get("base_url") if config.get("base_url") is not None else default_base_url).strip(),
            api_key=config.get("api_key", ""),
            model=config.get("model", "gpt-5"),
            img_model=config.get("img_model", "gpt-image-2-2026-04-21"),
            img_quality=config.get("img_quality", "medium"),
            embed_api_key=str(config.get("embed_api_key") or "").strip(),
            embed_model=str(config.get("embed_model") or DEFAULT_OPENAI_EMBED_MODEL).strip(),
        )
    
    def get_nodecode_config(self) -> NodeCodeConfig:
        config = self.collection.find_one({"config_name": "nodecode"})
        default_base_url = (os.getenv("NODECODE_BASE_URL") or "https://api.nodecode.ai").strip()
        if config is None:
            config = NodeCodeConfig(
                config_name="nodecode",
                base_url=default_base_url,
                api_key='',
                model='nodecode-cyber-v1',
                img_model='nodecode-image-v1',
                img_quality='medium'
            ).model_dump()
            self.collection.insert_one(config)
        elif "base_url" not in config:
            self.collection.update_one(
                {"config_name": "nodecode"},
                {"$set": {"base_url": default_base_url}},
            )
            config["base_url"] = default_base_url
        return NodeCodeConfig(
            config_name=config.get("config_name", "nodecode"),
            base_url=str(config.get("base_url") if config.get("base_url") is not None else default_base_url).strip(),
            api_key=config.get("api_key", ""),
            model=config.get("model", "nodecode-cyber-v1"),
            img_model=config.get("img_model", "nodecode-image-v1"),
            img_quality=config.get("img_quality", "medium")
        )

    def get_agent_model_config(self) -> AgentConfigModels:
        config = self.collection.find_one({"config_name": "agent_config"})
        default_embed = {"agent_provider": "ollama", "agent_model": "default"}
        if config is None:
            config = AgentConfigModels(
                config_name="agent_config",
                agent_model=AgentProvidersAndModel(agent_provider="default", agent_model="default"),
                reply_model=AgentProvidersAndModel(agent_provider="default", agent_model="default"),
                agent_code_model=AgentProvidersAndModel(agent_provider="default", agent_model="default"),
                research_model=AgentProvidersAndModel(agent_provider="default", agent_model="default"),
                embed_model=AgentProvidersAndModel(**default_embed),
            ).model_dump()
            self.collection.insert_one(config)
        elif "embed_model" not in config:
            self.collection.update_one(
                {"config_name": "agent_config"},
                {"$set": {"embed_model": default_embed}},
            )
            config["embed_model"] = default_embed
        raw_embed = config.get("embed_model") or default_embed
        if not isinstance(raw_embed, dict) or not raw_embed.get("agent_provider"):
            raw_embed = default_embed
        return AgentConfigModels(
            config_name=config.get("config_name", "agent_config"),
            agent_model=AgentProvidersAndModel(**config.get("agent_model", {"agent_provider": "default", "agent_model": "default"})),
            reply_model=AgentProvidersAndModel(**config.get("reply_model", {"agent_provider": "default", "agent_model": "default"})),
            agent_code_model=AgentProvidersAndModel(**config.get("agent_code_model", {"agent_provider": "default", "agent_model": "default"})),
            research_model=AgentProvidersAndModel(**config.get("research_model", {"agent_provider": "default", "agent_model": "default"})),
            embed_model=AgentProvidersAndModel(**raw_embed),
        )

    def update_ollama_embed_config(self, embed_model: str, base_url: str | None = None) -> OllamaConfig:
        """Persist Ollama embed_model (and optional base_url) and return refreshed config."""
        self.get_ollama_config()
        updates: dict = {}
        clean_model = str(embed_model or "").strip()
        if clean_model:
            updates["embed_model"] = clean_model
        clean_url = str(base_url or "").strip()
        if clean_url:
            updates["base_url"] = clean_url
        if updates:
            self.collection.update_one({"config_name": "ollama"}, {"$set": updates}, upsert=True)
        return self.get_ollama_config()

    def update_agent_embed_config(self, provider: str, model: str = "default") -> AgentConfigModels:
        """Persist agent_config.embed_model provider/model slot and return refreshed config."""
        self.get_agent_model_config()
        clean_provider = str(provider or "ollama").strip().lower() or "ollama"
        clean_model = str(model or "default").strip() or "default"
        self.collection.update_one(
            {"config_name": "agent_config"},
            {"$set": {"embed_model": {"agent_provider": clean_provider, "agent_model": clean_model}}},
            upsert=True,
        )
        return self.get_agent_model_config()

    def resolve_active_provider_and_model(
        self,
        agent_slot: str = "reply_model",
    ) -> tuple[str, str, str, str]:
        """Return (provider, model, ollama_base_url, google_api_key) for an agent slot."""
        slot_cfg: AgentProvidersAndModel | None = None
        try:
            agent_models = self.get_agent_model_config()
            slot_cfg = getattr(agent_models, agent_slot, None)
        except Exception:
            slot_cfg = None

        provider = ""
        model = ""
        if slot_cfg is not None:
            raw_prov = str(getattr(slot_cfg, "agent_provider", "") or "").strip().lower()
            raw_mod = str(getattr(slot_cfg, "agent_model", "") or "").strip()
            if raw_prov and raw_prov != "default":
                provider = raw_prov
                if raw_mod and raw_mod.lower() != "default":
                    model = raw_mod

        if not provider:
            try:
                prov_doc = self.collection.find_one({"config_name": "providers"}) or {}
                provider = str(prov_doc.get("providers") or "").strip().lower()
            except Exception:
                provider = ""

        ollama_base_url = ""
        google_api_key = ""
        try:
            if provider == "ollama":
                cfg = self.get_ollama_config()
                ollama_base_url = cfg.base_url
                model = model or cfg.model
            elif provider == "openrouter":
                model = model or self.get_openrouter_config().model
            elif provider == "openai":
                model = model or self.get_openai_config().model
            elif provider == "nodecode":
                model = model or self.get_nodecode_config().model
            elif provider == "anthropic":
                model = model or self.get_anthropic_config().model or "claude-sonnet-4-5-20250929"
            elif provider == "google":
                cfg = self.get_google_config()
                google_api_key = cfg.api_key
                model = model or cfg.model
            elif provider == "minimax":
                model = model or self.get_minimax_config().model
            elif provider == "nvidia":
                model = model or self.get_nvidia_config().model
        except Exception as exc:
            logger.debug("resolve_active_provider_and_model fallback for %s: %s", provider, exc)

        return provider or "default", model or "default", ollama_base_url, google_api_key

    def _persist_slot_budget(self, agent_slot: str, budget: ContextWindowBudget) -> None:
        """Persist auto-adjusted context window budget into agent_config (fail-open)."""
        try:
            now_iso = datetime.now(timezone.utc).isoformat()
            payload = budget.to_dict()
            payload["checked_at"] = now_iso
            self.collection.update_one(
                {"config_name": "agent_config"},
                {
                    "$set": {
                        f"context_budgets.{agent_slot}": payload,
                        "context_budgets_updated_at": now_iso,
                    }
                },
                upsert=True,
            )
        except Exception as exc:
            logger.debug("Persist context budget skipped for %s: %s", agent_slot, exc)

    def get_agent_context_budget(
        self,
        agent_slot: str = "reply_model",
        *,
        reserve_ratio: float | None = None,
        allow_live_probe: bool = True,
        force_refresh: bool = False,
    ) -> ContextWindowBudget:
        """Compute active ContextWindowBudget (with 20-30% compaction reserve) for an agent.

        Automatically detects whenever a provider/model switch occurs for `agent_slot`,
        forces a fresh live probe of the new model's context window, auto-adjusts all
        compaction/context thresholds, and persists the updated budget to MongoDB.
        """
        provider, model, ollama_url, google_key = self.resolve_active_provider_and_model(agent_slot=agent_slot)
        prev_pair = _last_resolved_slot_models.get(agent_slot)
        current_pair = (provider, model)
        switched = prev_pair is not None and prev_pair != current_pair
        should_refresh = force_refresh or switched

        if should_refresh:
            invalidate_context_window_cache(provider, model)

        budget = resolve_model_context_window(
            provider=provider,
            model=model,
            ollama_base_url=ollama_url,
            google_api_key=google_key,
            reserve_ratio=reserve_ratio,
            allow_live_probe=allow_live_probe,
            force_refresh=should_refresh,
        )
        _last_resolved_slot_models[agent_slot] = current_pair

        if switched or force_refresh:
            self._persist_slot_budget(agent_slot, budget)
            if switched:
                logger.info(
                    "Model switch detected for %s (%s/%s -> %s/%s): auto-adjusted context_window=%d "
                    "(compact_trigger=%d, reserve=%.0f%%, source=%s)",
                    agent_slot,
                    prev_pair[0],
                    prev_pair[1],
                    provider,
                    model,
                    budget.context_window,
                    budget.compact_trigger_tokens,
                    budget.reserve_ratio * 100,
                    budget.source,
                )
        return budget

    def refresh_all_agent_context_budgets(
        self,
        *,
        reserve_ratio: float | None = None,
        allow_live_probe: bool = True,
        force_refresh: bool = True,
    ) -> dict[str, dict[str, Any]]:
        """Re-probe and auto-adjust context window budgets for all 4 LLM agent slots."""
        if force_refresh:
            invalidate_context_window_cache()
        slots = ("agent_model", "reply_model", "research_model", "agent_code_model")
        results: dict[str, dict[str, Any]] = {}
        for slot in slots:
            b = self.get_agent_context_budget(
                agent_slot=slot,
                reserve_ratio=reserve_ratio,
                allow_live_probe=allow_live_probe,
                force_refresh=force_refresh,
            )
            results[slot] = b.to_dict()
        return results
