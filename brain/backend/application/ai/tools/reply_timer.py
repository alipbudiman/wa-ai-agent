"""Dual-Mode Delayed Reply Timer Service (Sub-Processing) for Reply Agent v2.

Allows Reply Agent to schedule human-like delayed / pending WhatsApp messages:
- Mode 1 (Quick Ack + Follow-up Timer, `suppress_immediate_reply=False`):
  Sends an immediate natural reply (e.g. "bentar ya aku cek dulu"), then sends
  the follow-up message automatically after `delay_seconds`.
- Mode 2 (Pure-Delayed, `suppress_immediate_reply=True`):
  Holds back the immediate reply so the guest doesn't receive an instant robotic
  response, and delivers the message automatically after `delay_seconds`.

Backed by MongoDB `reply_delayed_messages` + lightweight async background worker
started in FastAPI lifespan (`app_factory.py`).
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

from backend.infrastructure.database.database import MongoDB

logger = logging.getLogger("uvicorn.error")

MIN_DELAY_SECONDS = 5
MAX_DELAY_SECONDS = 86_400  # 24 hours
MAX_PENDING_PER_CHAT = 5


class ScheduleDelayedReplyInput(BaseModel):
    delay_seconds: int = Field(
        ge=MIN_DELAY_SECONDS,
        le=MAX_DELAY_SECONDS,
        description=(
            "Lama penundaan pengiriman dalam detik (5 sampai 86400 detik, misal 30 untuk 30 detik, "
            "120 untuk 2 menit, 600 untuk 10 menit)."
        ),
    )
    message: str = Field(
        description="Isi pesan yang akan dikirim otomatis ke user setelah timer selesai."
    )
    file_id: str = Field(
        default="",
        description="Opsional: file_id dari chat_storage percakapan ini jika ingin ikut mengirim file/gambar saat timer berbunyi.",
    )
    suppress_immediate_reply: bool = Field(
        default=False,
        description=(
            "False (default): balas pesan sekarang dulu (misal 'bentar ya aku cek') lalu kirim pesan timer setelah delay. "
            "True (pure-delayed): tahan balasan sekarang agar tidak instan, dan kirim pesan ini saja setelah delay."
        ),
    )


class ReplyTimerService:
    """Async sub-processing timer engine for Reply Agent delayed messages."""

    COLLECTION_NAME = MongoDB.REPLY_DELAYED_MESSAGES_COLLECTION

    def __init__(
        self,
        *,
        db_getter: Optional[Callable[[str], Any]] = None,
        wa_integration: Any = None,
        chat_storage: Any = None,
        memory_store: Any = None,
        reply_agent: Any = None,
        tick_seconds: float = 3.0,
    ):
        self._db_getter = db_getter or MongoDB.get_collection
        self.wa_integration = wa_integration
        self.chat_storage = chat_storage
        self.memory_store = memory_store
        self.reply_agent = reply_agent
        self._tick_seconds = max(0.5, float(tick_seconds))
        self._task: asyncio.Task | None = None
        self._stop_event: asyncio.Event | None = None

    def _col(self):
        return self._db_getter(self.COLLECTION_NAME)

    def schedule_job(
        self,
        *,
        chat_jid: str,
        message: str,
        delay_seconds: int,
        file_id: str = "",
        suppress_immediate_reply: bool = False,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        clean_chat = str(chat_jid or "").strip()
        clean_msg = str(message or "").strip()
        if not clean_chat:
            return {"success": False, "message": "chat_jid wajib diisi."}
        if not clean_msg and not (file_id or "").strip():
            return {"success": False, "message": "message atau file_id wajib diisi."}

        delay = max(MIN_DELAY_SECONDS, min(MAX_DELAY_SECONDS, int(delay_seconds)))
        col = self._col()

        # Anti-spam cap per chat
        try:
            pending_count = col.count_documents({"chat_jid": clean_chat, "status": "pending"})
            if pending_count >= MAX_PENDING_PER_CHAT:
                return {
                    "success": False,
                    "message": f"Sudah ada {pending_count} timer aktif untuk chat ini (maks {MAX_PENDING_PER_CHAT}).",
                }
        except Exception:
            pass

        now = now_utc or datetime.now(timezone.utc)
        send_at = now + timedelta(seconds=delay)
        job_id = f"rtimer_{uuid.uuid4().hex[:10]}"
        doc = {
            "job_id": job_id,
            "chat_jid": clean_chat,
            "message": clean_msg,
            "file_id": str(file_id or "").strip(),
            "delay_seconds": delay,
            "suppress_immediate_reply": bool(suppress_immediate_reply),
            "status": "pending",
            "send_at_utc": send_at,
            "created_at_utc": now,
            "sent_at_utc": None,
            "error": "",
        }
        col.insert_one(dict(doc))
        return {
            "success": True,
            "job_id": job_id,
            "chat_jid": clean_chat,
            "delay_seconds": delay,
            "send_at_utc": send_at.isoformat(),
            "suppress_immediate_reply": bool(suppress_immediate_reply),
            "message": (
                f"Timer pesan tunda dijadwalkan ({delay} detik lagi, job_id={job_id})."
            ),
        }

    def cancel_job(self, job_id: str, chat_jid: str | None = None) -> bool:
        filt: dict[str, Any] = {"job_id": str(job_id or "").strip(), "status": "pending"}
        if chat_jid:
            filt["chat_jid"] = str(chat_jid).strip()
        res = self._col().update_one(filt, {"$set": {"status": "cancelled"}})
        return bool(getattr(res, "modified_count", 0) > 0)

    def list_pending_jobs(self, chat_jid: str) -> list[dict[str, Any]]:
        try:
            cursor = self._col().find({"chat_jid": str(chat_jid).strip(), "status": "pending"}, {"_id": 0})
            if isinstance(cursor, list):
                items = sorted(cursor, key=lambda d: str(d.get("send_at_utc") or ""))
            else:
                if hasattr(cursor, "sort"):
                    cursor = cursor.sort("send_at_utc", 1)
                items = list(cursor)
            for it in items:
                for k in ("send_at_utc", "created_at_utc", "sent_at_utc"):
                    if isinstance(it.get(k), datetime):
                        it[k] = it[k].isoformat()
            return items
        except Exception:
            return []

    def dispatch_due_jobs(self, now_utc: datetime | None = None) -> int:
        """Synchronously claim & send all due delayed messages (safe to call in worker or unit tests)."""
        now = now_utc or datetime.now(timezone.utc)
        col = self._col()
        dispatched = 0
        try:
            due = list(col.find({"status": "pending", "send_at_utc": {"$lte": now}}))
        except Exception as exc:
            logger.debug("ReplyTimerService due query failed: %s", exc)
            return 0

        for job in due[:20]:
            job_id = job.get("job_id")
            if not job_id:
                continue
            # Atomic claim to avoid duplicate delivery
            claim = col.update_one(
                {"job_id": job_id, "status": "pending"},
                {"$set": {"status": "sending"}},
            )
            if getattr(claim, "modified_count", 0) == 0:
                continue

            chat_jid = str(job.get("chat_jid") or "").strip()
            msg_text = str(job.get("message") or "").strip()
            file_id = str(job.get("file_id") or "").strip()
            ok = False
            err_text = ""

            try:
                if self.wa_integration is None:
                    raise RuntimeError("WhatsAppIntegration unavailable for ReplyTimerService")

                if file_id and self.chat_storage is not None:
                    doc = self.chat_storage.get_chat_file(chat_jid, file_id)
                    if doc:
                        fpath = doc.get("relative_path") or doc.get("stored_path")
                        res = self.wa_integration.request_send_file(
                            chat_jid,
                            fpath,
                            caption=msg_text,
                            sender=chat_jid,
                            hitl=False,
                        )
                        ok = bool(getattr(res, "success", False))
                        if not ok:
                            err_text = str(getattr(res, "message", "send file failed"))
                    else:
                        err_text = f"chat_storage file '{file_id}' not found"
                elif msg_text:
                    res = self.wa_integration.request_send_message(
                        chat_jid,
                        msg_text,
                        chat_jid,
                        hitl=False,
                    )
                    ok = bool(getattr(res, "success", False))
                    if not ok:
                        err_text = str(getattr(res, "message", "send text failed"))

                if ok:
                    dispatched += 1
                    try:
                        self.wa_integration.store_ai_message_to_inbox(msg_text or f"[File: {file_id}]", chat_jid)
                    except Exception:
                        pass
                    if self.memory_store is not None:
                        try:
                            self.memory_store.record_turn(
                                thread_id=chat_jid,
                                user_number=chat_jid,
                                user_message="",
                                assistant_response=msg_text or f"[Sent file {file_id}]",
                                role="delayed_reply",
                            )
                        except Exception:
                            pass
                    if self.reply_agent is not None and getattr(self.reply_agent, "react_graph", None) is not None:
                        try:
                            from langchain_core.messages import AIMessage

                            self.reply_agent.react_graph.update_state(
                                {"configurable": {"thread_id": chat_jid}},
                                {"messages": [AIMessage(content=msg_text or f"[Sent file {file_id}]")]},
                            )
                        except Exception:
                            pass
            except Exception as exc:
                ok = False
                err_text = str(exc)
                logger.warning("ReplyTimerService dispatch failed for job %s: %s", job_id, exc)

            col.update_one(
                {"job_id": job_id},
                {
                    "$set": {
                        "status": "sent" if ok else "failed",
                        "sent_at_utc": datetime.now(timezone.utc) if ok else None,
                        "error": err_text,
                    }
                },
            )

        return dispatched

    async def _loop(self) -> None:
        logger.info("ReplyTimerService background worker started (tick=%.1fs)", self._tick_seconds)
        while self._stop_event and not self._stop_event.is_set():
            try:
                await asyncio.to_thread(self.dispatch_due_jobs)
            except Exception as exc:
                logger.warning("ReplyTimerService tick error: %s", exc)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self._tick_seconds)
            except asyncio.TimeoutError:
                pass
        logger.info("ReplyTimerService background worker stopped")

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._loop(), name="reply-timer-worker")

    async def stop(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=5.0)
            except Exception:
                self._task.cancel()
            self._task = None

    def make_schedule_delayed_reply_tool(self, chat_jid: str) -> StructuredTool:
        def _schedule(
            delay_seconds: int,
            message: str,
            file_id: str = "",
            suppress_immediate_reply: bool = False,
        ) -> dict[str, Any]:
            return self.schedule_job(
                chat_jid=chat_jid,
                message=message,
                delay_seconds=delay_seconds,
                file_id=file_id,
                suppress_immediate_reply=suppress_immediate_reply,
            )

        return StructuredTool.from_function(
            func=_schedule,
            name="schedule_delayed_reply",
            description=(
                "Jadwalkan pengiriman pesan (dan opsional file dari chat_storage) secara tertunda (sub-processing timer) "
                "agar alur chat terasa manusiawi. Mendukung 2 mode:\n"
                "- `suppress_immediate_reply=False`: kirim balasan singkat sekarang dulu (misal 'bentar ya aku cek'), lalu kirim pesan lanjutan setelah `delay_seconds`.\n"
                "- `suppress_immediate_reply=True`: tahan balasan sekarang (pure-delayed) dan kirim pesan ini saja setelah `delay_seconds`."
            ),
            args_schema=ScheduleDelayedReplyInput,
        )
