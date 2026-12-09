"""Reply Agent v2 Memory, Living Short-Term Memo, Dynamic Long-Term Memory Curator & Guest Controls.

Implements the cognitive & control layers of the Reply Agent v2 Mermaid workflow:
- `ShortTermMemoStore` (n4 / n14): Living narrative short-term memory per guest chat
  (conversation arc, user impression, mood/emotion, open issues, AI stance).
- `LongTermMemoryStore` + `MemoryCuratorSubagent` (n6 / n18): Dynamic vector RAG store
  (`reply_long_term_memory`) curated by an LLM subagent executing ADD / UPDATE / DELETE / NOOP.
- `GuestControlStore` (n5 / n19 / n27-n30):
  * `additional_context`: extra context & tool/harness directives set by authorized user via Main Agent.
  * `isolation_instruction`: per-chat custom instruction with `follow_main: bool` + mandatory HITL gate.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from langchain_core.documents import Document
from langchain_core.messages import HumanMessage, SystemMessage

from backend.application.ai.helper import minimax_helper
from backend.application.ai.memory.conversation_memory import (
    extract_search_tokens,
    normalize_identifier,
)
from backend.application.ingestion.kb_index import KBChunkIndex, KBIndexWorker
from backend.infrastructure.database.database import MongoDB

logger = logging.getLogger("uvicorn.error")


def _extract_json(raw: Any) -> dict[str, Any] | None:
    text = raw
    if not isinstance(text, str):
        text = getattr(raw, "content", raw)
        if isinstance(text, list):
            text = "\n".join(
                p.get("text", "") if isinstance(p, dict) else str(p) for p in text
            )
        text = str(text or "")
    cleaned = minimax_helper.strip_think(text).strip()
    if not cleaned:
        return None
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, flags=re.DOTALL | re.IGNORECASE)
    if fenced:
        cleaned = fenced.group(1).strip()
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start >= 0 and end > start:
        try:
            parsed = json.loads(cleaned[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            return None
    return None


# ---------------------------------------------------------------------------
# 1. Short-Term Memo Store (n4 read memo / n14 rewrite memo)
# ---------------------------------------------------------------------------

MEMO_REWRITE_SYSTEM_PROMPT = """Kamu adalah modul Short-Term Memory (Memo Percakapan) untuk WhatsApp AI Agent.
Tugasmu menjaga catatan mental singkat yang hidup dan manusiawi tentang percakapan yang sedang berlangsung dengan seorang lawan bicara (guest):
- Ke mana arah percakapan saat ini (`topic_arc`)
- Pemahaman tentang siapa lawan bicara / karakter / kebutuhannya (`user_understanding`)
- Suasana hati / emosi / gaya bicara lawan bicara (`user_mood`)
- Relasi & nada yang pas dipakai saat ini (`relationship_tone`)
- Hal penting yang masih terbuka / janji / masalah yang belum tuntas (`open_commitments`)
- Sikap & strategi komunikasi AI yang paling tepat untuk giliran berikutnya (`ai_stance`)

ATURAN:
- Jika turn terbaru cuma basa-basi ringan ("oke", "sip", "thanks") yang TIDAK mengubah pemahaman, arah, mood, atau komitmen, set `should_update: false`.
- Jika ada topik baru, masalah baru, perubahan emosi, janji/jadwal, atau informasi personal penting, set `should_update: true` dan perbarui field terkait secara ringkas (maks 1-2 kalimat per field).
- Balas HANYA dengan 1 objek JSON valid:
{
  "should_update": true | false,
  "topic_arc": "...",
  "user_understanding": "...",
  "user_mood": "...",
  "relationship_tone": "...",
  "open_commitments": "...",
  "ai_stance": "..."
}
"""


class ShortTermMemoStore:
    """Living per-chat short-term memory memo (MongoDB: `reply_short_term_memo`)."""

    COLLECTION_NAME = MongoDB.REPLY_SHORT_TERM_MEMO_COLLECTION

    def __init__(self, *, db_getter: Optional[Callable[[str], Any]] = None):
        self._db_getter = db_getter or MongoDB.get_collection

    def _col(self):
        return self._db_getter(self.COLLECTION_NAME)

    @staticmethod
    def _key(thread_id: str) -> str:
        norm = normalize_identifier(thread_id)
        return norm or str(thread_id or "unknown").strip()

    def get_memo(self, thread_id: str) -> dict[str, Any]:
        key = self._key(thread_id)
        try:
            doc = self._col().find_one({"memo_key": key}, {"_id": 0})
            if isinstance(doc, dict):
                return doc
        except Exception as exc:
            logger.debug("ShortTermMemoStore.get_memo failed for %s: %s", key, exc)
        return {
            "memo_key": key,
            "thread_id": str(thread_id or "").strip(),
            "topic_arc": "",
            "user_understanding": "",
            "user_mood": "",
            "relationship_tone": "",
            "open_commitments": "",
            "ai_stance": "",
            "turn_count": 0,
            "updated_at": "",
        }

    def save_memo(self, thread_id: str, memo_fields: dict[str, Any]) -> dict[str, Any]:
        key = self._key(thread_id)
        current = self.get_memo(thread_id)
        now_iso = datetime.now(timezone.utc).isoformat()
        updated = {
            "memo_key": key,
            "thread_id": str(thread_id or current.get("thread_id") or key).strip(),
            "topic_arc": str(memo_fields.get("topic_arc") if memo_fields.get("topic_arc") is not None else current.get("topic_arc", "")).strip()[:600],
            "user_understanding": str(memo_fields.get("user_understanding") if memo_fields.get("user_understanding") is not None else current.get("user_understanding", "")).strip()[:600],
            "user_mood": str(memo_fields.get("user_mood") if memo_fields.get("user_mood") is not None else current.get("user_mood", "")).strip()[:300],
            "relationship_tone": str(memo_fields.get("relationship_tone") if memo_fields.get("relationship_tone") is not None else current.get("relationship_tone", "")).strip()[:300],
            "open_commitments": str(memo_fields.get("open_commitments") if memo_fields.get("open_commitments") is not None else current.get("open_commitments", "")).strip()[:600],
            "ai_stance": str(memo_fields.get("ai_stance") if memo_fields.get("ai_stance") is not None else current.get("ai_stance", "")).strip()[:500],
            "turn_count": int(current.get("turn_count", 0)) + 1,
            "updated_at": now_iso,
        }
        try:
            self._col().update_one({"memo_key": key}, {"$set": updated}, upsert=True)
        except Exception as exc:
            logger.warning("ShortTermMemoStore.save_memo failed for %s: %s", key, exc)
        return updated

    def clear_memo(self, thread_id: str) -> bool:
        key = self._key(thread_id)
        try:
            res = self._col().delete_one({"memo_key": key})
            return bool(getattr(res, "deleted_count", 0) > 0)
        except Exception as exc:
            logger.warning("ShortTermMemoStore.clear_memo failed for %s: %s", key, exc)
            return False

    @staticmethod
    def format_for_prompt(memo: dict[str, Any] | None) -> str:
        if not isinstance(memo, dict):
            return ""
        lines = []
        mapping = [
            ("Arah Percakapan", memo.get("topic_arc")),
            ("Pemahaman tentang User", memo.get("user_understanding")),
            ("Mood & Emosi User", memo.get("user_mood")),
            ("Nada Relasi", memo.get("relationship_tone")),
            ("Hal Terbuka / Komitmen", memo.get("open_commitments")),
            ("Sikap & Strategi AI", memo.get("ai_stance")),
        ]
        for label, val in mapping:
            text = str(val or "").strip()
            if text:
                lines.append(f"- {label}: {text}")
        return "\n".join(lines)

    def maybe_rewrite_memo(
        self,
        *,
        llm: Any,
        thread_id: str,
        latest_user_msg: str,
        latest_ai_msg: str,
        recent_excerpt: str = "",
        active_persona_hint: str = "",
    ) -> dict[str, Any]:
        """Update short-term memo if conversation state shifted meaningfully."""
        prev = self.get_memo(thread_id)
        if not (latest_user_msg or "").strip() and not (latest_ai_msg or "").strip():
            return prev

        prompt = (
            f"MEMO SEBELUMNYA:\n{self.format_for_prompt(prev) or '(kosong — percakapan baru)'}\n\n"
            f"KONTEKS PERSONA AKTIF (ringkas):\n{(active_persona_hint or '')[:600]}\n\n"
            f"CUPLIKAN PERCAKAPAN TERAKHIR:\n{(recent_excerpt or '')[:1400]}\n\n"
            f"TURN TERBARU:\n"
            f"- User: {(latest_user_msg or '')[:700]}\n"
            f"- AI: {(latest_ai_msg or '')[:700]}"
        )
        try:
            resp = llm.invoke(
                [
                    SystemMessage(content=MEMO_REWRITE_SYSTEM_PROMPT),
                    HumanMessage(content=prompt),
                ]
            )
            parsed = _extract_json(resp)
            if not parsed or not parsed.get("should_update"):
                return prev
            return self.save_memo(thread_id, parsed)
        except Exception as exc:
            logger.debug("ShortTermMemoStore.maybe_rewrite_memo skipped for %s: %s", thread_id, exc)
            return prev


# ---------------------------------------------------------------------------
# 2. Dynamic Long-Term Memory Store + LLM Curator Subagent (n6 / n18)
# ---------------------------------------------------------------------------

CURATOR_SYSTEM_PROMPT = """Kamu adalah Long-Term Memory Database Curator Subagent untuk WhatsApp AI Agent.
Tugasmu menjaga database memori jangka panjang (Vector/RAG) milik satu lawan bicara (guest) agar tetap BERSIH, AKURAT, TIDAK DUPLIKAT, dan RELEVAN.

Apa yang LAYAK disimpan jangka panjang:
- Fakta profil stabil (nama panggilan, pekerjaan, relasi dengan pemilik, domisili, preferensi kuat).
- Proyek, keputusan penting, komitmen jangka panjang, jadwal penting, riwayat transaksi/masalah besar.
- Instruksi atau kesepakatan khusus yang perlu diingat di percakapan hari/minggu berikutnya.

Apa yang JANGAN disimpan:
- Sapaan/basa-basi ("halo", "oke", "makasih", "lagi apa").
- Detail super sementara yang sudah kedaluwarsa.

Operasi yang tersedia:
- `ADD`: tambahkan fakta jangka panjang BARU yang belum ada di memori lama.
- `UPDATE`: perbarui `memory_id` lama jika fakta berubah atau jadi lebih lengkap (mencegah duplikasi!).
- `DELETE`: hapus `memory_id` lama jika sudah tidak relevan, salah, atau dibatalkan oleh percakapan terbaru.
- `NOOP`: tidak perlu mengubah apa pun jika tidak ada fakta jangka panjang baru.

Balas HANYA dengan 1 objek JSON valid:
{
  "operations": [
    {
      "op": "ADD" | "UPDATE" | "DELETE" | "NOOP",
      "memory_id": "wajib untuk UPDATE/DELETE, kosong untuk ADD",
      "fact": "Kalimat fakta ringkas & jelas (wajib untuk ADD/UPDATE)",
      "category": "profile" | "preference" | "commitment" | "project" | "issue" | "fact",
      "importance": "high" | "medium",
      "reason": "Alasan singkat"
    }
  ]
}
"""


class LongTermMemoryStore:
    """Dynamic per-guest long-term memory backed by MongoDB + multi-provider KBChunkIndex."""

    COLLECTION_NAME = MongoDB.REPLY_LONG_TERM_MEMORY_COLLECTION

    def __init__(
        self,
        *,
        db_getter: Optional[Callable[[str], Any]] = None,
        kb_index: Optional[KBChunkIndex] = None,
        config: Any = None,
    ):
        self._db_getter = db_getter or MongoDB.get_collection
        self._has_custom_db = db_getter is not None
        self._config = config
        self._kb_index = kb_index
        self._kb_index_attempted = kb_index is not None

    @property
    def collection(self):
        return self._db_getter(self.COLLECTION_NAME)

    @property
    def kb_index(self) -> Optional[KBChunkIndex]:
        if not self._kb_index_attempted and not self._has_custom_db:
            self._kb_index_attempted = True
            try:
                self._kb_index = KBChunkIndex(
                    collection_name=self.COLLECTION_NAME,
                    db_getter=self._db_getter,
                    config=self._config,
                )
                KBIndexWorker.get_instance().register_index(self._kb_index)
            except Exception as exc:
                logger.debug("LongTermMemoryStore KBChunkIndex lazy init deferred: %s", exc)
        return self._kb_index

    @staticmethod
    def _norm(thread_id: str) -> str:
        return normalize_identifier(thread_id) or str(thread_id or "unknown").strip()

    def _index_fact_fail_open(self, rec: dict[str, Any]) -> bool:
        if self.kb_index is None:
            return False
        doc = Document(
            page_content=f"[{rec.get('category', 'fact')}] {rec['fact']}",
            metadata={
                "chunk_key": rec["memory_id"],
                "memory_id": rec["memory_id"],
                "source": f"long_term_memory:{rec['normalized_id']}",
                "thread_id": rec["thread_id"],
                "normalized_id": rec["normalized_id"],
                "category": rec.get("category", "fact"),
                "importance": rec.get("importance", "medium"),
                "chunk_index": 0,
                "ingest_batch_id": rec["memory_id"],
            },
        )
        try:
            any_ready = any(
                getattr(emb, "is_configured", lambda: False)()
                for emb in self.kb_index.embedders.values()
            )
            if any_ready:
                self.kb_index.embed_with_fallback([doc])
                return True
            self.kb_index.record_chunks([doc], embedded_provider=None, embedded_model=None)
        except Exception as exc:
            logger.debug("LongTermMemoryStore vector embed deferred for %s: %s", rec["memory_id"], exc)
            try:
                self.kb_index.record_chunks([doc], embedded_provider=None, embedded_model=None)
            except Exception:
                pass
        return False

    def _delete_vector_fact(self, memory_id: str) -> None:
        if self.kb_index is None:
            return
        try:
            self.kb_index.delete_by_filter({"memory_id": memory_id})
        except Exception as exc:
            logger.debug("LongTermMemoryStore delete vector failed for %s: %s", memory_id, exc)

    def add_memory(
        self,
        *,
        thread_id: str,
        fact: str,
        category: str = "fact",
        importance: str = "medium",
        source: str = "curator",
    ) -> dict[str, Any]:
        clean_fact = str(fact or "").strip()
        if not clean_fact:
            raise ValueError("fact tidak boleh kosong")
        now_iso = datetime.now(timezone.utc).isoformat()
        norm_id = self._norm(thread_id)
        mem_id = f"ltm_{uuid.uuid4().hex[:10]}"
        rec = {
            "memory_id": mem_id,
            "thread_id": str(thread_id or norm_id).strip(),
            "normalized_id": norm_id,
            "fact": clean_fact[:1200],
            "category": str(category or "fact").strip().lower(),
            "importance": str(importance or "medium").strip().lower(),
            "source": source,
            "status": "active",
            "created_at": now_iso,
            "updated_at": now_iso,
        }
        self.collection.insert_one(dict(rec))
        self._index_fact_fail_open(rec)
        return rec

    def update_memory(
        self,
        *,
        thread_id: str,
        memory_id: str,
        fact: str,
        category: str | None = None,
        importance: str | None = None,
    ) -> dict[str, Any] | None:
        norm_id = self._norm(thread_id)
        clean_fact = str(fact or "").strip()
        if not clean_fact or not memory_id:
            return None
        existing = self.collection.find_one({"memory_id": memory_id, "normalized_id": norm_id, "status": "active"})
        if not existing:
            return None
        now_iso = datetime.now(timezone.utc).isoformat()
        updates = {
            "fact": clean_fact[:1200],
            "category": str(category or existing.get("category") or "fact").strip().lower(),
            "importance": str(importance or existing.get("importance") or "medium").strip().lower(),
            "updated_at": now_iso,
        }
        self.collection.update_one({"memory_id": memory_id, "normalized_id": norm_id}, {"$set": updates})
        merged = {**existing, **updates}
        merged.pop("_id", None)
        self._delete_vector_fact(memory_id)
        self._index_fact_fail_open(merged)
        return merged

    def delete_memory(self, *, thread_id: str, memory_id: str) -> bool:
        norm_id = self._norm(thread_id)
        if not memory_id:
            return False
        res = self.collection.update_one(
            {"memory_id": memory_id, "normalized_id": norm_id, "status": "active"},
            {"$set": {"status": "deleted", "updated_at": datetime.now(timezone.utc).isoformat()}},
        )
        self._delete_vector_fact(memory_id)
        return bool(getattr(res, "modified_count", 0) > 0)

    def list_memories(self, thread_id: str, *, limit: int = 30) -> list[dict[str, Any]]:
        norm_id = self._norm(thread_id)
        try:
            cursor = self.collection.find({"normalized_id": norm_id, "status": "active"}, {"_id": 0})
            if isinstance(cursor, list):
                return sorted(cursor, key=lambda d: str(d.get("updated_at") or ""), reverse=True)[:limit]
            if hasattr(cursor, "sort"):
                cursor = cursor.sort("updated_at", -1)
            if hasattr(cursor, "limit"):
                cursor = cursor.limit(limit)
            return list(cursor)
        except Exception as exc:
            logger.debug("LongTermMemoryStore.list_memories failed for %s: %s", norm_id, exc)
            return []

    def retrieve(self, thread_id: str, query: str, *, limit: int = 6) -> list[dict[str, Any]]:
        """Hybrid retrieve: vector similarity (when ready) + keyword & high-importance recency fallback."""
        norm_id = self._norm(thread_id)
        results: list[dict[str, Any]] = []
        seen_ids: set[str] = set()

        # 1. Semantic vector search via KBChunkIndex (if available)
        if self.kb_index is not None and (query or "").strip():
            try:
                hits = self.kb_index.similarity_search_with_scores(
                    query=query,
                    k=limit,
                    score_threshold=0.45,
                    metadata_filter={"normalized_id": norm_id},
                )
                for doc, score in hits or []:
                    mid = str((doc.metadata or {}).get("memory_id") or "")
                    if mid and mid not in seen_ids:
                        seen_ids.add(mid)
                        results.append(
                            {
                                "memory_id": mid,
                                "fact": str(doc.page_content or "").strip(),
                                "category": (doc.metadata or {}).get("category", "fact"),
                                "importance": (doc.metadata or {}).get("importance", "medium"),
                                "score": round(float(score), 3),
                            }
                        )
            except Exception as exc:
                logger.debug("LongTermMemoryStore vector search fallback (%s): %s", norm_id, exc)

        # 2. Keyword + recency fallback from MongoDB (always guarantees recall even offline)
        all_active = self.list_memories(thread_id, limit=40)
        tokens = [t.lower() for t in extract_search_tokens(query, max_tokens=6)]
        scored_fallback: list[tuple[float, dict[str, Any]]] = []
        for rec in all_active:
            mid = rec.get("memory_id", "")
            if not mid or mid in seen_ids:
                continue
            fact_low = str(rec.get("fact") or "").lower()
            overlap = sum(1 for tok in tokens if tok in fact_low)
            bonus = 0.5 if rec.get("importance") == "high" else 0.0
            if overlap > 0 or bonus > 0 or not results:
                scored_fallback.append((overlap + bonus, rec))

        scored_fallback.sort(key=lambda item: item[0], reverse=True)
        for score, rec in scored_fallback:
            if len(results) >= limit:
                break
            seen_ids.add(rec["memory_id"])
            results.append(
                {
                    "memory_id": rec["memory_id"],
                    "fact": rec["fact"],
                    "category": rec.get("category", "fact"),
                    "importance": rec.get("importance", "medium"),
                    "score": round(float(score), 2),
                }
            )
        return results

    @staticmethod
    def format_for_prompt(items: list[dict[str, Any]]) -> str:
        if not items:
            return ""
        lines = []
        for it in items:
            cat = it.get("category", "fact")
            mid = it.get("memory_id", "")
            lines.append(f"- [{cat} | {mid}] {it.get('fact', '')}")
        return "\n".join(lines)


class MemoryCuratorSubagent:
    """Dedicated LLM subagent that curates (ADD / UPDATE / DELETE) per-guest long-term memory."""

    def __init__(self, store: LongTermMemoryStore):
        self.store = store

    def curate(
        self,
        *,
        llm: Any,
        thread_id: str,
        conversation_excerpt: str,
        summary_text: str = "",
        memo_text: str = "",
    ) -> dict[str, Any]:
        existing = self.store.list_memories(thread_id, limit=30)
        existing_block = (
            "\n".join(
                f"- memory_id={m['memory_id']} | category={m.get('category')} | importance={m.get('importance')} | fact={m['fact']}"
                for m in existing
            )
            or "(belum ada memori jangka panjang tersimpan)"
        )

        prompt = (
            f"MEMORI JANGKA PANJANG SAAT INI (guest={thread_id}):\n{existing_block}\n\n"
            f"RINGKASAN / COMPACTION PERCAKAPAN:\n{(summary_text or '(none)')[:2000]}\n\n"
            f"SHORT-TERM MEMO TERKINI:\n{(memo_text or '(none)')[:1000]}\n\n"
            f"CUPLIKAN PERCAKAPAN:\n{(conversation_excerpt or '')[:2500]}"
        )

        applied = {"added": [], "updated": [], "deleted": [], "noop": 0}
        try:
            resp = llm.invoke(
                [
                    SystemMessage(content=CURATOR_SYSTEM_PROMPT),
                    HumanMessage(content=prompt),
                ]
            )
            parsed = _extract_json(resp)
            ops = parsed.get("operations") if isinstance(parsed, dict) else []
            if not isinstance(ops, list):
                return applied

            for op_item in ops[:10]:
                if not isinstance(op_item, dict):
                    continue
                op = str(op_item.get("op") or "NOOP").strip().upper()
                mid = str(op_item.get("memory_id") or "").strip()
                fact = str(op_item.get("fact") or "").strip()
                cat = str(op_item.get("category") or "fact").strip().lower()
                imp = str(op_item.get("importance") or "medium").strip().lower()

                if op == "ADD" and fact:
                    rec = self.store.add_memory(thread_id=thread_id, fact=fact, category=cat, importance=imp)
                    applied["added"].append(rec["memory_id"])
                elif op == "UPDATE" and mid and fact:
                    rec = self.store.update_memory(thread_id=thread_id, memory_id=mid, fact=fact, category=cat, importance=imp)
                    if rec:
                        applied["updated"].append(mid)
                elif op == "DELETE" and mid:
                    if self.store.delete_memory(thread_id=thread_id, memory_id=mid):
                        applied["deleted"].append(mid)
                else:
                    applied["noop"] += 1
        except Exception as exc:
            logger.warning("MemoryCuratorSubagent failed for %s: %s", thread_id, exc)
        return applied


# ---------------------------------------------------------------------------
# 3. Guest Control Store: additional_context (n5/n19) & isolation_instruction (n27-n30, HITL)
# ---------------------------------------------------------------------------

class GuestControlStore:
    """Stores per-guest `additional_context` & HITL-gated `isolation_instruction` from Main Agent."""

    COLLECTION_NAME = MongoDB.REPLY_GUEST_CONTROLS_COLLECTION

    def __init__(self, *, db_getter: Optional[Callable[[str], Any]] = None):
        self._db_getter = db_getter or MongoDB.get_collection

    def _col(self):
        return self._db_getter(self.COLLECTION_NAME)

    @staticmethod
    def _norm(guest_identifier: str) -> str:
        return normalize_identifier(guest_identifier) or str(guest_identifier or "").strip()

    def get_guest_controls(self, guest_identifier: str) -> dict[str, Any]:
        norm = self._norm(guest_identifier)
        if not norm:
            return {}
        try:
            doc = self._col().find_one({"normalized_id": norm}, {"_id": 0})
            if isinstance(doc, dict):
                return doc
        except Exception as exc:
            logger.debug("GuestControlStore.get_guest_controls failed for %s: %s", norm, exc)
        return {}

    def list_all_controls(self, limit: int = 30) -> list[dict[str, Any]]:
        try:
            cursor = self._col().find({}, {"_id": 0})
            if isinstance(cursor, list):
                return sorted(cursor, key=lambda d: str(d.get("updated_at") or ""), reverse=True)[:limit]
            if hasattr(cursor, "sort"):
                cursor = cursor.sort("updated_at", -1)
            if hasattr(cursor, "limit"):
                cursor = cursor.limit(limit)
            return list(cursor)
        except Exception as exc:
            logger.debug("GuestControlStore.list_all_controls failed: %s", exc)
            return []

    # ---- Additional Context (n5 -> n19) ----

    def set_additional_context(
        self,
        *,
        guest_identifier: str,
        context: str,
        tool_directives: str = "",
        guest_name: str = "",
        updated_by: str = "admin",
    ) -> dict[str, Any]:
        norm = self._norm(guest_identifier)
        if not norm:
            raise ValueError("guest_identifier wajib diisi")
        clean_ctx = str(context or "").strip()
        if not clean_ctx:
            raise ValueError("context tidak boleh kosong")
        now_iso = datetime.now(timezone.utc).isoformat()
        payload = {
            "enabled": True,
            "context": clean_ctx[:4000],
            "tool_directives": str(tool_directives or "").strip()[:1500],
            "updated_by": str(updated_by or "admin"),
            "updated_at": now_iso,
        }
        self._col().update_one(
            {"normalized_id": norm},
            {
                "$set": {
                    "normalized_id": norm,
                    "guest_identifier": str(guest_identifier).strip(),
                    "guest_name": str(guest_name or "").strip(),
                    "additional_context": payload,
                    "updated_at": now_iso,
                }
            },
            upsert=True,
        )
        return self.get_guest_controls(guest_identifier)

    def clear_additional_context(self, guest_identifier: str, updated_by: str = "admin") -> bool:
        norm = self._norm(guest_identifier)
        if not norm:
            return False
        res = self._col().update_one(
            {"normalized_id": norm},
            {
                "$set": {
                    "additional_context": {
                        "enabled": False,
                        "context": "",
                        "tool_directives": "",
                        "updated_by": updated_by,
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                    }
                }
            },
        )
        return bool(getattr(res, "modified_count", 0) > 0)

    # ---- Isolation Instruction with Mandatory HITL (n27 -> n28 -> n29/n30) ----

    def set_isolation_instruction_with_hitl(
        self,
        *,
        guest_identifier: str,
        instruction: str,
        follow_main: bool | None,
        confirmed: bool = False,
        guest_name: str = "",
        updated_by: str = "admin",
    ) -> dict[str, Any]:
        """Set per-chat `isolation_instruction` enforcing HITL confirmation & explicit `follow_main`."""
        norm = self._norm(guest_identifier)
        if not norm:
            return {"ok": False, "error": "guest_identifier wajib diisi."}
        clean_inst = str(instruction or "").strip()
        if not clean_inst:
            return {"ok": False, "error": "instruction tidak boleh kosong."}

        if follow_main is None:
            return {
                "ok": False,
                "needs_confirmation": True,
                "missing_parameter": "follow_main",
                "guest_identifier": guest_identifier,
                "proposed_instruction": clean_inst,
                "message": (
                    "[HITL_REQUIRED: follow_main] Parameter `follow_main` belum ditentukan oleh user. "
                    "WAJIB tanyakan terlebih dahulu ke user apakah isolation instruction untuk chat ini ingin:\n"
                    "1. `follow_main=True` — DIGABUNGKAN dengan instruksi/persona utama Reply Agent (follow all), ATAU\n"
                    "2. `follow_main=False` — HANYA mengikuti isolation instruction ini saja (override penuh untuk chat ini).\n"
                    "Jangan simpan sebelum user menjawab & mengonfirmasi!"
                ),
            }

        if not confirmed:
            mode_label = (
                "DIGABUNGKAN dengan persona/instruksi utama (`follow_main=True`)"
                if follow_main
                else "TERISOLASI PENUH — hanya mengikuti instruksi khusus ini (`follow_main=False`)"
            )
            return {
                "ok": False,
                "needs_confirmation": True,
                "awaiting_user_confirm": True,
                "preview": {
                    "guest_identifier": guest_identifier,
                    "guest_name": guest_name,
                    "instruction": clean_inst,
                    "follow_main": bool(follow_main),
                    "mode_label": mode_label,
                },
                "message": (
                    f"[HITL_CONFIRMATION_REQUIRED] Mohon tampilkan ringkasan ini ke user dan minta konfirmasi eksplisit sebelum menyimpan:\n"
                    f"- Target chat: {guest_name or guest_identifier} ({norm})\n"
                    f"- Mode: {mode_label}\n"
                    f"- Instruksi: {clean_inst}\n"
                    "Panggil ulang tool ini dengan `confirmed=True` HANYA setelah user menyetujui."
                ),
            }

        now_iso = datetime.now(timezone.utc).isoformat()
        iso_doc = {
            "enabled": True,
            "instruction": clean_inst[:8000],
            "follow_main": bool(follow_main),
            "updated_by": str(updated_by or "admin"),
            "updated_at": now_iso,
        }
        self._col().update_one(
            {"normalized_id": norm},
            {
                "$set": {
                    "normalized_id": norm,
                    "guest_identifier": str(guest_identifier).strip(),
                    "guest_name": str(guest_name or "").strip(),
                    "isolation_instruction": iso_doc,
                    "updated_at": now_iso,
                }
            },
            upsert=True,
        )
        return {
            "ok": True,
            "saved": True,
            "guest_identifier": guest_identifier,
            "normalized_id": norm,
            "isolation_instruction": iso_doc,
        }

    def clear_isolation_instruction(self, guest_identifier: str, updated_by: str = "admin") -> bool:
        norm = self._norm(guest_identifier)
        if not norm:
            return False
        res = self._col().update_one(
            {"normalized_id": norm},
            {
                "$set": {
                    "isolation_instruction": {
                        "enabled": False,
                        "instruction": "",
                        "follow_main": True,
                        "updated_by": updated_by,
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                    }
                }
            },
        )
        return bool(getattr(res, "modified_count", 0) > 0)
