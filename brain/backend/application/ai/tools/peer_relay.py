"""Peer-to-Peer Proactive Relay & Passive Context Service.

Key guarantees:
1. Passive Context Capture (``record_passive_context``):
   Even when ``auto-reply-config`` is OFF, incoming messages from unauthorized
   contacts are persisted into ``reply_conversation_memory`` and the Reply
   Agent's thread state WITHOUT sending any automatic reply, so the AI agent
   retains full conversational context.
2. Peer-to-Peer Proactive Relay (``proactive_notify``):
   Distinct from Reply Agent Admin Dashboard broadcast escalation. When an
   authorized user (requester) asks the agent to deliver a message to a target
   (receiver), the pair ``requester <-> receiver`` is tracked in MongoDB
   ``peer_relay_sessions`` by default (even when ``auto-reply-config`` is OFF).
   When the receiver replies, the agent injects full context into the
   requester's Main Agent thread and proactively notifies ONLY that requester.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

from backend.application.ai.ai import AI
from backend.application.ai.helper import minimax_helper
from backend.infrastructure.database.database import MongoDB

logger = logging.getLogger("uvicorn.error")


def _normalize_phone_key(raw: str) -> str:
    s = (raw or "").strip()
    if "@" in s:
        s = s.split("@", 1)[0]
    if ":" in s:
        s = s.split(":", 1)[0]
    digits = re.sub(r"\D+", "", s)
    if len(digits) >= 6 and digits.startswith("0"):
        return "62" + digits[1:]
    return digits


class ManagePeerRelayInput(BaseModel):
    action: Literal["list", "get", "open", "close"] = Field(
        description="Action on peer-to-peer relay sessions: list active relays, get detail/turns, open a link, or close a relay."
    )
    target: str | None = Field(
        default=None,
        description="Session ID, receiver JID/phone number, or 'all' (required for get/open/close).",
    )
    receiver_name: str | None = Field(
        default=None,
        description="Optional display name of receiver when action='open'.",
    )
    original_message: str | None = Field(
        default=None,
        description="Optional context/original message when action='open'.",
    )
    include_closed: bool = Field(
        default=False,
        description="When action='list', whether to include closed/expired relays.",
    )


class PeerRelayService:
    COLLECTION = "peer_relay_sessions"
    DEFAULT_TTL_HOURS = 72

    def __init__(self, chat_agent=None, reply_agent=None, wa_integration=None):
        self.db = MongoDB()
        self.ai = AI()
        self.chat_agent = chat_agent
        self.reply_agent = reply_agent
        self.wa_integration = wa_integration or (
            getattr(chat_agent, "wa_integration_tool", None) if chat_agent is not None else None
        )

    # ------------------------------------------------------------------
    # 1. Passive Context Capture (when auto-reply-config is OFF)
    # ------------------------------------------------------------------

    def record_passive_context(
        self,
        *,
        thread_id: str,
        user_number: str,
        message: str,
        contact_name: str = "",
        chat_jid: str = "",
        is_group: bool = False,
    ) -> dict[str, Any]:
        clean_msg = (message or "").strip()
        if not clean_msg:
            return {"success": False, "message": "empty message"}

        clean_thread = (thread_id or user_number or "").strip()
        clean_user = (user_number or clean_thread).strip()
        clean_name = (contact_name or "").strip()
        persisted_memory = False
        updated_graph = False

        if self.reply_agent is not None:
            memory_store = getattr(self.reply_agent, "memory_store", None)
            if memory_store is not None:
                try:
                    memory_store.record_turn(
                        thread_id=clean_thread,
                        user_number=clean_user,
                        user_message=clean_msg,
                        assistant_response="",
                        contact_name=clean_name,
                        role="passive_incoming",
                        metadata={
                            "chat_jid": chat_jid or clean_thread,
                            "is_group": bool(is_group),
                            "auto_reply_enabled": False,
                        },
                    )
                    persisted_memory = True
                except Exception as exc:
                    logger.warning("PeerRelayService passive memory persist failed: %s", exc)

            react_graph = getattr(self.reply_agent, "react_graph", None)
            if react_graph is not None:
                try:
                    label = clean_name or clean_user
                    react_graph.update_state(
                        {"configurable": {"thread_id": clean_thread}},
                        {
                            "messages": [
                                HumanMessage(
                                    content=f"[Passive Incoming Message | auto-reply OFF | from {label} ({clean_user})]: {clean_msg}"
                                )
                            ]
                        },
                    )
                    updated_graph = True
                except Exception as exc:
                    logger.warning("PeerRelayService passive reply_graph update failed: %s", exc)

        logger.info(
            "PeerRelayService captured passive context thread=%s user=%s memory=%s graph=%s",
            clean_thread,
            clean_user,
            persisted_memory,
            updated_graph,
        )
        return {
            "success": persisted_memory or updated_graph,
            "persisted_memory": persisted_memory,
            "updated_graph": updated_graph,
        }

    # ------------------------------------------------------------------
    # 2. Peer-to-Peer Proactive Notification (Requester <-> Receiver)
    # ------------------------------------------------------------------

    def _compose_proactive_message(
        self,
        *,
        session_id: str,
        requester_chat_jid: str,
        requester_sender_jid: str,
        receiver_jid: str,
        receiver_name: str,
        original_message: str,
        reply_text: str,
        turns: list[dict[str, Any]] | None = None,
    ) -> str:
        display_receiver = (receiver_name or "").strip() or receiver_jid
        orig_snippet = (original_message or "").strip()
        if len(orig_snippet) > 220:
            orig_snippet = orig_snippet[:217] + "..."

        history_lines = []
        for t in (turns or [])[-6:]:
            direction = t.get("direction", "")
            msg = str(t.get("message") or "").strip()
            if not msg:
                continue
            who = "Requester" if direction == "outbound_to_receiver" else display_receiver
            history_lines.append(f"- {who}: {msg}")
        history_block = "\n".join(history_lines) or f"- Requester: {orig_snippet}\n- {display_receiver}: {reply_text}"

        # Use lightweight non-reasoning LLM to produce a crisp, natural proactive relay message.
        try:
            llm = self.ai.LLM(temperature=0.3, reasoning=False)
            sys_prompt = (
                "Kamu adalah asisten WhatsApp yang proaktif menyampaikan balasan pesan peer-to-peer "
                "dari penerima ke pengirim awal (requester).\n"
                "Aturan:\n"
                "1. Tulis dalam bahasa Indonesia yang natural, ringkas, dan jelas (maks 5 baris).\n"
                "2. Wajib sertakan nama/nomor penerima dan isi balasan persis/akurat (jangan mengubah fakta).\n"
                "3. Hubungkan singkat dengan konteks pesan sebelumnya bila relevan.\n"
                "4. Akhiri dengan tawaran singkat bila requester ingin agent meneruskan balasan berikutnya.\n"
                "5. Jangan sebut sistem internal, jangan pakai markdown rumit."
            )
            user_prompt = (
                f"Penerima: {display_receiver} ({receiver_jid})\n"
                f"Riwayat relay terakhir:\n{history_block}\n\n"
                f"Balasan terbaru dari {display_receiver}:\n{reply_text}"
            )
            res = llm.invoke([SystemMessage(content=sys_prompt), HumanMessage(content=user_prompt)])
            content = getattr(res, "content", "")
            if isinstance(content, list):
                content = "\n".join(
                    part.get("text", "") if isinstance(part, dict) else str(part)
                    for part in content
                )
            composed = minimax_helper.strip_think(str(content or "")).strip()
            if composed:
                return f"📩 *Info Balasan ({display_receiver})*\n\n{composed}\n\n_Relay ID: `{session_id}` • `/relay-close {session_id}` untuk tutup._"
        except Exception as exc:
            logger.warning("PeerRelayService proactive LLM compose failed (using template fallback): %s", exc)

        return (
            f"📩 *Balasan Pesan (Peer-to-Peer Relay)*\n"
            f"Dari: *{display_receiver}* (`{receiver_jid}`)\n"
            f"Pesan sebelumnya:\n> {orig_snippet or '-'}\n\n"
            f"Balasan:\n> {reply_text}\n\n"
            f"_Relay ID: `{session_id}` • Kamu bisa langsung minta saya membalas ke {display_receiver}, atau `/relay-close {session_id}` jika selesai._"
        )

    def proactive_notify(
        self,
        *,
        session_id: str,
        requester_chat_jid: str,
        requester_sender_jid: str,
        receiver_jid: str,
        receiver_name: str,
        original_message: str,
        reply_text: str,
        reply_count: int = 1,
        turns: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        req_chat = (requester_chat_jid or "").strip()
        if not req_chat:
            return {"success": False, "delivered": False, "message": "requester_chat_jid is required"}

        display_receiver = (receiver_name or "").strip() or receiver_jid

        # 1) Inject structured context into the Requester's Main AI Agent thread so
        # subsequent follow-ups ("balas ke dia ...") have complete continuity.
        if self.chat_agent is not None and getattr(self.chat_agent, "react_graph", None) is not None:
            try:
                system_note = (
                    f"[PEER_RELAY_REPLY] Session={session_id} | "
                    f"Receiver={display_receiver} ({receiver_jid}) replied to your relayed message.\n"
                    f"Original message sent to {display_receiver}: {original_message}\n"
                    f"Reply from {display_receiver}: {reply_text}\n"
                    f"Note: This is a peer-to-peer relay (requester_chat={req_chat}, requester_sender={requester_sender_jid}). "
                    f"If the user asks to reply back to {display_receiver}, use recipient='{receiver_jid}'."
                )
                self.chat_agent.react_graph.update_state(
                    {"configurable": {"thread_id": req_chat}},
                    {"messages": [AIMessage(content=system_note)]},
                )
            except Exception as exc:
                logger.warning("PeerRelayService failed updating requester ChatAgent state: %s", exc)

        # 2) Compose proactive message and deliver ONLY to requester_chat_jid (NEVER admin broadcast).
        body_text = self._compose_proactive_message(
            session_id=session_id,
            requester_chat_jid=req_chat,
            requester_sender_jid=requester_sender_jid,
            receiver_jid=receiver_jid,
            receiver_name=display_receiver,
            original_message=original_message,
            reply_text=reply_text,
            turns=turns,
        )

        mentions: list[str] = []
        if req_chat.endswith("@g.us") and (requester_sender_jid or "").strip():
            mentions = [requester_sender_jid.strip()]
            tag_user = requester_sender_jid.split("@", 1)[0]
            body_text = f"@{tag_user}\n{body_text}"

        delivered = False
        if self.wa_integration is not None:
            try:
                send_res = self.wa_integration.request_send_message(
                    req_chat,
                    body_text,
                    req_chat,
                    hitl=False,
                    mentions=mentions or None,
                )
                delivered = bool(getattr(send_res, "success", False))
            except Exception as exc:
                logger.warning("PeerRelayService proactive WhatsApp delivery failed: %s", exc)

        logger.info(
            "PeerRelayService proactive_notify session=%s requester=%s receiver=%s delivered=%s",
            session_id,
            req_chat,
            receiver_jid,
            delivered,
        )
        return {
            "success": True,
            "delivered": delivered,
            "message": body_text,
        }

    # ------------------------------------------------------------------
    # 3. AI Agent Tool: manage_peer_relay
    # ------------------------------------------------------------------

    def make_manage_peer_relay_tool(self, requester_chat_jid: str, requester_sender_jid: str) -> StructuredTool:
        req_chat = (requester_chat_jid or "").strip()
        req_sender = (requester_sender_jid or req_chat).strip()

        def _manage(
            action: str,
            target: str | None = None,
            receiver_name: str | None = None,
            original_message: str | None = None,
            include_closed: bool = False,
        ) -> dict[str, Any]:
            col = self.db.get_collection(self.COLLECTION)
            now = datetime.now(timezone.utc)
            req_match = {"$or": [{"requester_chat_jid": req_chat}, {"requester_sender_jid": req_sender}]}

            if action == "list":
                filt: dict[str, Any] = dict(req_match)
                if not include_closed:
                    filt["status"] = "active"
                    filt["expires_at"] = {"$gt": now}
                docs = list(col.find(filt, {"_id": 0}).sort("updated_at", -1).limit(20))
                for d in docs:
                    for k in ("created_at", "updated_at", "expires_at", "last_reply_at"):
                        if isinstance(d.get(k), datetime):
                            d[k] = d[k].isoformat()
                return {"success": True, "count": len(docs), "sessions": docs}

            clean_target = (target or "").strip()
            if not clean_target:
                return {"success": False, "message": "target (session_id or receiver JID/phone) is required."}

            phone_key = _normalize_phone_key(clean_target)
            target_or: list[dict[str, Any]] = [{"session_id": clean_target}, {"receiver_jid": clean_target}]
            if phone_key:
                target_or.append({"receiver_phone_key": phone_key})

            if action == "get":
                doc = col.find_one({"$and": [req_match, {"$or": target_or}]}, {"_id": 0}, sort=[("updated_at", -1)])
                if not doc:
                    return {"success": False, "message": f"No peer relay session found for '{clean_target}'."}
                for k in ("created_at", "updated_at", "expires_at", "last_reply_at"):
                    if isinstance(doc.get(k), datetime):
                        doc[k] = doc[k].isoformat()
                return {"success": True, "session": doc}

            if action == "close":
                if clean_target.lower() == "all":
                    res = col.update_many(
                        {"$and": [req_match, {"status": "active"}]},
                        {"$set": {"status": "closed", "auto_relay_enabled": False, "updated_at": now}},
                    )
                else:
                    res = col.update_many(
                        {"$and": [req_match, {"status": "active"}, {"$or": target_or}]},
                        {"$set": {"status": "closed", "auto_relay_enabled": False, "updated_at": now}},
                    )
                return {"success": True, "closed_count": int(res.modified_count)}

            # action == "open"
            session_id = f"relay_{int(now.timestamp() * 1e6)}"
            doc = {
                "session_id": session_id,
                "requester_chat_jid": req_chat,
                "requester_sender_jid": req_sender,
                "receiver_jid": clean_target,
                "receiver_phone_key": phone_key,
                "receiver_name": (receiver_name or "").strip(),
                "original_message": (original_message or "").strip(),
                "status": "active",
                "auto_relay_enabled": True,
                "reply_count": 0,
                "turns": [
                    {
                        "direction": "outbound_to_receiver",
                        "actor_jid": req_sender,
                        "message": (original_message or "").strip(),
                        "created_at": now,
                    }
                ],
                "created_at": now,
                "updated_at": now,
                "expires_at": now + timedelta(hours=self.DEFAULT_TTL_HOURS),
            }
            col.update_one(
                {"requester_chat_jid": req_chat, "receiver_phone_key": phone_key, "status": "active"},
                {"$set": doc},
                upsert=True,
            )
            return {"success": True, "session_id": session_id, "receiver_jid": clean_target, "status": "active"}

        return StructuredTool.from_function(
            func=_manage,
            name="manage_peer_relay",
            description=(
                "Manage Peer-to-Peer message relay sessions linking this requester and target recipients. "
                "Active by default even when auto-reply-config is OFF; replies from recipients are routed "
                "proactively back ONLY to this requester (not broadcast to Reply Agent Admin Dashboard)."
            ),
            args_schema=ManagePeerRelayInput,
        )
