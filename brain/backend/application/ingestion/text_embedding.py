"""Multi-provider text embeddings with Ollama default, OpenAI & NVIDIA support,
automatic model pull, readiness inspection, and fallback helpers.

Provider priority defaults to ``("ollama", "openai", "nvidia")`` (or puts the
configured ``AgentConfigModels.embed_model.agent_provider`` first).

Each provider produces L2-normalized dense float vectors and stays isolated in
its own vector space inside :mod:`backend.application.ingestion.kb_index`.
"""

from __future__ import annotations

import logging
import math
import os
import re
import threading
import time
from typing import Any, Callable, Optional

import requests
from langchain_core.embeddings import Embeddings
from langchain_openai import OpenAIEmbeddings

from config.ai_models import (
    DEFAULT_NVIDIA_EMBED_MODEL,
    DEFAULT_OLLAMA_EMBED_MODEL,
    DEFAULT_OPENAI_EMBED_MODEL,
)

logger = logging.getLogger("uvicorn.error")

PROVIDER_OLLAMA = "ollama"
PROVIDER_OPENAI = "openai"
PROVIDER_NVIDIA = "nvidia"

TEXT_PROVIDER_ORDER: tuple[str, ...] = (PROVIDER_OLLAMA, PROVIDER_OPENAI, PROVIDER_NVIDIA)

OLLAMA_DEFAULT_MODEL = DEFAULT_OLLAMA_EMBED_MODEL
OPENAI_DEFAULT_MODEL = DEFAULT_OPENAI_EMBED_MODEL
NVIDIA_DEFAULT_MODEL = DEFAULT_NVIDIA_EMBED_MODEL

OLLAMA_DEFAULT_DIMENSIONS = int(os.getenv("OLLAMA_EMBED_DIMENSIONS", "768"))
NVIDIA_DEFAULT_DIMENSIONS = int(os.getenv("NVIDIA_EMBED_DIMENSIONS", "768"))
NVIDIA_EMBED_URL = os.getenv(
    "NVIDIA_EMBED_URL",
    "https://integrate.api.nvidia.com/v1/embeddings",
).strip()

_CONFIG_TTL_S = float(os.getenv("EMBED_CONFIG_TTL_S", "30.0"))
_MODEL_CHECK_TTL_S = float(os.getenv("OLLAMA_MODEL_CHECK_TTL_S", "15.0"))

_KNOWN_MODEL_DIMS: dict[str, int] = {
    "text-embedding-3-small": 1536,
    "text-embedding-3-large": 3072,
    "text-embedding-ada-002": 1536,
    "embeddinggemma-2": 768,
    "embeddinggemma-2:latest": 768,
    "embeddinggemma": 768,
    "embeddinggemma:latest": 768,
    "nomic-embed-text": 768,
    "nomic-embed-text:latest": 768,
    "mxbai-embed-large": 1024,
    "mxbai-embed-large:latest": 1024,
    "all-minilm": 384,
    "all-minilm:latest": 384,
    "nvidia/nemotron-3.5-embed-1b": 768,
    "nvidia/llama-nemotron-embed-vl-1b-v2": 2048,
    "nvidia/nv-embedqa-e5-v5": 1024,
}


class TextEmbeddingError(RuntimeError):
    """Raised when a text embedding provider fails to embed input."""

    def __init__(self, message: str, *, kind: str = "unavailable", provider: str = ""):
        super().__init__(message)
        self.kind = kind
        self.provider = provider


class EmbeddingNotReadyError(ValueError):
    """Raised when NO embedding provider (Ollama/OpenAI/NVIDIA) is ready.

    Inherits from ``ValueError`` so existing HTTP endpoints continue to surface
    HTTP 400 with an actionable message, while chat agents can catch it and
    initiate the admin Ollama embed model download confirmation flow.
    """

    def __init__(
        self,
        message: str,
        *,
        readiness: Optional[dict[str, Any]] = None,
        ollama_model: str = OLLAMA_DEFAULT_MODEL,
        ollama_reachable: bool = False,
    ):
        super().__init__(message)
        self.readiness = readiness or {}
        self.ollama_model = ollama_model
        self.ollama_reachable = ollama_reachable


def _l2_normalize(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(float(x) * float(x) for x in vec))
    if norm <= 0.0:
        return [float(x) for x in vec]
    return [float(x) / norm for x in vec]


def model_slug(model: str) -> str:
    """Turn a model name into a safe MongoDB collection suffix."""
    raw = str(model or "default").strip().lower()
    slug = re.sub(r"[^a-z0-9]+", "_", raw).strip("_")
    return slug or "default"


def _model_name_matches(installed_name: str, target_model: str) -> bool:
    """Match Ollama tags loosely when `:latest` is omitted on either side."""
    a = str(installed_name or "").strip().lower()
    b = str(target_model or "").strip().lower()
    if not a or not b:
        return False
    if a == b:
        return True
    a_base, a_tag = (a.split(":", 1) + ["latest"])[:2]
    b_base, b_tag = (b.split(":", 1) + ["latest"])[:2]
    return a_base == b_base and a_tag == b_tag


def is_embedding_error(exc: BaseException) -> bool:
    """Return True if ``exc`` is an embedding/provider/network/auth failure."""
    if isinstance(exc, (TextEmbeddingError, EmbeddingNotReadyError, requests.RequestException)):
        return True
    cls_name = type(exc).__name__.lower()
    msg = str(exc).lower()
    markers = (
        "apierror",
        "authenticationerror",
        "ratelimiterror",
        "apiconnectionerror",
        "apitimeout",
        "badrequesterror",
        "invalid_api_key",
        "insufficient_quota",
        "rate limit",
        "connection refused",
        "timed out",
        "not configured",
        "not found",
        "embed",
    )
    return any(m in cls_name or m in msg for m in markers)


def _safe_load_config(config: Any = None, *, allow_new_connection: bool = True) -> Any:
    if config is not None:
        return config
    try:
        from backend.infrastructure.database.database import MongoDB
        if not allow_new_connection and MongoDB._instance is None:
            return None
        from config.config import Config
        return Config()
    except Exception as exc:
        logger.debug("text_embedding: could not open Config(): %s", exc)
        return None


def _env_bool(name: str, default: bool = True) -> bool:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() in ("1", "true", "yes", "on", "y")


# ---------------------------------------------------------------------------
# Ollama Text Embeddings (Default)
# ---------------------------------------------------------------------------

class OllamaTextEmbeddings(Embeddings):
    """Local Ollama ``/api/embed`` text embedder (default provider).

    * Reads ``base_url`` and ``embed_model`` from Mongo ``manager_bot_config``
      with ``OLLAMA_BASE_URL`` / ``OLLAMA_EMBED_MODEL`` env overrides.
    * Batches inputs, L2-normalizes outputs, handles models that ignore/reject
      ``dimensions``, and supports non-blocking or blocking ``/api/pull``.
    """

    provider_name = PROVIDER_OLLAMA

    def __init__(
        self,
        *,
        config_loader: Optional[Callable[[], Any]] = None,
        base_url: Optional[str] = None,
        model: Optional[str] = None,
        dimensions: Optional[int] = None,
        batch_size: int = 32,
        timeout_s: float = 60.0,
    ):
        self._config_loader = config_loader
        self._explicit_base_url = (base_url or "").strip().rstrip("/")
        self._explicit_model = (model or "").strip()
        self._explicit_dimensions = dimensions
        self._batch_size = max(1, int(batch_size))
        self._timeout_s = float(timeout_s)

        self._lock = threading.Lock()
        self._cached_base_url: str = ""
        self._cached_model: str = OLLAMA_DEFAULT_MODEL
        self._config_loaded_at: float = 0.0

        self._tags_loaded_at: float = 0.0
        self._cached_reachable: bool = False
        self._cached_models: list[str] = []
        self._pulling_models: set[str] = set()

    def invalidate_cache(self) -> None:
        with self._lock:
            self._config_loaded_at = 0.0
            self._tags_loaded_at = 0.0

    def _resolve_settings(self) -> tuple[str, str]:
        now = time.monotonic()
        with self._lock:
            if (
                self._config_loaded_at > 0.0
                and (now - self._config_loaded_at) < _CONFIG_TTL_S
            ):
                return self._cached_base_url, self._cached_model

        env_url = (os.getenv("OLLAMA_BASE_URL") or "").strip().rstrip("/")
        env_model = (os.getenv("OLLAMA_EMBED_MODEL") or "").strip()

        db_url = ""
        db_model = ""
        if self._config_loader is not None or not (self._explicit_base_url and self._explicit_model):
            cfg = self._config_loader() if self._config_loader else _safe_load_config()
            if cfg is not None:
                try:
                    ollama_cfg = cfg.get_ollama_config()
                    db_url = str(getattr(ollama_cfg, "base_url", "") or "").strip().rstrip("/")
                    db_model = str(getattr(ollama_cfg, "embed_model", "") or "").strip()
                except Exception as exc:
                    logger.debug("OllamaTextEmbeddings: failed reading ollama config: %s", exc)
                try:
                    agent_cfg = cfg.get_agent_model_config()
                    embed_slot = getattr(agent_cfg, "embed_model", None)
                    if (
                        embed_slot is not None
                        and str(getattr(embed_slot, "agent_provider", "")).strip().lower() == PROVIDER_OLLAMA
                    ):
                        slot_model = str(getattr(embed_slot, "agent_model", "") or "").strip()
                        if slot_model and slot_model.lower() != "default":
                            db_model = slot_model
                except Exception:
                    pass

        resolved_url = (self._explicit_base_url or env_url or db_url or "http://localhost:11434").rstrip("/")
        resolved_model = self._explicit_model or db_model or env_model or OLLAMA_DEFAULT_MODEL

        with self._lock:
            self._cached_base_url = resolved_url
            self._cached_model = resolved_model
            self._config_loaded_at = now
        return resolved_url, resolved_model

    @property
    def base_url(self) -> str:
        return self._resolve_settings()[0]

    @property
    def model(self) -> str:
        return self._resolve_settings()[1]

    @property
    def dimensions(self) -> int:
        if self._explicit_dimensions:
            return int(self._explicit_dimensions)
        mdl = self.model.lower()
        if mdl in _KNOWN_MODEL_DIMS:
            return _KNOWN_MODEL_DIMS[mdl]
        base = mdl.split(":", 1)[0]
        if base in _KNOWN_MODEL_DIMS:
            return _KNOWN_MODEL_DIMS[base]
        return OLLAMA_DEFAULT_DIMENSIONS

    def _refresh_tags(self, *, force: bool = False, timeout: float = 2.5) -> tuple[bool, list[str]]:
        now = time.monotonic()
        with self._lock:
            if not force and self._tags_loaded_at > 0.0 and (now - self._tags_loaded_at) < _MODEL_CHECK_TTL_S:
                return self._cached_reachable, list(self._cached_models)

        url, _ = self._resolve_settings()
        if not url:
            with self._lock:
                self._cached_reachable = False
                self._cached_models = []
                self._tags_loaded_at = now
            return False, []

        reachable = False
        models: list[str] = []
        try:
            resp = requests.get(f"{url}/api/tags", timeout=timeout)
            if resp.status_code == 200:
                reachable = True
                data = resp.json() or {}
                for item in data.get("models") or []:
                    name = str(item.get("name") or item.get("model") or "").strip()
                    if name:
                        models.append(name)
        except Exception:
            reachable = False
            models = []

        with self._lock:
            self._cached_reachable = reachable
            self._cached_models = models
            self._tags_loaded_at = now
        return reachable, list(models)

    def is_server_reachable(self, *, force: bool = False, timeout: float = 2.5) -> bool:
        reachable, _ = self._refresh_tags(force=force, timeout=timeout)
        return reachable

    def list_installed_models(self, *, force: bool = False, timeout: float = 2.5) -> list[str]:
        _, models = self._refresh_tags(force=force, timeout=timeout)
        return models

    def has_model(self, model: Optional[str] = None, *, force: bool = False, timeout: float = 2.5) -> bool:
        target = (model or self.model or "").strip()
        if not target:
            return False
        reachable, installed = self._refresh_tags(force=force, timeout=timeout)
        if not reachable:
            return False
        return any(_model_name_matches(name, target) for name in installed)

    def is_configured(self, *, force: bool = False) -> bool:
        """True only when Ollama is reachable AND the target embed model is installed."""
        return self.has_model(force=force)

    def is_pull_in_progress(self, model: Optional[str] = None) -> bool:
        target = (model or self.model or "").strip().lower()
        with self._lock:
            return target in self._pulling_models

    def pull_model(
        self,
        model: Optional[str] = None,
        *,
        blocking: bool = False,
        timeout_s: float = 600.0,
    ) -> tuple[bool, str]:
        """Download an Ollama embedding model via ``POST /api/pull``."""
        url, default_model = self._resolve_settings()
        target = (model or default_model or OLLAMA_DEFAULT_MODEL).strip()
        if not url:
            return False, "Ollama base_url belum dikonfigurasi."

        if not blocking:
            key = target.lower()
            with self._lock:
                if key in self._pulling_models:
                    return True, f"Model '{target}' sedang diunduh di latar belakang."
                self._pulling_models.add(key)

            def _worker():
                try:
                    logger.info("Ollama embed auto-pull started: %s (%s)", target, url)
                    resp = requests.post(
                        f"{url}/api/pull",
                        json={"model": target, "stream": False},
                        timeout=timeout_s,
                    )
                    if resp.status_code == 200:
                        logger.info("Ollama embed auto-pull completed: %s", target)
                    else:
                        logger.warning(
                            "Ollama embed auto-pull failed (%s): %s",
                            resp.status_code,
                            resp.text[:300],
                        )
                except Exception as exc:
                    logger.warning("Ollama embed auto-pull error for %s: %s", target, exc)
                finally:
                    with self._lock:
                        self._pulling_models.discard(key)
                        self._tags_loaded_at = 0.0

            thread = threading.Thread(
                target=_worker,
                name=f"ollama-pull-{model_slug(target)}",
                daemon=True,
            )
            thread.start()
            return True, f"Pengunduhan model '{target}' dimulai di latar belakang."

        # Blocking pull (e.g. triggered after admin confirmation)
        key = target.lower()
        with self._lock:
            self._pulling_models.add(key)
        try:
            logger.info("Ollama embed blocking pull started: %s (%s)", target, url)
            resp = requests.post(
                f"{url}/api/pull",
                json={"model": target, "stream": False},
                timeout=timeout_s,
            )
            if resp.status_code != 200:
                detail = resp.text[:300]
                return False, f"Gagal mengunduh model Ollama '{target}' (HTTP {resp.status_code}): {detail}"
            self.invalidate_cache()
            return True, f"Model Ollama '{target}' berhasil diunduh."
        except Exception as exc:
            return False, f"Gagal terhubung ke Ollama saat mengunduh '{target}': {exc}"
        finally:
            with self._lock:
                self._pulling_models.discard(key)
                self._tags_loaded_at = 0.0

    def _post_embed_batch(self, batch: list[str]) -> list[list[float]]:
        url, model = self._resolve_settings()
        if not url:
            raise TextEmbeddingError("Ollama base_url not configured", kind="unconfigured", provider=PROVIDER_OLLAMA)

        endpoint = f"{url}/api/embed"
        payload: dict[str, Any] = {
            "model": model,
            "input": batch,
            "truncate": True,
        }
        # Only pass dimensions for Matryoshka-capable models (embeddinggemma*);
        # other models like nomic-embed-text use their native dimension.
        if "gemma" in model.lower() and self.dimensions > 0:
            payload["dimensions"] = self.dimensions

        try:
            resp = requests.post(endpoint, json=payload, timeout=self._timeout_s)
        except requests.RequestException as exc:
            raise TextEmbeddingError(
                f"Ollama unreachable at {url}: {exc}",
                kind="unavailable",
                provider=PROVIDER_OLLAMA,
            ) from exc

        if resp.status_code == 400 and "dimensions" in payload and "dimension" in resp.text.lower():
            payload.pop("dimensions", None)
            try:
                resp = requests.post(endpoint, json=payload, timeout=self._timeout_s)
            except requests.RequestException as exc:
                raise TextEmbeddingError(
                    f"Ollama unreachable at {url}: {exc}",
                    kind="unavailable",
                    provider=PROVIDER_OLLAMA,
                ) from exc

        if resp.status_code == 404 or "not found" in resp.text.lower():
            # Trigger non-blocking pull if auto-pull is enabled, while letting
            # callers fall back to OpenAI/NVIDIA immediately.
            if _env_bool("OLLAMA_AUTO_PULL_EMBED", True):
                self.pull_model(model=model, blocking=False)
            self.invalidate_cache()
            raise TextEmbeddingError(
                f"Ollama embed model '{model}' not installed yet (HTTP {resp.status_code}).",
                kind="unavailable",
                provider=PROVIDER_OLLAMA,
            )

        if resp.status_code != 200:
            raise TextEmbeddingError(
                f"Ollama /api/embed failed (HTTP {resp.status_code}): {resp.text[:300]}",
                kind="unavailable",
                provider=PROVIDER_OLLAMA,
            )

        data = resp.json() or {}
        embeddings = data.get("embeddings")
        if not isinstance(embeddings, list) or len(embeddings) != len(batch):
            raise TextEmbeddingError(
                f"Unexpected Ollama /api/embed response length for model '{model}'.",
                kind="invalid",
                provider=PROVIDER_OLLAMA,
            )

        return [_l2_normalize(vec) for vec in embeddings]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        clean = [str(t or "").strip() or " " for t in texts]
        vectors: list[list[float]] = []
        for idx in range(0, len(clean), self._batch_size):
            batch = clean[idx : idx + self._batch_size]
            vectors.extend(self._post_embed_batch(batch))
        return vectors

    def embed_query(self, text: str) -> list[float]:
        vecs = self.embed_documents([str(text or "").strip() or " "])
        return vecs[0]


# ---------------------------------------------------------------------------
# Dynamic OpenAI Embeddings
# ---------------------------------------------------------------------------

class DynamicOpenAIEmbeddings(Embeddings):
    """TTL-cached OpenAI text embeddings that reload credentials from Mongo/env."""

    provider_name = PROVIDER_OPENAI

    def __init__(
        self,
        *,
        config_loader: Optional[Callable[[], Any]] = None,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
        base_url: Optional[str] = None,
    ):
        self._config_loader = config_loader
        self._explicit_api_key = (api_key or "").strip()
        self._explicit_model = (model or "").strip()
        self._explicit_base_url = (base_url or "").strip()
        self._lock = threading.Lock()
        self._cached_key: str = ""
        self._cached_model: str = OPENAI_DEFAULT_MODEL
        self._cached_base_url: str = ""
        self._cached_client: Optional[OpenAIEmbeddings] = None
        self._loaded_at: float = 0.0

    def invalidate_cache(self) -> None:
        with self._lock:
            self._loaded_at = 0.0
            self._cached_client = None

    def _resolve_settings(self) -> tuple[str, str, str]:
        now = time.monotonic()
        with self._lock:
            if self._loaded_at > 0.0 and (now - self._loaded_at) < _CONFIG_TTL_S:
                return self._cached_key, self._cached_model, self._cached_base_url

        env_key = (os.getenv("OPENAI_API_KEY") or "").strip()
        env_model = (os.getenv("OPENAI_EMBED_MODEL") or "").strip()
        env_base_url = (os.getenv("OPENAI_BASE_URL") or "").strip()
        db_key = ""
        db_model = ""
        db_base_url = ""
        if self._config_loader is not None or not (self._explicit_api_key and self._explicit_model):
            cfg = self._config_loader() if self._config_loader else _safe_load_config()
            if cfg is not None:
                try:
                    oa = cfg.get_openai_config()
                    db_key = str(getattr(oa, "embed_api_key", "") or getattr(oa, "api_key", "") or "").strip()
                    db_model = str(getattr(oa, "embed_model", "") or "").strip()
                    db_base_url = str(getattr(oa, "base_url", "") or "").strip()
                except Exception as exc:
                    logger.debug("DynamicOpenAIEmbeddings: failed reading openai config: %s", exc)
                try:
                    agent_cfg = cfg.get_agent_model_config()
                    embed_slot = getattr(agent_cfg, "embed_model", None)
                    if (
                        embed_slot is not None
                        and str(getattr(embed_slot, "agent_provider", "")).strip().lower() == PROVIDER_OPENAI
                    ):
                        slot_model = str(getattr(embed_slot, "agent_model", "") or "").strip()
                        if slot_model and slot_model.lower() != "default":
                            db_model = slot_model
                except Exception:
                    pass

        key = self._explicit_api_key or db_key or env_key
        model = self._explicit_model or db_model or env_model or OPENAI_DEFAULT_MODEL
        base_url = self._explicit_base_url or db_base_url or env_base_url

        with self._lock:
            if key != self._cached_key or model != self._cached_model or base_url != self._cached_base_url:
                self._cached_client = None
            self._cached_key = key
            self._cached_model = model
            self._cached_base_url = base_url
            self._loaded_at = now
        return key, model, base_url

    @property
    def model(self) -> str:
        return self._resolve_settings()[1]

    @property
    def dimensions(self) -> int:
        return _KNOWN_MODEL_DIMS.get(self.model.lower(), 1536)

    def is_configured(self, *, force: bool = False) -> bool:
        if force:
            self.invalidate_cache()
        key, _, _ = self._resolve_settings()
        return bool(key)

    def _get_client(self) -> OpenAIEmbeddings:
        key, model, base_url = self._resolve_settings()
        if not key:
            raise TextEmbeddingError(
                "OpenAI API key is not configured.",
                kind="unconfigured",
                provider=PROVIDER_OPENAI,
            )
        with self._lock:
            if self._cached_client is None:
                kwargs: dict[str, Any] = {"model": model, "api_key": key}
                if base_url:
                    kwargs["base_url"] = base_url
                self._cached_client = OpenAIEmbeddings(**kwargs)
            return self._cached_client

    def _call_with_retry(self, fn_name: str, arg: Any) -> Any:
        try:
            client = self._get_client()
            return getattr(client, fn_name)(arg)
        except TextEmbeddingError:
            raise
        except Exception as exc:
            msg = str(exc).lower()
            if "401" in msg or "authentication" in msg or "invalid_api_key" in msg:
                self.invalidate_cache()
                try:
                    client = self._get_client()
                    return getattr(client, fn_name)(arg)
                except Exception as retry_exc:
                    raise TextEmbeddingError(
                        f"OpenAI embedding auth failed: {retry_exc}",
                        kind="unavailable",
                        provider=PROVIDER_OPENAI,
                    ) from retry_exc
            raise TextEmbeddingError(
                f"OpenAI embedding failed: {exc}",
                kind="unavailable",
                provider=PROVIDER_OPENAI,
            ) from exc

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        raw = self._call_with_retry("embed_documents", [str(t or "").strip() or " " for t in texts])
        return [_l2_normalize(vec) for vec in raw]

    def embed_query(self, text: str) -> list[float]:
        raw = self._call_with_retry("embed_query", str(text or "").strip() or " ")
        return _l2_normalize(raw)


# ---------------------------------------------------------------------------
# NVIDIA NIM Text Embeddings
# ---------------------------------------------------------------------------

class NvidiaTextEmbeddings(Embeddings):
    """NVIDIA NIM ``/v1/embeddings`` text embedder (e.g. ``nvidia/nemotron-3.5-embed-1b``).

    Distinguishes asymmetric ``input_type="passage"`` (indexing) and
    ``input_type="query"`` (search), L2-normalizes outputs, and reads API key
    and model dynamically from Mongo ``manager_bot_config`` / ``NVIDIA_API_KEY``.
    """

    provider_name = PROVIDER_NVIDIA

    def __init__(
        self,
        *,
        config_loader: Optional[Callable[[], Any]] = None,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
        dimensions: Optional[int] = None,
        batch_size: int = 32,
        timeout_s: float = 45.0,
    ):
        self._config_loader = config_loader
        self._explicit_api_key = (api_key or "").strip()
        self._explicit_model = (model or "").strip()
        self._explicit_dimensions = dimensions
        self._batch_size = max(1, int(batch_size))
        self._timeout_s = float(timeout_s)
        self._lock = threading.Lock()
        self._cached_key: str = ""
        self._cached_model: str = NVIDIA_DEFAULT_MODEL
        self._loaded_at: float = 0.0

    def invalidate_cache(self) -> None:
        with self._lock:
            self._loaded_at = 0.0

    def _resolve_settings(self) -> tuple[str, str]:
        now = time.monotonic()
        with self._lock:
            if self._loaded_at > 0.0 and (now - self._loaded_at) < _CONFIG_TTL_S:
                return self._cached_key, self._cached_model

        env_key = (os.getenv("NVIDIA_API_KEY") or "").strip()
        env_model = (os.getenv("NVIDIA_EMBED_MODEL") or "").strip()
        db_key = ""
        db_model = ""
        if self._config_loader is not None or not (self._explicit_api_key and self._explicit_model):
            cfg = self._config_loader() if self._config_loader else _safe_load_config()
            if cfg is not None:
                try:
                    nv = cfg.get_nvidia_config()
                    db_key = str(getattr(nv, "embed_api_key", "") or getattr(nv, "api_key", "") or "").strip()
                    db_model = str(getattr(nv, "embed_model", "") or "").strip()
                except Exception as exc:
                    logger.debug("NvidiaTextEmbeddings: failed reading nvidia config: %s", exc)
                try:
                    agent_cfg = cfg.get_agent_model_config()
                    embed_slot = getattr(agent_cfg, "embed_model", None)
                    if (
                        embed_slot is not None
                        and str(getattr(embed_slot, "agent_provider", "")).strip().lower() == PROVIDER_NVIDIA
                    ):
                        slot_model = str(getattr(embed_slot, "agent_model", "") or "").strip()
                        if slot_model and slot_model.lower() != "default":
                            db_model = slot_model
                except Exception:
                    pass

        key = self._explicit_api_key or db_key or env_key
        model = self._explicit_model or db_model or env_model or NVIDIA_DEFAULT_MODEL

        with self._lock:
            self._cached_key = key
            self._cached_model = model
            self._loaded_at = now
        return key, model

    @property
    def model(self) -> str:
        return self._resolve_settings()[1]

    @property
    def dimensions(self) -> int:
        if self._explicit_dimensions:
            return int(self._explicit_dimensions)
        return _KNOWN_MODEL_DIMS.get(self.model.lower(), NVIDIA_DEFAULT_DIMENSIONS)

    def is_configured(self, *, force: bool = False) -> bool:
        if force:
            self.invalidate_cache()
        key, _ = self._resolve_settings()
        return bool(key)

    def _post_batch(self, batch: list[str], *, input_type: str) -> list[list[float]]:
        key, model = self._resolve_settings()
        if not key:
            raise TextEmbeddingError(
                "NVIDIA API key is not configured.",
                kind="unconfigured",
                provider=PROVIDER_NVIDIA,
            )

        headers = {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        payload: dict[str, Any] = {
            "input": batch,
            "model": model,
            "input_type": input_type,
            "encoding_format": "float",
            "truncate": "END",
        }
        if "nemotron" in model.lower():
            payload["modality"] = "text"
            if self.dimensions > 0:
                payload["dimensions"] = self.dimensions

        try:
            resp = requests.post(NVIDIA_EMBED_URL, headers=headers, json=payload, timeout=self._timeout_s)
        except requests.RequestException as exc:
            raise TextEmbeddingError(
                f"NVIDIA embedding request failed: {exc}",
                kind="unavailable",
                provider=PROVIDER_NVIDIA,
            ) from exc

        if resp.status_code in (400, 422) and ("modality" in payload or "dimensions" in payload):
            payload.pop("modality", None)
            payload.pop("dimensions", None)
            try:
                resp = requests.post(NVIDIA_EMBED_URL, headers=headers, json=payload, timeout=self._timeout_s)
            except requests.RequestException as exc:
                raise TextEmbeddingError(
                    f"NVIDIA embedding request failed: {exc}",
                    kind="unavailable",
                    provider=PROVIDER_NVIDIA,
                ) from exc

        if resp.status_code != 200:
            raise TextEmbeddingError(
                f"NVIDIA embedding HTTP {resp.status_code}: {resp.text[:300]}",
                kind="unavailable",
                provider=PROVIDER_NVIDIA,
            )

        data = resp.json() or {}
        items = sorted(data.get("data") or [], key=lambda item: item.get("index", 0))
        if len(items) != len(batch):
            raise TextEmbeddingError(
                f"NVIDIA embedding returned {len(items)} vectors for {len(batch)} inputs.",
                kind="invalid",
                provider=PROVIDER_NVIDIA,
            )
        return [_l2_normalize(item["embedding"]) for item in items]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        clean = [str(t or "").strip() or " " for t in texts]
        vectors: list[list[float]] = []
        for idx in range(0, len(clean), self._batch_size):
            batch = clean[idx : idx + self._batch_size]
            vectors.extend(self._post_batch(batch, input_type="passage"))
        return vectors

    def embed_query(self, text: str) -> list[float]:
        vecs = self._post_batch([str(text or "").strip() or " "], input_type="query")
        return vecs[0]


# ---------------------------------------------------------------------------
# Factory, Order Resolution, Auto-Pull, & Readiness Helpers
# ---------------------------------------------------------------------------

def resolve_provider_order(config: Any = None, *, allow_new_connection: bool = True) -> tuple[str, ...]:
    """Return embedding provider priority order (Ollama is default)."""
    preferred = PROVIDER_OLLAMA
    cfg = _safe_load_config(config, allow_new_connection=allow_new_connection)
    if cfg is not None:
        try:
            agent_cfg = cfg.get_agent_model_config()
            embed_slot = getattr(agent_cfg, "embed_model", None)
            candidate = str(getattr(embed_slot, "agent_provider", "") or "").strip().lower()
            if candidate in TEXT_PROVIDER_ORDER:
                preferred = candidate
        except Exception:
            pass
    ordered = [preferred] + [p for p in TEXT_PROVIDER_ORDER if p != preferred]
    return tuple(ordered)


def default_text_embedders(config: Any = None) -> dict[str, Embeddings]:
    """Instantiate all three multi-provider text embedders."""
    loader = (lambda: config) if config is not None else None
    return {
        PROVIDER_OLLAMA: OllamaTextEmbeddings(config_loader=loader),
        PROVIDER_OPENAI: DynamicOpenAIEmbeddings(config_loader=loader),
        PROVIDER_NVIDIA: NvidiaTextEmbeddings(config_loader=loader),
    }


def check_embed_readiness(
    embedders: Optional[dict[str, Any]] = None,
    *,
    config: Any = None,
    force: bool = True,
) -> dict[str, Any]:
    """Inspect readiness across Ollama, OpenAI, and NVIDIA embedding providers."""
    allow_conn = config is not None or embedders is None
    emb = embedders or default_text_embedders(config=config)
    order = resolve_provider_order(config=config, allow_new_connection=allow_conn)

    ollama: Any = emb[PROVIDER_OLLAMA]
    openai_emb: Any = emb[PROVIDER_OPENAI]
    nvidia_emb: Any = emb[PROVIDER_NVIDIA]

    if callable(getattr(ollama, "is_server_reachable", None)):
        ollama_reachable = bool(ollama.is_server_reachable(force=force))
        ollama_model = getattr(ollama, "model", OLLAMA_DEFAULT_MODEL)
        ollama_installed = bool(ollama.has_model(ollama_model, force=False)) if ollama_reachable else False
        ollama_pulling = bool(ollama.is_pull_in_progress(ollama_model))
        ollama_base_url = getattr(ollama, "base_url", "")
    else:
        ollama_installed = bool(ollama.is_configured(force=force))
        ollama_reachable = ollama_installed
        ollama_model = getattr(ollama, "model", OLLAMA_DEFAULT_MODEL)
        ollama_pulling = False
        ollama_base_url = getattr(ollama, "base_url", "")

    openai_ready = bool(openai_emb.is_configured(force=force))
    nvidia_ready = bool(nvidia_emb.is_configured(force=force))

    status_by_provider = {
        PROVIDER_OLLAMA: {
            "ready": ollama_installed,
            "reachable": ollama_reachable,
            "model": ollama_model,
            "model_installed": ollama_installed,
            "pulling": ollama_pulling,
            "base_url": ollama_base_url,
        },
        PROVIDER_OPENAI: {
            "ready": openai_ready,
            "model": getattr(openai_emb, "model", OPENAI_DEFAULT_MODEL),
        },
        PROVIDER_NVIDIA: {
            "ready": nvidia_ready,
            "model": getattr(nvidia_emb, "model", NVIDIA_DEFAULT_MODEL),
        },
    }

    active_providers = [p for p in order if status_by_provider[p]["ready"]]
    any_ready = len(active_providers) > 0

    if not any_ready:
        if ollama_reachable:
            prompt_message = (
                f"⚠️ Model embedding belum tersedia (OpenAI/NVIDIA belum dikonfigurasi dan model Ollama "
                f"`{ollama_model}` belum diunduh).\n\n"
                f"Apakah admin setuju saya mengunduh model embedding Ollama `{ollama_model}` dan "
                f"mengaktifkannya otomatis sebagai default? (Jawab *ya*/*setuju* atau *tidak*/*batal*)\n\n"
                f"Alternatif lain: atur provider cloud dengan `/openai-config`, `/nvidia-config`, "
                f"atau `/agent-model-config embed [ollama|openai|nvidia] [model]`."
            )
        else:
            prompt_message = (
                f"⚠️ Belum ada model embedding yang siap digunakan.\n"
                f"• Ollama ({ollama.base_url}) tidak dapat dijangkau dan model `{ollama_model}` belum tersedia.\n"
                f"• OpenAI dan NVIDIA API key belum dikonfigurasi.\n\n"
                f"Jalankan Ollama lalu ketik *ya*/*setuju* (khusus admin) agar bot mengunduh `{ollama_model}` otomatis, "
                f"atau atur API key dengan `/openai-config` / `/nvidia-config`."
            )
    else:
        prompt_message = ""

    return {
        "any_ready": any_ready,
        "preferred_order": list(order),
        "active_providers": active_providers,
        "providers": status_by_provider,
        "ollama_model": ollama_model,
        "ollama_reachable": ollama_reachable,
        "prompt_message": prompt_message,
    }


def ensure_default_ollama_embed_model(
    *,
    blocking: bool = False,
    config: Any = None,
    embedder: Optional[OllamaTextEmbeddings] = None,
) -> tuple[bool, str]:
    """Ensure the default small Ollama embedding model is downloaded on startup.

    Controlled by ``OLLAMA_AUTO_PULL_EMBED`` (default ``true``). Fails safely
    when Ollama is unreachable so API startup is never blocked.
    """
    if not _env_bool("OLLAMA_AUTO_PULL_EMBED", True):
        return False, "OLLAMA_AUTO_PULL_EMBED disabled."

    ollama = embedder or OllamaTextEmbeddings(config_loader=((lambda: config) if config is not None else None))
    if not ollama.is_server_reachable(force=True, timeout=2.0):
        return False, f"Ollama tidak terjangkau di {ollama.base_url}; skip auto-pull embed model."

    target_model = ollama.model
    if ollama.has_model(target_model, force=False):
        return True, f"Ollama embed model '{target_model}' sudah tersedia."

    return ollama.pull_model(model=target_model, blocking=blocking)


def download_and_activate_ollama_embed(
    model: Optional[str] = None,
    *,
    config: Any = None,
    embedder: Optional[OllamaTextEmbeddings] = None,
) -> tuple[bool, str]:
    """Download Ollama embed model (blocking) and persist Ollama as active embed provider."""
    cfg = _safe_load_config(config)
    ollama = embedder or OllamaTextEmbeddings(config_loader=((lambda: cfg) if cfg is not None else None))
    target_model = (model or ollama.model or OLLAMA_DEFAULT_MODEL).strip()

    if not ollama.is_server_reachable(force=True, timeout=3.0):
        return (
            False,
            f"Server Ollama tidak dapat dijangkau di `{ollama.base_url}`. "
            f"Pastikan service Ollama aktif, atau gunakan `/openai-config` / `/nvidia-config`.",
        )

    ok, detail = ollama.pull_model(model=target_model, blocking=True)
    if not ok:
        return False, detail

    if cfg is not None:
        try:
            cfg.update_ollama_embed_config(embed_model=target_model)
            cfg.update_agent_embed_config(provider=PROVIDER_OLLAMA, model=target_model)
        except Exception as exc:
            logger.warning("Failed persisting Ollama embed config after pull: %s", exc)
            return True, (
                f"✅ Model Ollama `{target_model}` berhasil diunduh, namun penyimpanan config ke DB gagal: {exc}"
            )

    ollama.invalidate_cache()
    return (
        True,
        f"✅ Model embedding Ollama `{target_model}` berhasil diunduh dan diaktifkan otomatis sebagai default!",
    )
