import os

from pydantic import BaseModel
from backend.infrastructure.database.database import MongoDB


DEFAULT_OLLAMA_EMBED_MODEL = (os.getenv("OLLAMA_EMBED_MODEL") or "embeddinggemma-2:latest").strip()
DEFAULT_OPENAI_EMBED_MODEL = (os.getenv("OPENAI_EMBED_MODEL") or "text-embedding-3-small").strip()
DEFAULT_NVIDIA_EMBED_MODEL = (os.getenv("NVIDIA_EMBED_MODEL") or "nvidia/nemotron-3.5-embed-1b").strip()


class OpenRouterConfig(BaseModel):
    config_name: str = "openrouter"  # MongoDB document identifier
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
    api_key: str
    img_model: str
    img_quality: str = "medium"
    model: str
    embed_api_key: str = ""
    embed_model: str = DEFAULT_OPENAI_EMBED_MODEL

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
        if config is None:
            config = OpenRouterConfig(
                config_name="openrouter",
                api_key='',
                model='openrouter/free'
            ).model_dump()
            self.collection.insert_one(config)
        return OpenRouterConfig(
            config_name=config.get("config_name", "openrouter"),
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
        if config is None:
            config = OpenAIConfig(
                config_name="openai",
                api_key='',
                model='gpt-5',
                img_model='gpt-image-2-2026-04-21',
                img_quality='medium',
                embed_api_key='',
                embed_model=DEFAULT_OPENAI_EMBED_MODEL,
            ).model_dump()
            self.collection.insert_one(config)
        elif "embed_model" not in config:
            self.collection.update_one(
                {"config_name": "openai"},
                {"$set": {"embed_model": DEFAULT_OPENAI_EMBED_MODEL, "embed_api_key": config.get("embed_api_key", "")}},
            )
            config["embed_model"] = DEFAULT_OPENAI_EMBED_MODEL
        return OpenAIConfig(
            config_name=config.get("config_name", "openai"),
            api_key=config.get("api_key", ""),
            model=config.get("model", "gpt-5"),
            img_model=config.get("img_model", "gpt-image-2-2026-04-21"),
            img_quality=config.get("img_quality", "medium"),
            embed_api_key=str(config.get("embed_api_key") or "").strip(),
            embed_model=str(config.get("embed_model") or DEFAULT_OPENAI_EMBED_MODEL).strip(),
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
