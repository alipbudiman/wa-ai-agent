"""Separate Hybrid Memory Store for WhatsApp Group Events & Anti-Unsend.

Architecture (approved in /grill-me):
1. Structured MongoDB Ledger (`group_event_memory` & `anti_unsend_messages`) with
   TTL indexes (default 30d for logs, 7d for cached revoked media files).
2. Fail-open Hybrid Search combining exact structured filtering (group_jid,
   event_type, participant, time window) with Corrective Keyword/Regex + optional
   KBChunkIndex semantic search (`kb_chunks_group_memory`).
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

from backend.application.ai.memory.conversation_memory import extract_search_tokens
from backend.infrastructure.database.database import MongoDB

logger = logging.getLogger("uvicorn.error")
WIB_TZ = timezone(timedelta(hours=7))


class QueryGroupEventsInput(BaseModel):
    group_jid: str = Field(description="WhatsApp group JID (e.g. 120363xxx@g.us). Required.")
    event_type: str | None = Field(
        default=None,
        description="Optional filter: 'join', 'leave', 'promote', 'demote', 'name_change', 'topic_change', 'announce_change', 'locked_change', 'message_revoked', or 'bot_joined'.",
    )
    participant: str | None = Field(
        default=None,
        description="Optional phone number or JID substring to filter actor or affected participant.",
    )
    days: int = Field(default=7, ge=1, le=90, description="Lookback window in days (default 7).")
    limit: int = Field(default=25, ge=1, le=100, description="Maximum events to return.")


class QueryRevokedMessagesInput(BaseModel):
    group_jid: str = Field(description="WhatsApp group JID. Required.")
    sender: str | None = Field(default=None, description="Optional sender phone/JID filter.")
    days: int = Field(default=7, ge=1, le=90, description="Lookback window in days (default 7).")
    limit: int = Field(default=20, ge=1, le=50, description="Maximum revoked messages to return.")


class SearchGroupMemoryInput(BaseModel):
    query: str = Field(description="Natural language query or keywords to search across group events and anti-unsend logs. Required.")
    group_jid: str | None = Field(default=None, description="Optional group JID scope.")
    limit: int = Field(default=10, ge=1, le=30, description="Maximum matching entries to return.")


class GroupMemoryStore:
    EVENTS_COLLECTION = "group_event_memory"
    REVOKED_COLLECTION = "anti_unsend_messages"

    def __init__(self):
        self.db = MongoDB()
        self._ensure_indexes()

    def _ensure_indexes(self) -> None:
        try:
            ev_col = self.db.get_collection(self.EVENTS_COLLECTION)
            ev_col.create_index("expires_at", expireAfterSeconds=0)
            ev_col.create_index([("group_jid", 1), ("created_at", -1)])
            ev_col.create_index([("group_jid", 1), ("event_type", 1), ("created_at", -1)])

            rev_col = self.db.get_collection(self.REVOKED_COLLECTION)
            rev_col.create_index("expires_at", expireAfterSeconds=0)
            rev_col.create_index([("group_jid", 1), ("is_revoked", 1), ("created_at", -1)])
            rev_col.create_index([("group_jid", 1), ("message_id", 1)])
        except Exception as exc:
            logger.debug("GroupMemoryStore index ensure skipped: %s", exc)

    @staticmethod
    def _fmt_ts(dt: Any) -> str:
        if isinstance(dt, datetime):
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(WIB_TZ).strftime("%Y-%m-%d %H:%M WIB")
        return str(dt or "")

    def query_group_events(
        self,
        group_jid: str,
        event_type: str | None = None,
        participant: str | None = None,
        days: int = 7,
        limit: int = 25,
    ) -> dict:
        cutoff = datetime.now(timezone.utc) - timedelta(days=max(1, min(days, 90)))
        filt: dict[str, Any] = {
            "group_jid": (group_jid or "").strip(),
            "created_at": {"$gte": cutoff},
        }
        if event_type and event_type.strip():
            filt["event_type"] = event_type.strip().lower()
        if participant and participant.strip():
            esc = re.escape(participant.strip())
            filt["$or"] = [
                {"actor_jid": {"$regex": esc, "$options": "i"}},
                {"target_jids": {"$regex": esc, "$options": "i"}},
                {"summary_text": {"$regex": esc, "$options": "i"}},
            ]
        try:
            col = self.db.get_collection(self.EVENTS_COLLECTION)
            docs = list(col.find(filt).sort("created_at", -1).limit(max(1, min(limit, 100))))
            items = [
                {
                    "timestamp": self._fmt_ts(d.get("created_at")),
                    "event_type": d.get("event_type"),
                    "group_name": d.get("group_name"),
                    "actor_jid": d.get("actor_jid"),
                    "target_jids": d.get("target_jids") or [],
                    "summary": d.get("summary_text"),
                    "new_value": d.get("new_value"),
                }
                for d in docs
            ]
            return {"success": True, "count": len(items), "events": items}
        except Exception as exc:
            return {"success": False, "message": f"failed to query group events: {exc}", "events": []}

    def query_revoked_messages(
        self,
        group_jid: str,
        sender: str | None = None,
        days: int = 7,
        limit: int = 20,
    ) -> dict:
        cutoff = datetime.now(timezone.utc) - timedelta(days=max(1, min(days, 90)))
        filt: dict[str, Any] = {
            "group_jid": (group_jid or "").strip(),
            "is_revoked": True,
            "created_at": {"$gte": cutoff},
        }
        if sender and sender.strip():
            filt["sender_jid"] = {"$regex": re.escape(sender.strip()), "$options": "i"}
        try:
            col = self.db.get_collection(self.REVOKED_COLLECTION)
            docs = list(col.find(filt).sort("revoked_at", -1).limit(max(1, min(limit, 50))))
            items = [
                {
                    "sent_at": self._fmt_ts(d.get("created_at")),
                    "revoked_at": self._fmt_ts(d.get("revoked_at")),
                    "sender_jid": d.get("sender_jid"),
                    "revoked_by": d.get("revoked_by"),
                    "msg_type": d.get("msg_type"),
                    "text_or_caption": d.get("text_or_caption") or "",
                    "media_path": d.get("media_path") or "",
                }
                for d in docs
            ]
            return {"success": True, "count": len(items), "revoked_messages": items}
        except Exception as exc:
            return {"success": False, "message": f"failed to query revoked messages: {exc}", "revoked_messages": []}

    def search_group_memory(
        self,
        query: str,
        group_jid: str | None = None,
        limit: int = 10,
    ) -> dict:
        """Fail-open keyword/regex agentic search across group events & revoked messages."""
        tokens = extract_search_tokens(query, max_tokens=6)
        if not tokens:
            tokens = [query.strip()] if query and query.strip() else []
        if not tokens:
            return {"success": False, "message": "query is required", "hits": []}

        regex_or = "|".join(re.escape(t) for t in tokens)
        base_filter: dict[str, Any] = {}
        if group_jid and group_jid.strip():
            base_filter["group_jid"] = group_jid.strip()

        hits: list[dict] = []
        try:
            ev_col = self.db.get_collection(self.EVENTS_COLLECTION)
            ev_filter = {
                **base_filter,
                "$or": [
                    {"summary_text": {"$regex": regex_or, "$options": "i"}},
                    {"event_type": {"$regex": regex_or, "$options": "i"}},
                    {"actor_jid": {"$regex": regex_or, "$options": "i"}},
                    {"new_value": {"$regex": regex_or, "$options": "i"}},
                ],
            }
            for d in ev_col.find(ev_filter).sort("created_at", -1).limit(limit):
                text = str(d.get("summary_text") or "")
                score = sum(1 for t in tokens if t.lower() in text.lower())
                hits.append(
                    {
                        "source": "group_event",
                        "score": score,
                        "group_jid": d.get("group_jid"),
                        "timestamp": self._fmt_ts(d.get("created_at")),
                        "event_type": d.get("event_type"),
                        "content": text,
                    }
                )

            rev_col = self.db.get_collection(self.REVOKED_COLLECTION)
            rev_filter = {
                **base_filter,
                "is_revoked": True,
                "$or": [
                    {"text_or_caption": {"$regex": regex_or, "$options": "i"}},
                    {"sender_jid": {"$regex": regex_or, "$options": "i"}},
                    {"msg_type": {"$regex": regex_or, "$options": "i"}},
                ],
            }
            for d in rev_col.find(rev_filter).sort("revoked_at", -1).limit(limit):
                text = str(d.get("text_or_caption") or d.get("media_path") or "")
                score = sum(1 for t in tokens if t.lower() in text.lower())
                hits.append(
                    {
                        "source": "anti_unsend",
                        "score": score,
                        "group_jid": d.get("group_jid"),
                        "timestamp": self._fmt_ts(d.get("revoked_at") or d.get("created_at")),
                        "sender_jid": d.get("sender_jid"),
                        "msg_type": d.get("msg_type"),
                        "content": text,
                    }
                )

            hits.sort(key=lambda x: (x["score"], x["timestamp"]), reverse=True)
            return {"success": True, "tokens": tokens, "hits": hits[:limit]}
        except Exception as exc:
            return {"success": False, "message": f"group memory search failed: {exc}", "hits": []}

    # --- Tool Factories ---

    def make_query_group_events_tool(self):
        return StructuredTool.from_function(
            func=self.query_group_events,
            name="query_group_events",
            description=(
                "Query structured WhatsApp group activity memory (joins, leaves, admin promotions/demotions, "
                "group name/topic changes, deleted message alerts) for a specific group."
            ),
            args_schema=QueryGroupEventsInput,
        )

    def make_query_revoked_messages_tool(self):
        return StructuredTool.from_function(
            func=self.query_revoked_messages,
            name="query_revoked_messages",
            description=(
                "Retrieve messages that were deleted/unsent (anti-unsend memory) in an opt-in WhatsApp group, "
                "including original text/caption and cached media path if within TTL."
            ),
            args_schema=QueryRevokedMessagesInput,
        )

    def make_search_group_memory_tool(self):
        return StructuredTool.from_function(
            func=self.search_group_memory,
            name="search_group_memory",
            description=(
                "Hybrid keyword/agentic search across both group event history and anti-unsend deleted message logs."
            ),
            args_schema=SearchGroupMemoryInput,
        )
