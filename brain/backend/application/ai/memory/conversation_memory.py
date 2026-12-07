"""Persistent Conversation Memory (RAG + Agentic Search) for Reply Agent and Main Agent.

Architecture:
* Every Reply Agent turn (user message + assistant reply) and injected human
  operator message is persisted to MongoDB (``reply_conversation_memory``) and
  indexed in a dedicated multi-provider :class:`KBChunkIndex` (Ollama default
  -> OpenAI -> NVIDIA fallback).
* Fail-open persistence: even when no embedding provider is currently online,
  raw conversation turns are ALWAYS saved to MongoDB and marked ``pending`` in
  ``kb_chunks_reply_conversation_memory`` so ``KBIndexWorker`` backfills them
  automatically once an embedder becomes ready, while regex/keyword Agentic
  Search continues to work immediately.
* :class:`ReplyAgenticSearch` implements a bounded Corrective Agentic Search
  loop (plan -> retrieve -> evaluate -> refine, max 2 iterations) over
  conversation memory and KB chunks (``grep_chunks`` + ``read_chunk_window``).
* Exposes:
  - User-scoped search tool for ``reply.py`` (``search_my_conversation_memory``).
  - Admin/Main-Agent inspection tools for ``agents.py``:
    ``search_reply_conversations``, ``get_reply_conversation_history``,
    ``list_reply_conversation_threads``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from langchain_core.documents import Document
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

from backend.application.ingestion.kb_index import (
    KBChunkIndex,
    KBIndexWorker,
    compute_chunk_key,
)
from backend.infrastructure.database.database import MongoDB

logger = logging.getLogger("uvicorn.error")

WIB_TZ = timezone(timedelta(hours=7))

_STOPWORDS = {
    "yang", "dan", "di", "ke", "dari", "ini", "itu", "untuk", "dengan", "pada",
    "adalah", "apa", "apakah", "siapa", "kapan", "dimana", "bagaimana", "kenapa",
    "mengapa", "bisa", "boleh", "ada", "tidak", "nggak", "gak", "ya", "iya",
    "tolong", "coba", "cari", "jelaskan", "terangkan", "ceritakan", "tadi",
    "sebelumnya", "kemarin", "chat", "percakapan", "riwayat", "history", "pesan",
    "saya", "aku", "kamu", "anda", "kita", "mereka", "nya", "sih", "dong", "deh",
    "the", "and", "for", "with", "from", "that", "this", "what", "who", "when",
    "where", "how", "why", "can", "could", "would", "about", "into", "have", "has",
}


def normalize_identifier(raw: str) -> str:
    """Normalize WhatsApp JID/phone string for consistent matching."""
    text = str(raw or "").strip()
    if not text:
        return ""
    if "@" in text:
        left = text.split("@", 1)[0].strip()
    else:
        left = text
    digits = re.sub(r"\D+", "", left)
    if len(digits) >= 6:
        if digits.startswith("0"):
            return "62" + digits[1:]
        return digits
    return text.lower()


def extract_search_tokens(text: str, *, max_tokens: int = 6) -> list[str]:
    """Unicode-aware keyword tokenizer for Agentic Search fallback planning."""
    raw_tokens = re.findall(r"[\w@.\-+]{2,}", str(text or ""), flags=re.UNICODE)
    seen: set[str] = set()
    selected: list[str] = []
    for tok in raw_tokens:
        clean = tok.strip("._-+")
        low = clean.lower()
        if len(clean) < 2 or low in _STOPWORDS or low in seen:
            continue
        seen.add(low)
        selected.append(clean)
        if len(selected) >= max_tokens:
            break
    return selected


# ---------------------------------------------------------------------------
# Tool Input Schemas
# ---------------------------------------------------------------------------

class UserMemorySearchInput(BaseModel):
    query: str = Field(
        description="Kata kunci, topik, nama, atau pertanyaan untuk mencari riwayat percakapan sebelumnya dengan user ini."
    )
    limit: int = Field(
        default=6,
        ge=1,
        le=15,
        description="Jumlah maksimal hasil percakapan yang dikembalikan.",
    )


class AdminSearchReplyConversationsInput(BaseModel):
    query: str = Field(
        description=(
            "Topik, pertanyaan, kata kunci, atau detail yang ingin dicari di riwayat percakapan Reply Agent."
        )
    )
    user_identifier: str = Field(
        default="",
        description=(
            "Opsional: nomor WA, JID, thread_id, atau nama kontak untuk mempersempit pencarian ke user tertentu."
        ),
    )
    limit: int = Field(
        default=8,
        ge=1,
        le=20,
        description="Jumlah maksimal hasil yang dikembalikan.",
    )


class AdminGetReplyHistoryInput(BaseModel):
    user_identifier: str = Field(
        description="Nomor WhatsApp, JID, thread_id, atau nama kontak user yang riwayat percakapannya ingin dibaca."
    )
    limit: int = Field(
        default=20,
        ge=1,
        le=50,
        description="Jumlah maksimal giliran percakapan terbaru yang ditampilkan secara kronologis.",
    )


class AdminListReplyThreadsInput(BaseModel):
    limit: int = Field(
        default=20,
        ge=1,
        le=50,
        description="Jumlah maksimal thread percakapan Reply Agent terbaru yang ditampilkan.",
    )


class AgenticSearchPlan(BaseModel):
    memory_queries: list[str] = Field(
        default_factory=list,
        description="1-3 frasa/kata kunci singkat untuk mencari di memori percakapan.",
    )
    kb_patterns: list[str] = Field(
        default_factory=list,
        description="1-3 kata kunci spesifik (nama prodi, biaya, syarat, kontak, dll.) untuk grep dokumen KB.",
    )


class AgenticSearchEval(BaseModel):
    sufficient: bool = Field(
        description="True jika konteks yang ditemukan sudah cukup untuk menjawab pertanyaan user."
    )
    followup_queries: list[str] = Field(
        default_factory=list,
        description="Jika belum cukup, 1-2 kata kunci alternatif yang belum dicoba.",
    )


# ---------------------------------------------------------------------------
# Conversation Memory Store
# ---------------------------------------------------------------------------

class ConversationMemoryStore:
    """Persistent MongoDB + multi-provider RAG store for ``reply.py`` conversations."""

    COLLECTION_NAME = MongoDB.REPLY_CONVERSATION_MEMORY_COLLECTION

    def __init__(
        self,
        *,
        db_getter: Optional[Callable[[str], Any]] = None,
        kb_index: Optional[KBChunkIndex] = None,
        config: Any = None,
    ):
        self._db_getter = db_getter or MongoDB.get_collection
        self.collection = self._db_getter(self.COLLECTION_NAME)
        self.kb_index = kb_index or KBChunkIndex(
            collection_name=self.COLLECTION_NAME,
            db_getter=self._db_getter,
            config=config,
        )
        KBIndexWorker.get_instance().register_index(self.kb_index)
        self._ensure_indexes()

    def _ensure_indexes(self) -> None:
        try:
            self.collection.create_index([("thread_id", 1), ("timestamp_utc", -1)])
            self.collection.create_index([("normalized_number", 1), ("timestamp_utc", -1)])
            self.collection.create_index([("timestamp_utc", -1)])
        except Exception as exc:
            logger.debug("ConversationMemoryStore index creation skipped: %s", exc)

    @staticmethod
    def _build_turn_text(
        *,
        timestamp_wib: str,
        user_number: str,
        contact_name: str,
        role: str,
        user_message: str,
        assistant_response: str,
    ) -> str:
        who = f"{contact_name} ({user_number})" if contact_name else user_number
        if role == "operator":
            return f"[{timestamp_wib}] [Operator -> {who}]\nOperator: {assistant_response}"
        parts = [f"[{timestamp_wib}] User {who}: {user_message}"]
        if assistant_response:
            parts.append(f"Reply Agent (Sofia): {assistant_response}")
        return "\n".join(parts)

    def _index_turn_fail_open(self, record: dict[str, Any]) -> bool:
        """Index memory turn into vector space; fail open to neutral pending store."""
        chunk_key = record["memory_key"]
        doc = Document(
            page_content=record["text"],
            metadata={
                "chunk_key": chunk_key,
                "memory_key": chunk_key,
                "source": f"reply_memory:{record['thread_id']}",
                "display_name": record.get("contact_name") or record.get("user_number") or record["thread_id"],
                "thread_id": record["thread_id"],
                "user_number": record["user_number"],
                "normalized_number": record["normalized_number"],
                "contact_name": record.get("contact_name", ""),
                "role": record.get("role", "conversation"),
                "timestamp_utc": record["timestamp_utc"].isoformat()
                if isinstance(record["timestamp_utc"], datetime)
                else str(record["timestamp_utc"]),
                "timestamp_wib": record["timestamp_wib"],
                "category": "reply_conversation_memory",
                "chunk_index": 0,
                "ingest_batch_id": chunk_key,
            },
        )
        any_ready = any(
            getattr(emb, "is_configured", lambda: False)()
            for emb in self.kb_index.embedders.values()
        )
        if not any_ready:
            try:
                self.kb_index.record_chunks([doc], embedded_provider=None, embedded_model=None)
            except Exception as rec_exc:
                logger.debug("ConversationMemoryStore neutral chunk record failed: %s", rec_exc)
            return False

        try:
            self.kb_index.embed_with_fallback([doc])
            return True
        except Exception as exc:
            logger.debug("ConversationMemoryStore vector index deferred (%s): %s", chunk_key, exc)
            try:
                self.kb_index.record_chunks([doc], embedded_provider=None, embedded_model=None)
            except Exception as rec_exc:
                logger.debug("ConversationMemoryStore neutral chunk record failed: %s", rec_exc)
            return False

    def record_turn(
        self,
        *,
        thread_id: str,
        user_number: str,
        user_message: str,
        assistant_response: str,
        contact_name: str = "",
        role: str = "conversation",
        metadata: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """Persist a single user/AI turn to MongoDB and index it for RAG."""
        now_utc = datetime.now(timezone.utc)
        now_wib = now_utc.astimezone(WIB_TZ).strftime("%Y-%m-%d %H:%M:%S WIB")
        clean_thread = str(thread_id or user_number or "unknown").strip()
        clean_number = str(user_number or clean_thread).strip()
        clean_name = str(contact_name or "").strip()
        clean_user_msg = str(user_message or "").strip()
        clean_ai_msg = str(assistant_response or "").strip()

        raw_key = f"{clean_thread}|{now_utc.isoformat()}|{clean_user_msg[:80]}|{clean_ai_msg[:80]}"
        memory_key = hashlib.sha1(raw_key.encode("utf-8")).hexdigest()

        full_text = self._build_turn_text(
            timestamp_wib=now_wib,
            user_number=clean_number,
            contact_name=clean_name,
            role=role,
            user_message=clean_user_msg,
            assistant_response=clean_ai_msg,
        )

        record: dict[str, Any] = {
            "_id": memory_key,
            "memory_key": memory_key,
            "thread_id": clean_thread,
            "user_number": clean_number,
            "normalized_number": normalize_identifier(clean_number),
            "contact_name": clean_name,
            "role": role,
            "user_message": clean_user_msg,
            "assistant_response": clean_ai_msg,
            "text": full_text,
            "timestamp_utc": now_utc,
            "timestamp_wib": now_wib,
            "metadata": dict(metadata or {}),
        }
        try:
            self.collection.insert_one(record)
        except Exception as exc:
            logger.warning("ConversationMemoryStore.record_turn insert failed: %s", exc)
            return record

        self._index_turn_fail_open(record)
        return record

    def record_operator_message(
        self,
        *,
        thread_id: str,
        user_number: str,
        operator_message: str,
        contact_name: str = "",
    ) -> dict[str, Any]:
        """Persist a human operator/admin message injected into a reply thread."""
        return self.record_turn(
            thread_id=thread_id,
            user_number=user_number,
            user_message="",
            assistant_response=str(operator_message or "").strip(),
            contact_name=contact_name,
            role="operator",
        )

    @staticmethod
    def _build_scope_filter(
        *,
        thread_id: Optional[str] = None,
        user_number: Optional[str] = None,
        contact_name: Optional[str] = None,
        user_identifier: Optional[str] = None,
    ) -> dict[str, Any]:
        if thread_id and str(thread_id).strip():
            tid = str(thread_id).strip()
            norm = normalize_identifier(tid)
            clauses: list[dict[str, Any]] = [{"thread_id": tid}, {"user_number": tid}]
            if norm:
                clauses.append({"normalized_number": norm})
            return {"$or": clauses}

        ident = str(user_identifier or user_number or contact_name or "").strip()
        if not ident:
            return {}

        norm = normalize_identifier(ident)
        escaped = re.escape(ident)
        clauses = [
            {"thread_id": ident},
            {"user_number": ident},
            {"contact_name": {"$regex": escaped, "$options": "i"}},
        ]
        if norm:
            clauses.append({"normalized_number": norm})
            clauses.append({"user_number": {"$regex": re.escape(norm), "$options": "i"}})
        return {"$or": clauses}

    def search_semantic(
        self,
        query: str,
        *,
        thread_id: Optional[str] = None,
        user_identifier: Optional[str] = None,
        k: int = 6,
        score_threshold: float = 0.52,
    ) -> list[dict[str, Any]]:
        """Semantic RAG search over ``reply_conversation_memory`` vector spaces."""
        clean_query = str(query or "").strip()
        if not clean_query:
            return []

        pre_filter: Optional[dict[str, Any]] = None
        if thread_id and str(thread_id).strip():
            pre_filter = {"thread_id": str(thread_id).strip()}
        elif user_identifier and str(user_identifier).strip():
            norm = normalize_identifier(user_identifier)
            if norm and norm.isdigit():
                pre_filter = {"normalized_number": norm}

        try:
            hits = self.kb_index.search_hybrid(
                clean_query,
                k=k,
                score_threshold=score_threshold,
                pre_filter=pre_filter,
            )
        except Exception as exc:
            logger.debug("ConversationMemoryStore.search_semantic failed: %s", exc)
            return []

        results: list[dict[str, Any]] = []
        for doc, score in hits:
            md = doc.metadata or {}
            # If user_identifier was a contact name (non-numeric), filter post-search
            if user_identifier and not pre_filter:
                ident_low = user_identifier.strip().lower()
                hay = " ".join(
                    [
                        str(md.get("contact_name", "")),
                        str(md.get("user_number", "")),
                        str(md.get("thread_id", "")),
                    ]
                ).lower()
                if ident_low not in hay:
                    continue

            results.append(
                {
                    "memory_key": md.get("memory_key") or md.get("chunk_key") or "",
                    "thread_id": md.get("thread_id", ""),
                    "user_number": md.get("user_number", ""),
                    "contact_name": md.get("contact_name", ""),
                    "role": md.get("role", "conversation"),
                    "timestamp_wib": md.get("timestamp_wib", ""),
                    "text": doc.page_content,
                    "score": round(float(score), 4),
                    "match_type": f"semantic:{md.get('embedding_space', md.get('embedding_provider', 'rag'))}",
                }
            )
        return results

    def grep_memory(
        self,
        patterns: list[str],
        *,
        thread_id: Optional[str] = None,
        user_identifier: Optional[str] = None,
        limit: int = 8,
    ) -> list[dict[str, Any]]:
        """Regex/keyword search over raw MongoDB ``reply_conversation_memory``."""
        clean_patterns = [str(p or "").strip() for p in patterns if str(p or "").strip()]
        scope_filter = self._build_scope_filter(thread_id=thread_id, user_identifier=user_identifier)

        or_clauses: list[dict[str, Any]] = []
        for pat in clean_patterns[:8]:
            escaped = re.escape(pat)
            or_clauses.append({"text": {"$regex": escaped, "$options": "i"}})
            or_clauses.append({"user_message": {"$regex": escaped, "$options": "i"}})
            or_clauses.append({"assistant_response": {"$regex": escaped, "$options": "i"}})
            or_clauses.append({"contact_name": {"$regex": escaped, "$options": "i"}})

        if scope_filter and or_clauses:
            mongo_query: dict[str, Any] = {"$and": [scope_filter, {"$or": or_clauses}]}
        elif or_clauses:
            mongo_query = {"$or": or_clauses}
        elif scope_filter:
            mongo_query = scope_filter
        else:
            mongo_query = {}

        rows = list(
            self.collection.find(mongo_query)
            .sort("timestamp_utc", -1)
            .limit(max(1, int(limit)))
        )
        results: list[dict[str, Any]] = []
        for row in rows:
            results.append(
                {
                    "memory_key": row.get("memory_key") or str(row.get("_id", "")),
                    "thread_id": row.get("thread_id", ""),
                    "user_number": row.get("user_number", ""),
                    "contact_name": row.get("contact_name", ""),
                    "role": row.get("role", "conversation"),
                    "timestamp_wib": row.get("timestamp_wib", ""),
                    "text": str(row.get("text") or ""),
                    "score": 0.70,
                    "match_type": "keyword_grep",
                }
            )
        return results

    def hybrid_search(
        self,
        query: str,
        *,
        thread_id: Optional[str] = None,
        user_identifier: Optional[str] = None,
        limit: int = 8,
        score_threshold: float = 0.52,
    ) -> list[dict[str, Any]]:
        """Combine semantic RAG + keyword Agentic grep with deduplication."""
        semantic_hits = self.search_semantic(
            query,
            thread_id=thread_id,
            user_identifier=user_identifier,
            k=limit,
            score_threshold=score_threshold,
        )
        tokens = extract_search_tokens(query, max_tokens=6)
        grep_patterns = [query.strip()] + tokens if query.strip() else tokens
        grep_hits = self.grep_memory(
            grep_patterns,
            thread_id=thread_id,
            user_identifier=user_identifier,
            limit=limit,
        )

        merged: dict[str, dict[str, Any]] = {}
        for hit in semantic_hits:
            key = hit["memory_key"] or hit["text"][:100]
            merged[key] = dict(hit)

        for hit in grep_hits:
            key = hit["memory_key"] or hit["text"][:100]
            if key in merged:
                merged[key]["score"] = round(min(1.0, merged[key]["score"] + 0.10), 4)
                merged[key]["match_type"] = f"{merged[key]['match_type']}+keyword_grep"
            else:
                merged[key] = dict(hit)

        ranked = sorted(
            merged.values(),
            key=lambda item: (item.get("score", 0.0), item.get("timestamp_wib", "")),
            reverse=True,
        )
        return ranked[: max(1, int(limit))]

    def get_conversation_history(
        self,
        user_identifier: str,
        *,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Return chronological transcript (oldest -> newest) for a user/thread/contact."""
        scope_filter = self._build_scope_filter(user_identifier=user_identifier)
        if not scope_filter:
            return []
        rows = list(
            self.collection.find(scope_filter)
            .sort("timestamp_utc", -1)
            .limit(max(1, int(limit)))
        )
        rows.reverse()
        return [
            {
                "memory_key": row.get("memory_key") or str(row.get("_id", "")),
                "thread_id": row.get("thread_id", ""),
                "user_number": row.get("user_number", ""),
                "contact_name": row.get("contact_name", ""),
                "role": row.get("role", "conversation"),
                "user_message": row.get("user_message", ""),
                "assistant_response": row.get("assistant_response", ""),
                "timestamp_wib": row.get("timestamp_wib", ""),
                "text": str(row.get("text") or ""),
            }
            for row in rows
        ]

    def list_recent_threads(self, *, limit: int = 20) -> list[dict[str, Any]]:
        """Summarize recent conversation threads handled by ``reply.py``."""
        pipeline = [
            {"$sort": {"timestamp_utc": -1}},
            {
                "$group": {
                    "_id": "$thread_id",
                    "thread_id": {"$first": "$thread_id"},
                    "user_number": {"$first": "$user_number"},
                    "contact_name": {"$first": "$contact_name"},
                    "total_turns": {"$sum": 1},
                    "last_timestamp_utc": {"$first": "$timestamp_utc"},
                    "last_active_wib": {"$first": "$timestamp_wib"},
                    "last_user_message": {"$first": "$user_message"},
                    "last_assistant_response": {"$first": "$assistant_response"},
                }
            },
            {"$sort": {"last_timestamp_utc": -1}},
            {"$limit": max(1, int(limit))},
        ]
        threads: list[dict[str, Any]] = []
        for row in self.collection.aggregate(pipeline):
            threads.append(
                {
                    "thread_id": row.get("thread_id", row.get("_id", "")),
                    "user_number": row.get("user_number", ""),
                    "contact_name": row.get("contact_name", ""),
                    "total_turns": int(row.get("total_turns", 0)),
                    "last_active_wib": row.get("last_active_wib", ""),
                    "last_user_message": str(row.get("last_user_message") or "")[:160],
                    "last_assistant_response": str(row.get("last_assistant_response") or "")[:160],
                }
            )
        return threads

    @staticmethod
    def format_hits_for_prompt(hits: list[dict[str, Any]], *, max_chars: int = 2500) -> str:
        if not hits:
            return ""
        parts: list[str] = []
        total = 0
        for idx, hit in enumerate(hits, start=1):
            header = (
                f"[{idx}] {hit.get('timestamp_wib', '')} | "
                f"user={hit.get('contact_name') or hit.get('user_number') or hit.get('thread_id')} "
                f"(score={hit.get('score', 0):.2f}, {hit.get('match_type', 'memory')})"
            )
            body = str(hit.get("text") or "").strip()
            block = f"{header}\n{body}"
            if total + len(block) > max_chars and parts:
                break
            parts.append(block)
            total += len(block) + 2
        return "\n\n".join(parts)

    # ------------------------------------------------------------------
    # LangChain Tool Factories
    # ------------------------------------------------------------------

    def make_user_memory_search_tool(self, sender: str) -> StructuredTool:
        """User-scoped memory search tool for ``reply.py`` (strictly scoped to ``sender``)."""

        def _search(query: str, limit: int = 6) -> str:
            hits = self.hybrid_search(query, thread_id=sender, limit=limit)
            if not hits:
                return "Tidak ditemukan riwayat percakapan yang relevan untuk query tersebut."
            return self.format_hits_for_prompt(hits, max_chars=2800)

        return StructuredTool.from_function(
            func=_search,
            name="search_my_conversation_memory",
            description=(
                "Cari riwayat percakapan terdahulu dengan user ini menggunakan RAG semantik & keyword search. "
                "Gunakan ketika user menanyakan sesuatu yang pernah dibahas sebelumnya, nama operator/admin sebelumnya, "
                "atau detail dari percakapan lama."
            ),
            args_schema=UserMemorySearchInput,
        )

    def make_search_reply_conversations_tool(self) -> StructuredTool:
        """Main Agent tool: hybrid RAG + Agentic keyword search across ``reply.py`` conversations."""

        def _search(query: str, user_identifier: str = "", limit: int = 8) -> str:
            hits = self.hybrid_search(
                query,
                user_identifier=(user_identifier or "").strip() or None,
                limit=limit,
            )
            if not hits:
                return json.dumps(
                    {
                        "status": "not_found",
                        "query": query,
                        "user_identifier": user_identifier,
                        "message": "Tidak ditemukan percakapan Reply Agent yang cocok dengan pencarian tersebut.",
                        "results": [],
                    },
                    ensure_ascii=False,
                )
            return json.dumps(
                {
                    "status": "ok",
                    "query": query,
                    "user_identifier": user_identifier,
                    "total_results": len(hits),
                    "results": hits,
                },
                ensure_ascii=False,
            )

        return StructuredTool.from_function(
            func=_search,
            name="search_reply_conversations",
            description=(
                "Cari data dan riwayat percakapan yang ditangani oleh Reply Agent (Sofia / CS AI) menggunakan "
                "kombinasi RAG semantik dan keyword search. Gunakan ketika admin/user menanyakan apa yang pernah "
                "dibahas pelanggan/user di Reply Agent, topik tertentu, atau detail percakapan tertentu."
            ),
            args_schema=AdminSearchReplyConversationsInput,
        )

    def make_get_reply_conversation_history_tool(self) -> StructuredTool:
        """Main Agent tool: read chronological transcript of a specific ``reply.py`` user/thread."""

        def _get_history(user_identifier: str, limit: int = 20) -> str:
            turns = self.get_conversation_history(user_identifier, limit=limit)
            if not turns:
                return json.dumps(
                    {
                        "status": "not_found",
                        "user_identifier": user_identifier,
                        "message": f"Tidak ada riwayat percakapan Reply Agent untuk '{user_identifier}'.",
                        "turns": [],
                    },
                    ensure_ascii=False,
                )
            return json.dumps(
                {
                    "status": "ok",
                    "user_identifier": user_identifier,
                    "total_turns": len(turns),
                    "turns": turns,
                },
                ensure_ascii=False,
            )

        return StructuredTool.from_function(
            func=_get_history,
            name="get_reply_conversation_history",
            description=(
                "Ambil transkrip kronologis lengkap percakapan Reply Agent untuk nomor WhatsApp, JID, thread_id, "
                "atau nama kontak tertentu agar Anda bisa menjelaskan, merangkum, atau menjawab pertanyaan tentang percakapan tersebut."
            ),
            args_schema=AdminGetReplyHistoryInput,
        )

    def make_list_reply_conversation_threads_tool(self) -> StructuredTool:
        """Main Agent tool: list recent users/threads in ``reply.py`` memory."""

        def _list_threads(limit: int = 20) -> str:
            threads = self.list_recent_threads(limit=limit)
            if not threads:
                return json.dumps(
                    {
                        "status": "empty",
                        "message": "Belum ada percakapan yang tercatat di memori Reply Agent.",
                        "threads": [],
                    },
                    ensure_ascii=False,
                )
            return json.dumps(
                {
                    "status": "ok",
                    "total_threads": len(threads),
                    "threads": threads,
                },
                ensure_ascii=False,
            )

        return StructuredTool.from_function(
            func=_list_threads,
            name="list_reply_conversation_threads",
            description=(
                "Tampilkan daftar thread/user terbaru yang pernah berinteraksi dengan Reply Agent beserta jumlah pesan "
                "dan cuplikan percakapan terakhir."
            ),
            args_schema=AdminListReplyThreadsInput,
        )


# ---------------------------------------------------------------------------
# Corrective Agentic Search (Plan -> Retrieve -> Evaluate -> Refine)
# ---------------------------------------------------------------------------

class ReplyAgenticSearch:
    """Bounded 2-iteration Corrective Agentic Search over Conversation Memory + KB.

    Adapted from the Corrective Agentic RAG pattern:
    1. Plan search keywords (LLM structured planner with deterministic Unicode fallback).
    2. Retrieve exact/hybrid hits from ``ConversationMemoryStore`` and ``DocumentLoader.grep_chunks``
       (+ ``read_chunk_window`` for neighboring context).
    3. Evaluate coverage; if sparse/missed, run a second pass with untried queries.
    4. Format a concise context block for the reply agent prompt.
    """

    MAX_ITERATIONS = 2

    def __init__(
        self,
        *,
        memory_store: ConversationMemoryStore,
        doc_loader: Any = None,
        make_llm: Optional[Callable[..., Any]] = None,
    ):
        self.memory_store = memory_store
        self.doc_loader = doc_loader
        self.make_llm = make_llm

    def _plan_queries(self, query: str) -> tuple[list[str], list[str]]:
        fallback_tokens = extract_search_tokens(query, max_tokens=5)
        if not fallback_tokens:
            return [], []

        mem_queries = [query.strip()] + fallback_tokens[:3]
        kb_patterns = list(fallback_tokens[:4])

        if self.make_llm is not None and len(query.strip()) >= 12:
            try:
                planner_llm = self.make_llm(reasoning=False, structured_output=AgenticSearchPlan)
                plan = planner_llm.invoke(
                    "Extract concise Indonesian/English search keywords for conversation memory and knowledge base lookup.\n"
                    f"User message: {query}"
                )
                planned_mem = [str(x).strip() for x in getattr(plan, "memory_queries", []) if str(x).strip()]
                planned_kb = [str(x).strip() for x in getattr(plan, "kb_patterns", []) if str(x).strip()]
                if planned_mem:
                    mem_queries = planned_mem[:3] + [t for t in fallback_tokens[:2] if t not in planned_mem]
                if planned_kb:
                    kb_patterns = planned_kb[:4] + [t for t in fallback_tokens[:2] if t not in planned_kb]
            except Exception as exc:
                logger.debug("ReplyAgenticSearch planner fallback to tokenizer: %s", exc)

        return mem_queries, kb_patterns

    def _filter_untried(self, candidates: list[str], tried: set[str]) -> list[str]:
        fresh: list[str] = []
        for item in candidates:
            clean = str(item or "").strip()
            low = clean.lower()
            if clean and low not in tried:
                tried.add(low)
                fresh.append(clean)
        return fresh

    def run(
        self,
        query: str,
        *,
        sender: str = "",
        existing_rag_context: str = "",
        max_chars: int = 2800,
    ) -> dict[str, Any]:
        """Execute bounded Corrective Agentic Search and return formatted context."""
        clean_query = str(query or "").strip()
        if not clean_query or len(clean_query) < 3:
            return {"memory_hits": [], "kb_hits": [], "context": ""}

        tried_mem: set[str] = set()
        tried_kb: set[str] = set()
        mem_queries, kb_patterns = self._plan_queries(clean_query)

        collected_mem: dict[str, dict[str, Any]] = {}
        collected_kb: dict[str, dict[str, Any]] = {}

        for iteration in range(self.MAX_ITERATIONS):
            fresh_mem = self._filter_untried(mem_queries, tried_mem)
            fresh_kb = self._filter_untried(kb_patterns, tried_kb)

            if fresh_mem:
                for q in fresh_mem[:3]:
                    hits = self.memory_store.hybrid_search(
                        q,
                        thread_id=sender or None,
                        limit=4,
                    )
                    for hit in hits:
                        key = hit.get("memory_key") or hit.get("text", "")[:80]
                        if key not in collected_mem or hit.get("score", 0) > collected_mem[key].get("score", 0):
                            collected_mem[key] = hit

            if fresh_kb and self.doc_loader is not None and hasattr(self.doc_loader, "grep_chunks"):
                try:
                    kb_hits = self.doc_loader.grep_chunks(fresh_kb, limit=4)
                    for hit in kb_hits:
                        key = hit.get("chunk_key") or f"{hit.get('source')}:{hit.get('chunk_index')}"
                        if key not in collected_kb:
                            collected_kb[key] = hit
                            # Pull 1-chunk neighbor window for the top KB grep hit
                            if len(collected_kb) <= 2 and hasattr(self.doc_loader, "read_chunk_window"):
                                try:
                                    window = self.doc_loader.read_chunk_window(
                                        hit["source"],
                                        int(hit.get("chunk_index", 0)),
                                        radius=1,
                                    )
                                    if window:
                                        hit["window_text"] = "\n".join(w["text"] for w in window if w.get("text"))
                                except Exception:
                                    pass
                except Exception as exc:
                    logger.debug("ReplyAgenticSearch KB grep failed: %s", exc)

            # Stop early if we already found good evidence (either in memory, KB grep, or existing RAG)
            if collected_mem or collected_kb or (existing_rag_context and iteration == 0):
                break

            # Iteration 2 corrective refinement: broaden with individual sub-tokens or LLM evaluator
            followup_candidates: list[str] = []
            if self.make_llm is not None:
                try:
                    eval_llm = self.make_llm(reasoning=False, structured_output=AgenticSearchEval)
                    ev = eval_llm.invoke(
                        f"Search returned no hits for: {clean_query}\n"
                        f"Already tried: {sorted(tried_mem | tried_kb)}\n"
                        "Suggest 1-2 broader alternative keywords."
                    )
                    if not getattr(ev, "sufficient", True):
                        followup_candidates = [
                            str(x).strip()
                            for x in getattr(ev, "followup_queries", [])
                            if str(x).strip()
                        ]
                except Exception:
                    pass

            if not followup_candidates:
                followup_candidates = extract_search_tokens(clean_query, max_tokens=8)

            mem_queries = followup_candidates
            kb_patterns = followup_candidates

        mem_list = sorted(
            collected_mem.values(),
            key=lambda item: (item.get("score", 0.0), item.get("timestamp_wib", "")),
            reverse=True,
        )[:5]
        kb_list = list(collected_kb.values())[:4]

        sections: list[str] = []
        if mem_list:
            mem_text = self.memory_store.format_hits_for_prompt(mem_list, max_chars=max_chars // 2)
            if mem_text:
                sections.append("AGENTIC MEMORY MATCHES:\n" + mem_text)
        if kb_list:
            kb_parts = []
            for hit in kb_list:
                body = str(hit.get("window_text") or hit.get("text") or "").strip()[:600]
                kb_parts.append(
                    f"[KB exact match | source: {hit.get('display_name') or hit.get('source')} | chunk: {hit.get('chunk_index', 0)}]\n{body}"
                )
            sections.append("AGENTIC KB EXACT MATCHES:\n" + "\n\n".join(kb_parts))

        combined = "\n\n".join(sections)[:max_chars]
        return {
            "memory_hits": mem_list,
            "kb_hits": kb_list,
            "context": combined,
        }
