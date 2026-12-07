"""Neutral KB chunk store, isolated per-provider vector spaces, dual-space RRF
search with synchronous fallback, and background backfill worker.

Design adapted from multi-provider KB indexing:
* Neutral source-of-truth collection: ``kb_chunks_<collection_name>`` (no vectors).
* Isolated per-provider/model vector spaces so dimensions never mix:
  - OpenAI default (``text-embedding-3-small``) keeps using ``<collection_name>``
    for backward compatibility with existing vectors.
  - Ollama (default), NVIDIA, and non-default OpenAI models use
    ``kb_vec_<collection_name>_<provider>_<model_slug>``.
* Works identically on both MongoDB Community Edition and MongoDB Atlas using
  NumPy cosine similarity (:class:`LocalVectorSpace`).
* Synchronous fallback on upload and retrieval + background :class:`KBIndexWorker`
  to backfill secondary providers automatically whenever they become available.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

import numpy as np
from langchain_core.documents import Document
from pymongo import UpdateOne

from backend.application.ingestion.text_embedding import (
    OPENAI_DEFAULT_MODEL,
    PROVIDER_NVIDIA,
    PROVIDER_OLLAMA,
    PROVIDER_OPENAI,
    TEXT_PROVIDER_ORDER,
    EmbeddingNotReadyError,
    TextEmbeddingError,
    check_embed_readiness,
    default_text_embedders,
    is_embedding_error,
    model_slug,
    resolve_provider_order,
)
from backend.infrastructure.database.database import MongoDB

logger = logging.getLogger("uvicorn.error")

STATUS_DONE = "done"
STATUS_PENDING = "pending"

RRF_K = 60

#: Per-provider raw-cosine calibration floors mapping ``low..high`` linearly
#: onto relevance ``0.50..1.00`` (aligned with OpenAI's ``(cosine + 1) / 2``).
RAG_FLOORS: dict[str, tuple[float, float]] = {
    PROVIDER_OLLAMA: (
        float(os.getenv("KB_RAG_OLLAMA_FLOOR", "0.58")),
        float(os.getenv("KB_RAG_OLLAMA_HIGH", "0.82")),
    ),
    PROVIDER_NVIDIA: (
        float(os.getenv("KB_RAG_NVIDIA_FLOOR", "0.18")),
        float(os.getenv("KB_RAG_NVIDIA_HIGH", "0.48")),
    ),
}

_BACKOFF_SCHEDULE_S = (30.0, 120.0, 600.0, 3600.0)
_LEASE_DURATION_S = float(os.getenv("KB_INDEX_LEASE_S", "300.0"))
_WORKER_SWEEP_INTERVAL_S = float(os.getenv("KB_INDEX_SWEEP_INTERVAL_S", "90.0"))
_WORKER_STARTUP_DELAY_S = float(os.getenv("KB_INDEX_STARTUP_DELAY_S", "15.0"))

_RESERVED_VECTOR_DOC_FIELDS = {"_id", "text", "embedding", "metadata"}


def compute_chunk_key(ingest_batch_id: str, source: str, chunk_index: int) -> str:
    raw = f"{ingest_batch_id}|{source}|{chunk_index}".encode("utf-8")
    return hashlib.sha1(raw).hexdigest()


def relevance(provider: str, raw_cosine: float) -> float:
    """Map raw cosine similarity onto a unified ``0.0..1.0`` relevance scale."""
    cos = float(raw_cosine)
    if provider == PROVIDER_OPENAI:
        return max(0.0, min(1.0, (cos + 1.0) / 2.0))
    lo, hi = RAG_FLOORS.get(provider, (0.40, 0.80))
    if cos < lo:
        if lo <= 0:
            return 0.0
        return max(0.0, 0.5 * (cos / lo))
    if hi <= lo:
        return 1.0
    mapped = 0.5 + 0.5 * ((cos - lo) / (hi - lo))
    return max(0.0, min(1.0, mapped))


def _hit_key(doc: Document) -> tuple:
    md = doc.metadata or {}
    key = md.get("chunk_key")
    if key:
        return ("k", str(key))
    return (
        "s",
        str(md.get("source") or ""),
        md.get("chunk_index"),
        (doc.page_content or "")[:120],
    )


def fuse_text_hits(
    lists: list[list[tuple[Document, float]]],
    spaces: list[str],
    k: int,
) -> list[tuple[Document, float]]:
    """Reciprocal Rank Fusion across multiple provider vector spaces."""
    fused: dict[tuple, dict[str, Any]] = {}
    for space, hits in zip(spaces, lists):
        for rank, (doc, score) in enumerate(hits, start=1):
            key = _hit_key(doc)
            entry = fused.get(key)
            rrf_delta = 1.0 / (RRF_K + rank)
            if entry is None:
                md = dict(doc.metadata or {})
                entry = {
                    "doc": Document(page_content=doc.page_content, metadata=md),
                    "rrf": rrf_delta,
                    "score": float(score),
                    "spaces": [space],
                }
                fused[key] = entry
            else:
                entry["rrf"] += rrf_delta
                if float(score) > entry["score"]:
                    entry["score"] = float(score)
                if space not in entry["spaces"]:
                    entry["spaces"].append(space)

    ranked = sorted(
        fused.values(),
        key=lambda item: (item["rrf"], item["score"]),
        reverse=True,
    )
    results: list[tuple[Document, float]] = []
    for item in ranked[:k]:
        doc: Document = item["doc"]
        doc.metadata["embedding_space"] = "+".join(item["spaces"])
        results.append((doc, item["score"]))
    return results


# ---------------------------------------------------------------------------
# Local NumPy-backed MongoDB Vector Space
# ---------------------------------------------------------------------------

class LocalVectorSpace:
    """MongoDB collection storing text + dense embeddings with NumPy cosine search.

    Works on both MongoDB Community Edition and Atlas without requiring Atlas
    Search indexes.
    """

    def __init__(self, collection: Any, *, space_name: str):
        self.collection = collection
        self.space_name = space_name

    def upsert_vectors(
        self,
        docs: list[Document],
        vectors: list[list[float]],
    ) -> int:
        if not docs or not vectors:
            return 0
        if len(docs) != len(vectors):
            raise ValueError(f"Mismatched docs ({len(docs)}) and vectors ({len(vectors)})")

        ops = []
        for doc, vec in zip(docs, vectors):
            md = dict(doc.metadata or {})
            chunk_key = str(md.get("chunk_key") or "")
            if not chunk_key:
                chunk_key = compute_chunk_key(
                    str(md.get("ingest_batch_id") or "default"),
                    str(md.get("source") or "unknown"),
                    int(md.get("chunk_index") or 0),
                )
                md["chunk_key"] = chunk_key

            record: dict[str, Any] = {
                "text": doc.page_content,
                "embedding": [float(x) for x in vec],
                "metadata": md,
                "chunk_key": chunk_key,
            }
            # Promote scalar metadata fields to top level so filters on
            # source / document_key / category / thread_id / user_number work.
            for mk, mv in md.items():
                if mk not in _RESERVED_VECTOR_DOC_FIELDS and mk != "chunk_key":
                    record[mk] = mv

            ops.append(
                UpdateOne(
                    {"chunk_key": chunk_key},
                    {"$set": record},
                    upsert=True,
                )
            )

        if ops:
            self.collection.bulk_write(ops, ordered=False)
        return len(ops)

    def search_by_vector(
        self,
        query_vector: list[float],
        *,
        k: int = 4,
        pre_filter: Optional[dict[str, Any]] = None,
    ) -> list[tuple[Document, float]]:
        q = np.asarray(query_vector, dtype=np.float32)
        q_norm = float(np.linalg.norm(q))
        if q.size == 0 or q_norm == 0.0:
            return []

        mongo_filter: dict[str, Any] = {"embedding": {"$exists": True, "$type": "array"}}
        if pre_filter:
            mongo_filter.update(pre_filter)

        cursor = self.collection.find(mongo_filter)
        docs_list: list[Document] = []
        vectors_list: list[np.ndarray] = []
        target_dim = q.shape[0]

        for row in cursor:
            emb = row.get("embedding")
            if not isinstance(emb, list) or len(emb) != target_dim:
                continue
            text = str(row.get("text") or "")
            md = dict(row.get("metadata") or {})
            for key, val in row.items():
                if key not in _RESERVED_VECTOR_DOC_FIELDS and key not in md:
                    md[key] = val
            docs_list.append(Document(page_content=text, metadata=md))
            vectors_list.append(np.asarray(emb, dtype=np.float32))

        if not vectors_list:
            return []

        matrix = np.vstack(vectors_list)
        norms = np.linalg.norm(matrix, axis=1)
        valid_mask = norms > 0.0
        if not np.any(valid_mask):
            return []

        scores = np.zeros(len(vectors_list), dtype=np.float32)
        scores[valid_mask] = (matrix[valid_mask] @ q) / (norms[valid_mask] * q_norm)

        top_indices = np.argsort(scores)[::-1][: max(1, int(k))]
        results: list[tuple[Document, float]] = []
        for idx in top_indices:
            if not valid_mask[idx]:
                continue
            results.append((docs_list[int(idx)], float(scores[int(idx)])))
        return results

    def delete_by_filter(self, mongo_filter: dict[str, Any]) -> int:
        res = self.collection.delete_many(mongo_filter)
        return int(getattr(res, "deleted_count", 0))

    def count_by_filter(self, mongo_filter: Optional[dict[str, Any]] = None) -> int:
        query = dict(mongo_filter or {})
        query.setdefault("embedding", {"$exists": True})
        return int(self.collection.count_documents(query))

    def has_vectors(self, pre_filter: Optional[dict[str, Any]] = None) -> bool:
        query = dict(pre_filter or {})
        query["embedding"] = {"$exists": True}
        return self.collection.find_one(query, {"_id": 1}) is not None


# ---------------------------------------------------------------------------
# Multi-provider KB Chunk Index
# ---------------------------------------------------------------------------

class KBChunkIndex:
    """Manages neutral chunk storage + isolated per-provider vector spaces."""

    def __init__(
        self,
        collection_name: str,
        *,
        db_getter: Optional[Callable[[str], Any]] = None,
        config: Any = None,
        embedders: Optional[dict[str, Any]] = None,
    ):
        self.collection_name = collection_name
        self._db_getter = db_getter or MongoDB.get_collection
        self._config = config
        self.embedders = embedders or default_text_embedders(config=config)
        self.chunks_collection = self._db_getter(f"{MongoDB.KB_CHUNKS_PREFIX}{collection_name}")
        self.legacy_collection = self._db_getter(collection_name)
        self._spaces_lock = threading.Lock()
        self._spaces: dict[tuple[str, str], LocalVectorSpace] = {}

    def space_collection_name(self, provider: str, model: Optional[str] = None) -> str:
        mdl = (model or getattr(self.embedders[provider], "model", "default") or "default").strip()
        # Preserve backward compatibility for existing OpenAI text-embedding-3-small vectors
        if provider == PROVIDER_OPENAI and mdl.lower() == OPENAI_DEFAULT_MODEL.lower():
            return self.collection_name
        return f"{MongoDB.KB_VECTOR_PREFIX}{self.collection_name}_{provider}_{model_slug(mdl)}"

    def get_space(self, provider: str, model: Optional[str] = None) -> LocalVectorSpace:
        mdl = (model or getattr(self.embedders[provider], "model", "default") or "default").strip()
        cache_key = (provider, mdl)
        with self._spaces_lock:
            space = self._spaces.get(cache_key)
            if space is None:
                col_name = self.space_collection_name(provider, mdl)
                space = LocalVectorSpace(self._db_getter(col_name), space_name=col_name)
                self._spaces[cache_key] = space
            return space

    def _all_known_spaces(self) -> list[LocalVectorSpace]:
        spaces: dict[str, LocalVectorSpace] = {}
        for provider in TEXT_PROVIDER_ORDER:
            sp = self.get_space(provider)
            spaces[sp.space_name] = sp
        with self._spaces_lock:
            for sp in self._spaces.values():
                spaces[sp.space_name] = sp
        # Also include legacy collection if not already listed
        if self.collection_name not in spaces:
            spaces[self.collection_name] = LocalVectorSpace(
                self.legacy_collection,
                space_name=self.collection_name,
            )
        return list(spaces.values())

    def record_chunks(
        self,
        chunks: list[Document],
        *,
        embedded_provider: Optional[str] = None,
        embedded_model: Optional[str] = None,
    ) -> int:
        """Persist chunks to the neutral ``kb_chunks_<collection>`` collection."""
        if not chunks:
            return 0
        now = datetime.now(timezone.utc)
        ops = []
        for idx, chunk in enumerate(chunks):
            md = dict(chunk.metadata or {})
            chunk_key = str(md.get("chunk_key") or "")
            if not chunk_key:
                chunk_key = compute_chunk_key(
                    str(md.get("ingest_batch_id") or "default"),
                    str(md.get("source") or "unknown"),
                    int(md.get("chunk_index", idx)),
                )
                md["chunk_key"] = chunk_key
                chunk.metadata["chunk_key"] = chunk_key

            providers_state: dict[str, Any] = {}
            for p in TEXT_PROVIDER_ORDER:
                if p == embedded_provider:
                    providers_state[p] = {
                        "status": STATUS_DONE,
                        "model": embedded_model or getattr(self.embedders[p], "model", ""),
                        "attempts": 0,
                        "updated_at": now,
                        "next_retry_at": None,
                        "lease_until": None,
                        "lease_token": None,
                        "last_error": None,
                    }
                else:
                    providers_state[p] = {
                        "status": STATUS_PENDING,
                        "model": getattr(self.embedders[p], "model", ""),
                        "attempts": 0,
                        "updated_at": now,
                        "next_retry_at": now,
                        "lease_until": None,
                        "lease_token": None,
                        "last_error": None,
                    }

            record: dict[str, Any] = {
                "chunk_key": chunk_key,
                "text": chunk.page_content,
                "metadata": md,
                "providers": providers_state,
                "updated_at": now,
            }
            for mk, mv in md.items():
                if mk not in {"_id", "text", "metadata", "providers", "updated_at", "chunk_key"}:
                    record[mk] = mv

            ops.append(
                UpdateOne(
                    {"_id": chunk_key},
                    {"$set": record},
                    upsert=True,
                )
            )

        if ops:
            self.chunks_collection.bulk_write(ops, ordered=False)
        return len(ops)

    def embed_with_fallback(
        self,
        chunks: list[Document],
        *,
        preferred_order: Optional[tuple[str, ...]] = None,
    ) -> tuple[str, str, int, list[str]]:
        """Embed chunks with primary provider, falling back synchronously if needed.

        Returns ``(provider_used, model_used, dimensions, warnings)``.
        Raises :class:`EmbeddingNotReadyError` if no provider is configured/ready.
        """
        if not chunks:
            return "", "", 0, []

        order = preferred_order or resolve_provider_order(
            config=self._config,
            allow_new_connection=(self._config is not None),
        )
        warnings: list[str] = []
        texts = [doc.page_content for doc in chunks]

        # Ensure every chunk carries a stable chunk_key
        for idx, doc in enumerate(chunks):
            if not doc.metadata.get("chunk_key"):
                doc.metadata["chunk_key"] = compute_chunk_key(
                    str(doc.metadata.get("ingest_batch_id") or "default"),
                    str(doc.metadata.get("source") or "unknown"),
                    int(doc.metadata.get("chunk_index", idx)),
                )

        attempted_any = False
        for provider in order:
            embedder = self.embedders.get(provider)
            if embedder is None:
                continue
            if not embedder.is_configured():
                continue

            attempted_any = True
            model_name = getattr(embedder, "model", "default")
            try:
                vectors = embedder.embed_documents(texts)
                dims = len(vectors[0]) if vectors else getattr(embedder, "dimensions", 0)
                for doc in chunks:
                    doc.metadata["embedding_provider"] = provider
                    doc.metadata["embedding_model"] = model_name
                    doc.metadata["embedding_dimensions"] = dims

                space = self.get_space(provider, model_name)
                space.upsert_vectors(chunks, vectors)
                self.record_chunks(
                    chunks,
                    embedded_provider=provider,
                    embedded_model=model_name,
                )
                KBIndexWorker.get_instance().register_index(self)
                KBIndexWorker.get_instance().wake()
                return provider, model_name, dims, warnings
            except Exception as exc:
                if not is_embedding_error(exc):
                    raise
                warn_msg = f"Embedding via {provider} ({model_name}) gagal, mencoba fallback: {exc}"
                logger.warning("KBChunkIndex[%s]: %s", self.collection_name, warn_msg)
                warnings.append(warn_msg)

        readiness = check_embed_readiness(self.embedders, config=self._config, force=True)
        if not attempted_any:
            raise EmbeddingNotReadyError(
                readiness["prompt_message"],
                readiness=readiness,
                ollama_model=readiness["ollama_model"],
                ollama_reachable=readiness["ollama_reachable"],
            )
        raise EmbeddingNotReadyError(
            f"Semua provider embedding gagal: {'; '.join(warnings)}\n\n{readiness['prompt_message']}",
            readiness=readiness,
            ollama_model=readiness["ollama_model"],
            ollama_reachable=readiness["ollama_reachable"],
        )

    def _search_single_space(
        self,
        provider: str,
        query: str,
        *,
        k: int,
        pre_filter: Optional[dict[str, Any]],
    ) -> list[tuple[Document, float]]:
        embedder = self.embedders.get(provider)
        if embedder is None or not embedder.is_configured():
            return []
        model_name = getattr(embedder, "model", "default")
        space = self.get_space(provider, model_name)
        if not space.has_vectors(pre_filter=pre_filter):
            return []

        q_vec = embedder.embed_query(query)
        raw_hits = space.search_by_vector(q_vec, k=k, pre_filter=pre_filter)
        scored: list[tuple[Document, float]] = []
        for doc, raw_cos in raw_hits:
            rel = relevance(provider, raw_cos)
            doc.metadata["embedding_provider"] = provider
            doc.metadata["embedding_model"] = model_name
            doc.metadata["raw_cosine"] = round(float(raw_cos), 4)
            scored.append((doc, rel))
        return scored

    def search_hybrid(
        self,
        query: str,
        *,
        k: int = 4,
        score_threshold: float = 0.55,
        pre_filter: Optional[dict[str, Any]] = None,
        preferred_order: Optional[tuple[str, ...]] = None,
    ) -> list[tuple[Document, float]]:
        """Dual-space parallel RAG retrieval with RRF fusion + automatic fallback.

        Searches the top-priority configured space TOGETHER with the first
        available partner space that has vectors, fuses their rankings via RRF,
        and falls back cleanly if either provider fails at query time.
        """
        clean_query = str(query or "").strip()
        if not clean_query:
            return []

        order = preferred_order or resolve_provider_order(
            config=self._config,
            allow_new_connection=(self._config is not None),
        )
        candidates: list[str] = []
        for provider in order:
            embedder = self.embedders.get(provider)
            if embedder is None or not embedder.is_configured():
                continue
            model_name = getattr(embedder, "model", "default")
            space = self.get_space(provider, model_name)
            if space.has_vectors(pre_filter=pre_filter):
                candidates.append(provider)

        if not candidates:
            return []

        # Run up to 2 spaces in parallel (primary + partner), fallback to remaining if one errors
        primary_pair = candidates[:2]
        remaining = candidates[2:]
        fetch_k = max(k * 2, k + 2)

        hit_lists: list[list[tuple[Document, float]]] = []
        hit_spaces: list[str] = []

        if len(primary_pair) == 1:
            provider = primary_pair[0]
            try:
                hits = self._search_single_space(provider, clean_query, k=fetch_k, pre_filter=pre_filter)
                filtered = [(d, s) for d, s in hits if s >= score_threshold]
                if filtered:
                    hit_lists.append(filtered)
                    hit_spaces.append(provider)
            except Exception as exc:
                logger.warning("KBChunkIndex[%s] search via %s failed: %s", self.collection_name, provider, exc)
        else:
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = {
                    provider: pool.submit(
                        self._search_single_space,
                        provider,
                        clean_query,
                        k=fetch_k,
                        pre_filter=pre_filter,
                    )
                    for provider in primary_pair
                }
                for provider in primary_pair:
                    try:
                        hits = futures[provider].result()
                        filtered = [(d, s) for d, s in hits if s >= score_threshold]
                        if filtered:
                            hit_lists.append(filtered)
                            hit_spaces.append(provider)
                    except Exception as exc:
                        logger.warning(
                            "KBChunkIndex[%s] parallel search via %s failed: %s",
                            self.collection_name,
                            provider,
                            exc,
                        )

        # If both primary & partner failed or returned nothing, try remaining providers
        if not hit_lists and remaining:
            for provider in remaining:
                try:
                    hits = self._search_single_space(provider, clean_query, k=fetch_k, pre_filter=pre_filter)
                    filtered = [(d, s) for d, s in hits if s >= score_threshold]
                    if filtered:
                        hit_lists.append(filtered)
                        hit_spaces.append(provider)
                        break
                except Exception as exc:
                    logger.warning(
                        "KBChunkIndex[%s] fallback search via %s failed: %s",
                        self.collection_name,
                        provider,
                        exc,
                    )

        if not hit_lists:
            return []
        if len(hit_lists) == 1:
            space_label = hit_spaces[0]
            results = hit_lists[0][:k]
            for doc, _ in results:
                doc.metadata["embedding_space"] = space_label
            return results
        return fuse_text_hits(hit_lists, hit_spaces, k=k)

    def delete_by_filter(self, mongo_filter: dict[str, Any]) -> int:
        """Delete matching rows from neutral chunk store AND every vector space."""
        deleted_chunks = int(getattr(self.chunks_collection.delete_many(mongo_filter), "deleted_count", 0))
        deleted_vectors = 0
        for space in self._all_known_spaces():
            try:
                deleted_vectors += space.delete_by_filter(mongo_filter)
            except Exception as exc:
                logger.warning("KBChunkIndex delete_by_filter failed on %s: %s", space.space_name, exc)
        return max(deleted_chunks, deleted_vectors)

    def grep_chunks(
        self,
        patterns: list[str],
        *,
        pre_filter: Optional[dict[str, Any]] = None,
        limit: int = 6,
    ) -> list[dict[str, Any]]:
        """Regex/keyword grep over neutral chunks (falls back to legacy collection)."""
        clean_patterns = [str(p or "").strip() for p in patterns if str(p or "").strip()]
        if not clean_patterns:
            return []

        or_clauses = []
        for pat in clean_patterns[:8]:
            escaped = re.escape(pat)
            or_clauses.append({"text": {"$regex": escaped, "$options": "i"}})
            or_clauses.append({"display_name": {"$regex": escaped, "$options": "i"}})

        query: dict[str, Any] = {"$or": or_clauses}
        if pre_filter:
            query = {"$and": [pre_filter, query]}

        source_col = (
            self.chunks_collection
            if self.chunks_collection.find_one({}, {"_id": 1}) is not None
            else self.legacy_collection
        )
        hits: list[dict[str, Any]] = []
        for row in source_col.find(query).limit(max(1, int(limit))):
            md = dict(row.get("metadata") or {})
            hits.append(
                {
                    "chunk_key": row.get("chunk_key") or str(row.get("_id", "")),
                    "source": row.get("source") or md.get("source", ""),
                    "display_name": row.get("display_name") or md.get("display_name", ""),
                    "category": row.get("category") or md.get("category", "general"),
                    "chunk_index": row.get("chunk_index", md.get("chunk_index", 0)),
                    "text": str(row.get("text") or ""),
                }
            )
        return hits

    def read_chunk_window(
        self,
        source: str,
        chunk_index: int,
        *,
        radius: int = 1,
    ) -> list[dict[str, Any]]:
        """Read neighboring chunks ``[chunk_index - radius .. chunk_index + radius]``."""
        lo = max(0, int(chunk_index) - max(0, int(radius)))
        hi = int(chunk_index) + max(0, int(radius))
        query = {"source": source, "chunk_index": {"$gte": lo, "$lte": hi}}

        source_col = (
            self.chunks_collection
            if self.chunks_collection.find_one({"source": source}, {"_id": 1}) is not None
            else self.legacy_collection
        )
        rows = list(source_col.find(query).sort("chunk_index", 1))
        return [
            {
                "source": row.get("source", source),
                "chunk_index": row.get("chunk_index", 0),
                "text": str(row.get("text") or ""),
            }
            for row in rows
        ]

    def migrate_legacy_chunks(self, *, limit: int = 500) -> int:
        """Copy legacy OpenAI vector rows without a neutral ``kb_chunks`` record."""
        migrated = 0
        cursor = self.legacy_collection.find(
            {"text": {"$exists": True}},
            {"embedding": 0},
        ).limit(limit)
        now = datetime.now(timezone.utc)
        for row in cursor:
            source = str(row.get("source") or "")
            chunk_index = int(row.get("chunk_index", row.get("chunk_id", 0)) or 0)
            batch_id = str(row.get("ingest_batch_id") or "legacy")
            chunk_key = str(row.get("chunk_key") or compute_chunk_key(batch_id, source, chunk_index))
            if self.chunks_collection.find_one({"_id": chunk_key}, {"_id": 1}) is not None:
                continue

            if not row.get("chunk_key"):
                self.legacy_collection.update_one({"_id": row["_id"]}, {"$set": {"chunk_key": chunk_key}})

            md = {
                k: v
                for k, v in row.items()
                if k not in {"_id", "text", "embedding", "metadata"}
            }
            md["chunk_key"] = chunk_key
            doc = Document(page_content=str(row.get("text") or ""), metadata=md)
            self.record_chunks(
                [doc],
                embedded_provider=str(row.get("embedding_provider") or PROVIDER_OPENAI),
                embedded_model=str(row.get("embedding_model") or OPENAI_DEFAULT_MODEL),
            )
            migrated += 1
        if migrated:
            logger.info("KBChunkIndex[%s]: migrated %d legacy chunks into neutral store", self.collection_name, migrated)
        return migrated

    def embed_pending(self, provider: str, *, batch_size: int = 32) -> int:
        """Claim and backfill pending chunks for ``provider`` with Mongo lease."""
        embedder = self.embedders.get(provider)
        if embedder is None or not embedder.is_configured():
            return 0

        now = datetime.now(timezone.utc)
        lease_token = str(uuid.uuid4())
        lease_until = now + timedelta(seconds=_LEASE_DURATION_S)
        p_status = f"providers.{provider}.status"
        p_retry = f"providers.{provider}.next_retry_at"
        p_lease_until = f"providers.{provider}.lease_until"
        p_lease_token = f"providers.{provider}.lease_token"

        due_filter = {
            p_status: STATUS_PENDING,
            "$and": [
                {"$or": [{p_retry: None}, {p_retry: {"$lte": now}}]},
                {"$or": [{p_lease_until: None}, {p_lease_until: {"$lte": now}}]},
            ],
        }
        due_rows = list(self.chunks_collection.find(due_filter).limit(batch_size))
        if not due_rows:
            return 0

        claimed: list[dict[str, Any]] = []
        for row in due_rows:
            res = self.chunks_collection.update_one(
                {"_id": row["_id"], p_status: STATUS_PENDING},
                {"$set": {p_lease_until: lease_until, p_lease_token: lease_token}},
            )
            if getattr(res, "modified_count", 0) == 1:
                claimed.append(row)

        if not claimed:
            return 0

        docs = [
            Document(
                page_content=str(row.get("text") or ""),
                metadata=dict(row.get("metadata") or {"chunk_key": row["_id"]}),
            )
            for row in claimed
        ]
        model_name = getattr(embedder, "model", "default")
        try:
            vectors = embedder.embed_documents([d.page_content for d in docs])
            space = self.get_space(provider, model_name)
            space.upsert_vectors(docs, vectors)

            # Guard against racing deletes: drop points whose neutral row vanished
            alive_ids = {
                r["_id"]
                for r in self.chunks_collection.find(
                    {"_id": {"$in": [row["_id"] for row in claimed]}},
                    {"_id": 1},
                )
            }
            vanished = [row["_id"] for row in claimed if row["_id"] not in alive_ids]
            if vanished:
                space.delete_by_filter({"chunk_key": {"$in": vanished}})

            done_ids = list(alive_ids)
            if done_ids:
                self.chunks_collection.update_many(
                    {"_id": {"$in": done_ids}, p_lease_token: lease_token},
                    {
                        "$set": {
                            p_status: STATUS_DONE,
                            f"providers.{provider}.model": model_name,
                            f"providers.{provider}.updated_at": datetime.now(timezone.utc),
                            f"providers.{provider}.last_error": None,
                            p_retry: None,
                            p_lease_until: None,
                            p_lease_token: None,
                        }
                    },
                )
            return len(done_ids)
        except Exception as exc:
            logger.warning("KBChunkIndex[%s] backfill failed for %s: %s", self.collection_name, provider, exc)
            for row in claimed:
                prev_attempts = int(((row.get("providers") or {}).get(provider) or {}).get("attempts") or 0)
                delay = _BACKOFF_SCHEDULE_S[min(prev_attempts, len(_BACKOFF_SCHEDULE_S) - 1)]
                self.chunks_collection.update_one(
                    {"_id": row["_id"], p_lease_token: lease_token},
                    {
                        "$set": {
                            f"providers.{provider}.attempts": prev_attempts + 1,
                            f"providers.{provider}.last_error": str(exc)[:300],
                            p_retry: datetime.now(timezone.utc) + timedelta(seconds=delay),
                            p_lease_until: None,
                            p_lease_token: None,
                        }
                    },
                )
            return 0


# ---------------------------------------------------------------------------
# Singleton Background Backfill Worker
# ---------------------------------------------------------------------------

class KBIndexWorker:
    """Process-wide daemon worker that backfills pending chunks across providers."""

    _instance: Optional["KBIndexWorker"] = None
    _instance_lock = threading.Lock()

    def __init__(self):
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._indexes_lock = threading.Lock()
        self._indexes: dict[str, KBChunkIndex] = {}

    @classmethod
    def get_instance(cls) -> "KBIndexWorker":
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    def register_index(self, kb_index: KBChunkIndex) -> None:
        with self._indexes_lock:
            self._indexes[kb_index.collection_name] = kb_index

    def wake(self) -> None:
        self._wake_event.set()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            name="kb-index-worker",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 3.0) -> None:
        self._stop_event.set()
        self._wake_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        self._thread = None

    def sweep_once(self) -> int:
        with self._indexes_lock:
            indexes = list(self._indexes.values())
        total = 0
        for kb_index in indexes:
            if self._stop_event.is_set():
                break
            try:
                kb_index.migrate_legacy_chunks()
            except Exception as exc:
                logger.debug("KBIndexWorker migrate error (%s): %s", kb_index.collection_name, exc)
            for provider in TEXT_PROVIDER_ORDER:
                if self._stop_event.is_set():
                    break
                try:
                    total += kb_index.embed_pending(provider)
                except Exception as exc:
                    logger.debug(
                        "KBIndexWorker embed_pending error (%s/%s): %s",
                        kb_index.collection_name,
                        provider,
                        exc,
                    )
        return total

    def _run_loop(self) -> None:
        if self._stop_event.wait(_WORKER_STARTUP_DELAY_S):
            return
        while not self._stop_event.is_set():
            try:
                self.sweep_once()
            except Exception as exc:
                logger.debug("KBIndexWorker sweep error: %s", exc)
            self._wake_event.wait(_WORKER_SWEEP_INTERVAL_S)
            self._wake_event.clear()
