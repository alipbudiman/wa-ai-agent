"""Native WhatsApp Poll (`grill-me` / `grill-us`) & Hybrid Approval Engine tools."""

from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Literal

import requests
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

from backend.infrastructure.database.database import MongoDB
from config.config import Config

logger = logging.getLogger("uvicorn.error")


class CreatePollInput(BaseModel):
    chat_jid: str = Field(description="Target chat or group JID. Required.")
    question: str = Field(description="Poll question shown to participants. Required.")
    options: list[str] = Field(min_length=2, max_length=12, description="List of 2-12 poll answer options. Required.")
    selectable_count: int = Field(default=1, ge=1, le=12, description="Max options each voter can select (default 1).")


class StartGrillUsPollInput(BaseModel):
    chat_jid: str = Field(description="Target group or chat JID. Required.")
    question: str = Field(description="Decision question for group consensus ('grill-me' / 'grill-us'). Required.")
    options: list[str] = Field(min_length=2, max_length=12, description="Candidate decision options. Required.")
    quorum: int = Field(default=0, ge=0, description="Optional minimum vote count to auto-resolve immediately (0 = resolve via timeout/approval).")
    auto_approve_minutes: int | None = Field(
        default=None,
        ge=1,
        le=1440,
        description="Optional delayed auto-approve window in minutes (auto-executes if nobody vetoes before expiry).",
    )
    action_summary: str | None = Field(default=None, description="Short description of what will happen once approved/resolved.")


class CheckPollStatusInput(BaseModel):
    poll_id: str | None = Field(default=None, description="Poll session ID (optional; if omitted, returns latest poll in chat_jid).")
    chat_jid: str | None = Field(default=None, description="Chat/group JID to look up latest poll when poll_id is omitted.")


class ResolvePollApprovalInput(BaseModel):
    poll_id: str = Field(description="Poll session ID to resolve. Required.")
    decision: Literal["approve", "delayed_approve", "veto"] = Field(description="Resolution action. Required.")
    delay_minutes: int = Field(default=5, ge=1, le=1440, description="Delay in minutes when decision='delayed_approve'.")
    reason: str | None = Field(default=None, description="Optional note/reason.")


class PollTools:
    COLLECTION = "poll_sessions"

    def __init__(self):
        self.config = Config()
        self.db = MongoDB()

    def _base_url(self) -> str:
        gin_cfg = self.config.get_gin_server_config()
        host = (os.getenv("GIN_SERVER_HOST") or "").strip() or gin_cfg.host
        port = (os.getenv("GIN_SERVER_PORT") or "").strip() or gin_cfg.port
        return f"http://{host}:{port}/v1/"

    @staticmethod
    def _option_hashes(options: list[str]) -> dict[str, str]:
        return {hashlib.sha256(o.encode("utf-8")).hexdigest(): o for o in options}

    def _send_wa_poll(self, chat_jid: str, question: str, options: list[str], selectable_count: int) -> dict:
        r = requests.post(
            f"{self._base_url()}message/poll",
            json={
                "chat_jid": chat_jid,
                "question": question,
                "options": options,
                "selectable_count": selectable_count,
            },
            timeout=60,
        )
        r.raise_for_status()
        return r.json()

    def _notify_chat(self, chat_jid: str, text: str) -> None:
        try:
            requests.post(
                f"{self._base_url()}message/send",
                json={"number": chat_jid, "message": text},
                timeout=30,
            )
        except Exception:
            pass

    def _schedule_delayed_approve(self, poll_id: str, chat_jid: str, delay_seconds: int) -> None:
        def _timer():
            time.sleep(max(1, delay_seconds))
            try:
                col = self.db.get_collection(self.COLLECTION)
                doc = col.find_one({"poll_id": poll_id})
                if not doc or doc.get("status") != "open":
                    return
                votes = doc.get("votes") or {}
                counts: dict[str, int] = {}
                for opts in votes.values():
                    for o in opts:
                        counts[o] = counts.get(o, 0) + 1
                winner = max(counts, key=counts.get) if counts else (doc.get("options") or [""])[0]
                col.update_one(
                    {"poll_id": poll_id},
                    {"$set": {"status": "approved", "winning_option": winner}},
                )
                self._notify_chat(
                    chat_jid,
                    f"✅ *Delayed Auto-Approve Executed* (`{poll_id}`)\nPilihan terpilih: *{winner}*",
                )
            except Exception as exc:
                logger.warning("Delayed poll approve timer error: %s", exc)

        threading.Thread(target=_timer, name=f"poll-auto-approve-{poll_id}", daemon=True).start()

    def create_poll(self, creator: str):
        def _create(chat_jid: str, question: str, options: list[str], selectable_count: int = 1) -> dict:
            try:
                res = self._send_wa_poll(chat_jid, question, options, selectable_count)
                data = res.get("data") or {}
                poll_id = uuid.uuid4().hex[:10]
                self.db.get_collection(self.COLLECTION).insert_one(
                    {
                        "poll_id": poll_id,
                        "message_id": data.get("message_id", ""),
                        "chat_jid": chat_jid,
                        "creator_jid": creator,
                        "kind": "standard",
                        "question": question,
                        "options": options,
                        "option_hashes": data.get("option_hashes") or self._option_hashes(options),
                        "votes": {},
                        "quorum": 0,
                        "status": "open",
                        "created_at": datetime.now(timezone.utc),
                    }
                )
                return {"success": True, "poll_id": poll_id, "message_id": data.get("message_id", "")}
            except Exception as e:
                return {"success": False, "message": f"failed to create poll: {e}"}

        return StructuredTool.from_function(
            func=_create,
            name="create_poll",
            description="Send a native WhatsApp Poll to a chat or group and track votes.",
            args_schema=CreatePollInput,
        )

    def start_grill_us_poll(self, creator: str):
        def _grill(
            chat_jid: str,
            question: str,
            options: list[str],
            quorum: int = 0,
            auto_approve_minutes: int | None = None,
            action_summary: str | None = None,
        ) -> dict:
            try:
                res = self._send_wa_poll(chat_jid, question, options, 1)
                data = res.get("data") or {}
                poll_id = uuid.uuid4().hex[:10]
                now = datetime.now(timezone.utc)
                beh = self.config.get_bot_behavior_config()
                default_min = beh.poll_default_timeout_minutes or 5
                deadline = now + timedelta(minutes=auto_approve_minutes or default_min)
                auto_at = (now + timedelta(minutes=auto_approve_minutes)) if auto_approve_minutes else None
                self.db.get_collection(self.COLLECTION).insert_one(
                    {
                        "poll_id": poll_id,
                        "message_id": data.get("message_id", ""),
                        "chat_jid": chat_jid,
                        "creator_jid": creator,
                        "kind": "grill_us",
                        "question": question,
                        "options": options,
                        "option_hashes": data.get("option_hashes") or self._option_hashes(options),
                        "votes": {},
                        "quorum": quorum,
                        "status": "open",
                        "action_summary": action_summary or "",
                        "deadline_at": deadline,
                        "auto_approve_at": auto_at,
                        "created_at": now,
                    }
                )
                if auto_approve_minutes:
                    self._schedule_delayed_approve(poll_id, chat_jid, auto_approve_minutes * 60)
                return {
                    "success": True,
                    "poll_id": poll_id,
                    "message_id": data.get("message_id", ""),
                    "instructions": (
                        "Members can vote in the poll. Admins can also reply 'oke approve' to fast-track, "
                        "'approve dalam 5 menit' for timed auto-approval, or 'tolak' / '/veto' to cancel."
                    ),
                }
            except Exception as e:
                return {"success": False, "message": f"failed to start grill-us poll: {e}"}

        return StructuredTool.from_function(
            func=_grill,
            name="start_grill_us_poll",
            description=(
                "Start an interactive 'grill-me' / 'grill-us' consensus or approval poll in a group chat. "
                "Supports WhatsApp poll voting, optional quorum, delayed auto-approve with veto window, and admin fast-track ('oke approve')."
            ),
            args_schema=StartGrillUsPollInput,
        )

    def check_poll_status(self):
        def _status(poll_id: str | None = None, chat_jid: str | None = None) -> dict:
            try:
                col = self.db.get_collection(self.COLLECTION)
                doc = None
                if poll_id:
                    doc = col.find_one({"poll_id": poll_id.strip()})
                elif chat_jid:
                    doc = col.find_one({"chat_jid": chat_jid.strip()}, sort=[("created_at", -1)])
                if not doc:
                    return {"success": False, "message": "Poll session not found."}
                votes = doc.get("votes") or {}
                tally: dict[str, int] = {o: 0 for o in (doc.get("options") or [])}
                for opts in votes.values():
                    for o in opts:
                        tally[o] = tally.get(o, 0) + 1
                return {
                    "success": True,
                    "poll_id": doc.get("poll_id"),
                    "question": doc.get("question"),
                    "status": doc.get("status"),
                    "tally": tally,
                    "total_voters": len(votes),
                    "winning_option": doc.get("winning_option") or "",
                    "approved_by": doc.get("approved_by") or "",
                    "vetoed_by": doc.get("vetoed_by") or "",
                }
            except Exception as e:
                return {"success": False, "message": f"failed to check poll status: {e}"}

        return StructuredTool.from_function(
            func=_status,
            name="check_poll_status",
            description="Check current vote tally, status (open/approved/rejected/resolved), and leading option of a WhatsApp poll or grill-us session.",
            args_schema=CheckPollStatusInput,
        )

    def resolve_poll_approval(self, actor: str):
        def _resolve(poll_id: str, decision: str, delay_minutes: int = 5, reason: str | None = None) -> dict:
            try:
                col = self.db.get_collection(self.COLLECTION)
                doc = col.find_one({"poll_id": poll_id.strip()})
                if not doc:
                    return {"success": False, "message": "Poll session not found."}
                chat_jid = doc.get("chat_jid", "")
                if decision == "approve":
                    col.update_one(
                        {"poll_id": poll_id},
                        {"$set": {"status": "approved", "approved_by": actor}},
                    )
                    return {"success": True, "poll_id": poll_id, "status": "approved", "approved_by": actor}
                if decision == "delayed_approve":
                    auto_at = datetime.now(timezone.utc) + timedelta(minutes=delay_minutes)
                    col.update_one(
                        {"poll_id": poll_id},
                        {"$set": {"auto_approve_at": auto_at, "approved_by": actor}},
                    )
                    self._schedule_delayed_approve(poll_id, chat_jid, delay_minutes * 60)
                    return {
                        "success": True,
                        "poll_id": poll_id,
                        "status": "scheduled_auto_approve",
                        "delay_minutes": delay_minutes,
                    }
                col.update_one(
                    {"poll_id": poll_id},
                    {"$set": {"status": "rejected", "vetoed_by": actor}},
                )
                return {"success": True, "poll_id": poll_id, "status": "rejected", "vetoed_by": actor, "reason": reason or ""}
            except Exception as e:
                return {"success": False, "message": f"failed to resolve poll: {e}"}

        return StructuredTool.from_function(
            func=_resolve,
            name="resolve_poll_approval",
            description="Approve immediately, schedule a delayed auto-approval (with veto window), or veto/reject an open poll session.",
            args_schema=ResolvePollApprovalInput,
        )
