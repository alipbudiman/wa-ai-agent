"""Unit tests for OpenRouter, OpenAI base_url, and NodeCode provider integration."""

from __future__ import annotations

import asyncio
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from langchain_core.messages import AIMessage

BRAIN_DIR = Path(__file__).resolve().parents[1]
if str(BRAIN_DIR) not in sys.path:
    sys.path.insert(0, str(BRAIN_DIR))

from config.ai_models import (
    AIModelConfigManager,
    AgentConfigModels,
    AgentProvidersAndModel,
    AnthropicConfig,
    NodeCodeConfig,
    OllamaConfig,
    OpenAIConfig,
    OpenRouterConfig,
)
from backend.application.ai.ai import AI
from backend.application.ai.agents import ChatAgentUseCase
from backend.application.ai.code import AgentCodeUsecase
from backend.application.ai.reaserch import ResearchAgentUsecase
from backend.application.ai.reply import JudgeFeedback, ReplyAgentUsecase
from backend.application.ingestion.text_embedding import DynamicOpenAIEmbeddings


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
        openai: OpenAIConfig | None = None,
        nodecode: NodeCodeConfig | None = None,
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
        self._openai = openai or OpenAIConfig(
            base_url="https://api.openai.com/v1",
            api_key="",
            img_model="gpt-image-2-2026-04-21",
            model="gpt-5",
        )
        self._nodecode = nodecode or NodeCodeConfig(
            base_url="https://api.nodecode.ai",
            api_key="",
            model="nodecode-cyber-v1",
        )
        self._agent_models = agent_models or AgentConfigModels()
        self._global_provider = global_provider
        self.list_providers = [
            "ollama",
            "openrouter",
            "nvidia",
            "anthropic",
            "google",
            "minimax",
            "openai",
            "nodecode",
        ]

    def get_anthropic_config(self) -> AnthropicConfig:
        return self._anthropic

    def get_ollama_config(self) -> OllamaConfig:
        return self._ollama

    def get_openrouter_config(self) -> OpenRouterConfig:
        return self._openrouter

    def get_openai_config(self) -> OpenAIConfig:
        return self._openai

    def get_nodecode_config(self) -> NodeCodeConfig:
        return self._nodecode

    def get_agent_model_config(self) -> AgentConfigModels:
        return self._agent_models

    def get_provider_config(self):
        return SimpleNamespace(providers=self._global_provider)


def _make_code_usecase(fake_cfg: _FakeConfig) -> AgentCodeUsecase:
    uc = object.__new__(AgentCodeUsecase)
    uc.config = fake_cfg
    return uc


class TestOpenRouterNodeCodeAndOpenAIBaseURL(unittest.TestCase):
    _ENV_KEYS = (
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_MODEL",
        "OPENROUTER_BASE_URL",
        "OPENROUTER_API_KEY",
        "OLLAMA_BASE_URL",
        "OLLAMA_MODEL",
        "NODECODE_BASE_URL",
        "NODECODE_API_KEY",
        "OPENAI_BASE_URL",
        "OPENAI_API_KEY",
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

    def test_get_openrouter_openai_nodecode_configs_backfill_base_url(self):
        mgr = object.__new__(AIModelConfigManager)
        mgr.collection = _FakeCollection(
            [
                {"config_name": "openai", "api_key": "sk-test", "model": "gpt-5"},
                {"config_name": "nodecode", "api_key": "nc-key", "model": "nodecode-cyber-v1"},
            ]
        )

        or_cfg = mgr.get_openrouter_config()
        self.assertEqual(or_cfg.base_url, "https://openrouter.ai/api")

        oa_cfg = mgr.get_openai_config()
        self.assertEqual(oa_cfg.base_url, "https://api.openai.com/v1")
        self.assertEqual(mgr.collection.find_one({"config_name": "openai"})["base_url"], "https://api.openai.com/v1")

        nc_cfg = mgr.get_nodecode_config()
        self.assertEqual(nc_cfg.base_url, "https://api.nodecode.ai")
        self.assertEqual(nc_cfg.model, "nodecode-cyber-v1")
        self.assertEqual(mgr.collection.find_one({"config_name": "nodecode"})["base_url"], "https://api.nodecode.ai")

    def test_ai_llm_supports_nodecode_and_openai_compatible_base_url(self):
        cfg = _FakeConfig(
            openai=OpenAIConfig(
                base_url="https://compat.example.com/v1/",
                api_key="sk-compat",
                img_model="gpt-image-2-2026-04-21",
                model="deepseek-chat",
            ),
            nodecode=NodeCodeConfig(
                base_url="https://api.nodecode.ai",
                api_key="nc-secret-key",
                model="nodecode-cyber-v1",
            ),
        )
        ai = object.__new__(AI)
        ai.config = cfg
        ai.model = None
        ai.list_providers = cfg.list_providers

        captured = []

        class _FakeChatOpenAI:
            def __init__(self, **kwargs):
                self.kwargs = kwargs
                self.structured_calls = []
                captured.append(self)

            def with_structured_output(self, schema, **kwargs):
                self.structured_calls.append((schema, kwargs))
                return self

        with patch("backend.application.ai.ai.ChatOpenAI", _FakeChatOpenAI):
            llm_nc = ai.LLM(
                temperature=0.3,
                providers=AgentProvidersAndModel(agent_provider="nodecode", agent_model="default"),
                structured_output=JudgeFeedback,
            )
            llm_oa = ai.LLM(
                temperature=0.2,
                reasoning=True,
                providers=AgentProvidersAndModel(agent_provider="openai", agent_model="default"),
                structured_output=JudgeFeedback,
            )

        self.assertEqual(llm_nc.kwargs["base_url"], "https://api.nodecode.ai/v1")
        self.assertEqual(llm_nc.kwargs["api_key"], "nc-secret-key")
        self.assertEqual(llm_nc.kwargs["model"], "nodecode-cyber-v1")
        self.assertEqual(llm_nc.structured_calls[0][1].get("method"), "function_calling")

        self.assertEqual(llm_oa.kwargs["base_url"], "https://compat.example.com/v1")
        self.assertNotIn("reasoning", llm_oa.kwargs)
        self.assertEqual(llm_oa.structured_calls[0][1].get("method"), "function_calling")

    def test_ossync_routes_nodecode_for_claude_agent_sdk_and_normalizes_v1(self):
        cfg = _FakeConfig(
            nodecode=NodeCodeConfig(
                base_url="https://api.nodecode.ai/v1/",
                api_key="nc-live-token",
                model="nodecode-cyber-v1",
            ),
            agent_models=AgentConfigModels(
                agent_code_model=AgentProvidersAndModel(agent_provider="nodecode", agent_model="default"),
            ),
        )
        uc = _make_code_usecase(cfg)
        resolved = uc.ossync()

        self.assertEqual(resolved["backend"], "nodecode")
        self.assertEqual(resolved["worker_model"], "nodecode-cyber-v1")
        self.assertEqual(os.environ["ANTHROPIC_BASE_URL"], "https://api.nodecode.ai")
        self.assertEqual(os.environ["ANTHROPIC_AUTH_TOKEN"], "nc-live-token")
        self.assertEqual(os.environ["ANTHROPIC_API_KEY"], "")
        self.assertEqual(os.environ["ANTHROPIC_MODEL"], "nodecode-cyber-v1")
        self.assertEqual(os.environ["NODECODE_BASE_URL"], "https://api.nodecode.ai/v1/")
        self.assertEqual(os.environ["NODECODE_API_KEY"], "nc-live-token")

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
        self.assertEqual(os.environ["ANTHROPIC_API_KEY"], "")

    def test_ossync_does_not_clobber_anthropic_or_ollama_with_default_openrouter_or_nodecode(self):
        anth_cfg = _FakeConfig(
            anthropic=AnthropicConfig(
                base_url="https://api.anthropic.com",
                api_key="sk-ant-real",
                model="claude-sonnet-4-5-20250929",
                auth_token="",
            ),
        )
        res_anth = _make_code_usecase(anth_cfg).ossync()
        self.assertEqual(res_anth["backend"], "anthropic")
        self.assertEqual(os.environ["ANTHROPIC_BASE_URL"], "https://api.anthropic.com")
        self.assertEqual(os.environ["ANTHROPIC_API_KEY"], "sk-ant-real")

        ollama_cfg = _FakeConfig(
            ollama=OllamaConfig(base_url="http://127.0.0.1:11434", model="qwen3-coder:latest"),
            global_provider="ollama",
        )
        res_ollama = _make_code_usecase(ollama_cfg).ossync()
        self.assertEqual(res_ollama["backend"], "ollama")
        self.assertEqual(os.environ["ANTHROPIC_BASE_URL"], "http://127.0.0.1:11434")
        self.assertEqual(os.environ["ANTHROPIC_AUTH_TOKEN"], "ollama")
        self.assertEqual(os.environ["ANTHROPIC_API_KEY"], "ollama")

    def test_ossync_uses_nodecode_when_global_provider_is_nodecode(self):
        cfg = _FakeConfig(
            nodecode=NodeCodeConfig(
                base_url="https://api.nodecode.ai",
                api_key="nc-global-key",
                model="nodecode-cyber-v1",
            ),
            ollama=OllamaConfig(base_url="", model=""),
            global_provider="nodecode",
        )
        resolved = _make_code_usecase(cfg).ossync()
        self.assertEqual(resolved["backend"], "nodecode")
        self.assertEqual(os.environ["ANTHROPIC_BASE_URL"], "https://api.nodecode.ai")
        self.assertEqual(os.environ["ANTHROPIC_AUTH_TOKEN"], "nc-global-key")
        self.assertEqual(os.environ["ANTHROPIC_API_KEY"], "")

    def test_async_agent_inner_validates_nodecode_and_openrouter_independently(self):
        cfg_nc = _FakeConfig(
            ollama=OllamaConfig(base_url="", model=""),
            nodecode=NodeCodeConfig(base_url="https://api.nodecode.ai", api_key="", model="nodecode-cyber-v1"),
            agent_models=AgentConfigModels(
                agent_code_model=AgentProvidersAndModel(agent_provider="nodecode", agent_model="default"),
            ),
        )
        with self.assertRaisesRegex(ValueError, "NodeCode API key is not configured"):
            asyncio.run(_make_code_usecase(cfg_nc)._async_agent_inner("user1", "hello", "playground/"))

        cfg_or = _FakeConfig(
            ollama=OllamaConfig(base_url="", model=""),
            openrouter=OpenRouterConfig(base_url="", api_key="sk-or-v1-key", model="anthropic/claude-sonnet-4"),
            agent_models=AgentConfigModels(
                agent_code_model=AgentProvidersAndModel(agent_provider="openrouter", agent_model="default"),
            ),
        )
        with self.assertRaisesRegex(ValueError, "OpenRouter base URL is not configured"):
            asyncio.run(_make_code_usecase(cfg_or)._async_agent_inner("user1", "hello", "playground/"))

    def test_agents_research_reply_and_embeddings_nodecode_and_base_url_hooks(self):
        cfg = _FakeConfig(
            openai=OpenAIConfig(
                base_url="https://custom-oa.example.com/v1",
                api_key="sk-emb",
                img_model="gpt-image-2-2026-04-21",
                model="gpt-5",
            ),
            nodecode=NodeCodeConfig(
                base_url="https://api.nodecode.ai",
                api_key="nc-key",
                model="nodecode-cyber-v1",
            ),
            agent_models=AgentConfigModels(
                agent_model=AgentProvidersAndModel(agent_provider="nodecode", agent_model="default"),
                research_model=AgentProvidersAndModel(agent_provider="nodecode", agent_model="default"),
                reply_model=AgentProvidersAndModel(agent_provider="nodecode", agent_model="default"),
            ),
        )

        # 1. ChatAgentUseCase cache key reflects active provider/model/base_url
        ag = object.__new__(ChatAgentUseCase)
        ag.config = cfg
        ag.tools_builder = SimpleNamespace(catalog_signature=lambda agent_type: "sig0")
        key1 = ag._ChatAgentUseCase__tool_cache_key({"sender": "s1", "actor": "s1"})
        self.assertIn("nodecode|nodecode-cyber-v1|https://api.nodecode.ai", key1)
        cfg._nodecode.base_url = "https://alt.nodecode.ai"
        key2 = ag._ChatAgentUseCase__tool_cache_key({"sender": "s1", "actor": "s1"})
        self.assertNotEqual(key1, key2)

        # 2. ResearchAgentUsecase strips <think> tags cleanly
        res_ag = object.__new__(ResearchAgentUsecase)
        res_ag.config = cfg
        self.assertTrue(res_ag._ResearchAgentUsecase__uses_nodecode_provider())
        extracted = res_ag._ResearchAgentUsecase__extract_ai_content(
            [AIMessage(content="<think>internal reasoning</think>Final research answer.")]
        )
        self.assertEqual(extracted, "Final research answer.")

        # 3. ReplyAgentUsecase __llm_judge falls back cleanly when structured output throws
        rep_ag = object.__new__(ReplyAgentUsecase)
        rep_ag.config = cfg
        rep_ag._reasoning = False
        rep_ag.input_sanitizer_node = lambda text: False
        rep_ag._active_sys_msg = lambda state=None: "You are helpful."
        rep_ag._ReplyAgentUsecase__latest_user_text = lambda state, max_messages=1: "halo"

        class _FailingStructuredThenPlain:
            def __init__(self, structured):
                self.structured = structured

            def invoke(self, prompt):
                if self.structured:
                    raise RuntimeError("json_schema unsupported")
                return AIMessage(content='<think>checking</think>{"safe": true, "reason": ""}')

        rep_ag._ReplyAgentUsecase__llm = lambda **kw: _FailingStructuredThenPlain(bool(kw.get("structured_output")))
        decision = rep_ag._ReplyAgentUsecase__llm_judge({"rag_query": "halo", "messages": []})
        self.assertIsInstance(decision, JudgeFeedback)
        self.assertTrue(decision.safe)

        # 4. DynamicOpenAIEmbeddings resolves custom base_url
        emb = DynamicOpenAIEmbeddings(config_loader=lambda: cfg)
        key, model, base_url = emb._resolve_settings()
        self.assertEqual(key, "sk-emb")
        self.assertEqual(base_url, "https://custom-oa.example.com/v1")

    def test_redact_sensitive_text_masks_openrouter_keys(self):
        redacted = AgentCodeUsecase._redact_sensitive_text("failed auth with sk-or-v1-abcDEF123456_xyz token")
        self.assertIn("sk-or-v1-[REDACTED]", redacted)
        self.assertNotIn("abcDEF123456", redacted)


if __name__ == "__main__":
    unittest.main()
