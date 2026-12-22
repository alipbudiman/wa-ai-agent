"""Unit tests for OpenRouter base_url config and Claude Agent SDK routing in AgentCodeUsecase."""

from __future__ import annotations

import asyncio
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

BRAIN_DIR = Path(__file__).resolve().parents[1]
if str(BRAIN_DIR) not in sys.path:
    sys.path.insert(0, str(BRAIN_DIR))

from config.ai_models import (
    AIModelConfigManager,
    AgentConfigModels,
    AgentProvidersAndModel,
    AnthropicConfig,
    OllamaConfig,
    OpenRouterConfig,
)
from backend.application.ai.code import AgentCodeUsecase


class _FakeCollection:
    def __init__(self, docs=None):
        self.docs = list(docs or [])

    def find_one(self, query):
        for doc in self.docs:
            if all(doc.get(k) == v for k, v in query.items()):
                return dict(doc)
        return None

    def insert_one(self, doc):
        self.docs.append(dict(doc))

    def update_one(self, query, update, upsert=False):
        for doc in self.docs:
            if all(doc.get(k) == v for k, v in query.items()):
                doc.update(update.get("$set", {}))
                return
        if upsert:
            new_doc = dict(query)
            new_doc.update(update.get("$set", {}))
            self.docs.append(new_doc)


class _FakeConfig:
    def __init__(
        self,
        *,
        anthropic: AnthropicConfig | None = None,
        ollama: OllamaConfig | None = None,
        openrouter: OpenRouterConfig | None = None,
        agent_models: AgentConfigModels | None = None,
        global_provider: str = "ollama",
    ):
        self._anthropic = anthropic or AnthropicConfig(base_url="", api_key="", model="", auth_token="")
        self._ollama = ollama or OllamaConfig(base_url="http://localhost:11434", model="qwen3:latest")
        self._openrouter = openrouter or OpenRouterConfig(
            base_url="https://openrouter.ai/api",
            api_key="",
            model="anthropic/claude-sonnet-4",
        )
        self._agent_models = agent_models or AgentConfigModels()
        self._global_provider = global_provider

    def get_anthropic_config(self) -> AnthropicConfig:
        return self._anthropic

    def get_ollama_config(self) -> OllamaConfig:
        return self._ollama

    def get_openrouter_config(self) -> OpenRouterConfig:
        return self._openrouter

    def get_agent_model_config(self) -> AgentConfigModels:
        return self._agent_models

    def get_provider_config(self):
        return SimpleNamespace(providers=self._global_provider)


def _make_code_usecase(fake_cfg: _FakeConfig) -> AgentCodeUsecase:
    uc = object.__new__(AgentCodeUsecase)
    uc.config = fake_cfg
    return uc


class TestOpenRouterClaudeSDKRouting(unittest.TestCase):
    _ENV_KEYS = (
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_MODEL",
        "OPENROUTER_BASE_URL",
        "OPENROUTER_API_KEY",
        "OLLAMA_BASE_URL",
    )

    def setUp(self):
        self._saved_env = {k: os.environ.get(k) for k in self._ENV_KEYS}
        for k in self._ENV_KEYS:
            os.environ.pop(k, None)

    def tearDown(self):
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_get_openrouter_config_defaults_and_backfills_base_url(self):
        mgr = object.__new__(AIModelConfigManager)
        mgr.collection = _FakeCollection()
        cfg = mgr.get_openrouter_config()
        self.assertEqual(cfg.base_url, "https://openrouter.ai/api")
        self.assertEqual(
            mgr.collection.find_one({"config_name": "openrouter"})["base_url"],
            "https://openrouter.ai/api",
        )

        # Legacy field migration to base_url
        mgr2 = object.__new__(AIModelConfigManager)
        mgr2.collection = _FakeCollection(
            [
                {
                    "config_name": "openrouter",
                    "openrouter_base_url": "https://custom.openrouter.local/api",
                    "api_key": "sk-or-v1-abc",
                    "model": "openai/gpt-4o",
                }
            ]
        )
        cfg2 = mgr2.get_openrouter_config()
        self.assertEqual(cfg2.base_url, "https://custom.openrouter.local/api")
        self.assertEqual(
            mgr2.collection.find_one({"config_name": "openrouter"})["base_url"],
            "https://custom.openrouter.local/api",
        )

    def test_ossync_routes_openrouter_correctly_and_normalizes_v1(self):
        cfg = _FakeConfig(
            openrouter=OpenRouterConfig(
                base_url="https://openrouter.ai/api/v1/",
                api_key="sk-or-v1-secret123",
                model="anthropic/claude-sonnet-4",
            ),
            agent_models=AgentConfigModels(
                agent_code_model=AgentProvidersAndModel(
                    agent_provider="openrouter",
                    agent_model="anthropic/claude-opus-4",
                ),
            ),
        )
        uc = _make_code_usecase(cfg)
        resolved = uc.ossync()

        self.assertEqual(resolved["backend"], "openrouter")
        self.assertEqual(resolved["worker_model"], "anthropic/claude-opus-4")
        self.assertEqual(os.environ["ANTHROPIC_BASE_URL"], "https://openrouter.ai/api")
        self.assertEqual(os.environ["ANTHROPIC_AUTH_TOKEN"], "sk-or-v1-secret123")
        # OpenRouter + Claude Agent SDK requires ANTHROPIC_API_KEY="" (explicitly empty string)
        self.assertEqual(os.environ["ANTHROPIC_API_KEY"], "")
        self.assertEqual(os.environ["OPENROUTER_API_KEY"], "sk-or-v1-secret123")
        self.assertEqual(os.environ["ANTHROPIC_MODEL"], "anthropic/claude-opus-4")

    def test_ossync_does_not_clobber_anthropic_or_ollama_when_openrouter_has_default_url(self):
        anth_cfg = _FakeConfig(
            anthropic=AnthropicConfig(
                base_url="https://api.anthropic.com",
                api_key="sk-ant-real",
                model="claude-sonnet-4-5-20250929",
                auth_token="",
            ),
            openrouter=OpenRouterConfig(
                base_url="https://openrouter.ai/api",
                api_key="sk-or-v1-unused",
                model="openrouter/free",
            ),
        )
        uc_anth = _make_code_usecase(anth_cfg)
        res_anth = uc_anth.ossync()
        self.assertEqual(res_anth["backend"], "anthropic")
        self.assertEqual(os.environ["ANTHROPIC_BASE_URL"], "https://api.anthropic.com")
        self.assertEqual(os.environ["ANTHROPIC_API_KEY"], "sk-ant-real")
        self.assertNotIn("ANTHROPIC_AUTH_TOKEN", os.environ)

        ollama_cfg = _FakeConfig(
            ollama=OllamaConfig(base_url="http://127.0.0.1:11434", model="qwen3-coder:latest"),
            openrouter=OpenRouterConfig(base_url="https://openrouter.ai/api", api_key="", model="openrouter/free"),
            global_provider="ollama",
        )
        uc_ollama = _make_code_usecase(ollama_cfg)
        res_ollama = uc_ollama.ossync()
        self.assertEqual(res_ollama["backend"], "ollama")
        self.assertEqual(os.environ["ANTHROPIC_BASE_URL"], "http://127.0.0.1:11434")
        self.assertEqual(os.environ["ANTHROPIC_AUTH_TOKEN"], "ollama")
        self.assertEqual(os.environ["ANTHROPIC_API_KEY"], "ollama")

    def test_ossync_uses_openrouter_when_global_provider_is_openrouter(self):
        cfg = _FakeConfig(
            openrouter=OpenRouterConfig(
                base_url="https://openrouter.ai/api",
                api_key="sk-or-v1-global",
                model="anthropic/claude-3.7-sonnet",
            ),
            ollama=OllamaConfig(base_url="", model=""),
            global_provider="openrouter",
        )
        uc = _make_code_usecase(cfg)
        resolved = uc.ossync()
        self.assertEqual(resolved["backend"], "openrouter")
        self.assertEqual(resolved["worker_model"], "anthropic/claude-3.7-sonnet")
        self.assertEqual(os.environ["ANTHROPIC_BASE_URL"], "https://openrouter.ai/api")
        self.assertEqual(os.environ["ANTHROPIC_AUTH_TOKEN"], "sk-or-v1-global")
        self.assertEqual(os.environ["ANTHROPIC_API_KEY"], "")

    def test_async_agent_inner_validates_only_active_backend(self):
        cfg = _FakeConfig(
            ollama=OllamaConfig(base_url="", model=""),
            openrouter=OpenRouterConfig(
                base_url="https://openrouter.ai/api",
                api_key="",
                model="anthropic/claude-sonnet-4",
            ),
            agent_models=AgentConfigModels(
                agent_code_model=AgentProvidersAndModel(agent_provider="openrouter", agent_model="default"),
            ),
        )
        uc = _make_code_usecase(cfg)
        with self.assertRaisesRegex(ValueError, "OpenRouter API key is not configured"):
            asyncio.run(uc._async_agent_inner("user1", "hello task", "playground/"))

        cfg_no_url = _FakeConfig(
            ollama=OllamaConfig(base_url="", model=""),
            openrouter=OpenRouterConfig(
                base_url="",
                api_key="sk-or-v1-key",
                model="anthropic/claude-sonnet-4",
            ),
            agent_models=AgentConfigModels(
                agent_code_model=AgentProvidersAndModel(agent_provider="openrouter", agent_model="default"),
            ),
        )
        uc_no_url = _make_code_usecase(cfg_no_url)
        with self.assertRaisesRegex(ValueError, "OpenRouter base URL is not configured"):
            asyncio.run(uc_no_url._async_agent_inner("user1", "hello task", "playground/"))

    def test_redact_sensitive_text_masks_openrouter_keys(self):
        redacted = AgentCodeUsecase._redact_sensitive_text("failed auth with sk-or-v1-abcDEF123456_xyz token")
        self.assertIn("sk-or-v1-[REDACTED]", redacted)
        self.assertNotIn("abcDEF123456", redacted)


if __name__ == "__main__":
    unittest.main()
