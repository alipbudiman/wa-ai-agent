from PIL import ImageFile
from typing import Literal, Optional
import json
import logging
import os
import re
import time
import uuid
from datetime import datetime, timezone
from typing import Any, List

from backend.infrastructure.database.database import MongoDB, RedisDB
from langchain_core.tools import StructuredTool
from pydantic import AliasChoices, BaseModel, Field

from backend.application.ai.tools.models import AdminData, AdminDataOutput, InputHistory, LogSystemEntry
from backend.application.ai.tools.time import TimeTool


logger = logging.getLogger("uvicorn.error")


class DBAcess:
    def __init__(self):
        self.db = MongoDB()
        self.tmp_msg_collection = MongoDB.MONGO_TEMPLATE_MSG_COLLECTION
        self.log_system_collection = MongoDB.MONGO_LOG_SYSTEM_COLLECTION
        self.input_history_collection = MongoDB.MONGO_USER_INPUT_HISTORY_COLLECTION
        self.manager_bot_config = MongoDB.MONGO_MANAGER_BOT_CONFIG_COLLECTION
        self.escalation_log_collection = MongoDB.ESCALATION_LOG_COLLECTION
        self.time_tool = TimeTool()
        self.redis_db = RedisDB()
        self.redis_client = self.redis_db.get_client()
        self._session_ttl = int(getattr(self.redis_db, "REDIS_SESSION_EXPIRE_SECONDS", self.redis_db.REDIS_TTL))
        self.db.escalation_ttl_index()

    @staticmethod
    def _decode_redis_value(value: Any) -> str:
        if isinstance(value, bytes):
            return value.decode("utf-8", errors="ignore")
        return str(value)

    def _decode_redis_hash(self, data: dict[Any, Any]) -> dict[str, str]:
        return {
            self._decode_redis_value(key): self._decode_redis_value(value)
            for key, value in data.items()
        }

        
    @staticmethod
    def _pending_user_candidates(sender: str) -> list[str]:
        raw = str(sender or "").strip()
        if not raw:
            return []
        out: list[str] = []
        seen: set[str] = set()

        def _add(val: str) -> None:
            v = str(val or "").strip()
            if v and v not in seen:
                seen.add(v)
                out.append(v)

        _add(raw)
        if "@" in raw:
            left, server = raw.split("@", 1)
            base_left = left.split(":", 1)[0]
            _add(f"{base_left}@{server}")
            if server != "g.us":
                _add(base_left)
                _add(f"{base_left}@s.whatsapp.net")
        else:
            digits = re.sub(r"\D+", "", raw)
            if digits:
                _add(digits)
                _add(f"{digits}@s.whatsapp.net")
        return out

    def _pending_query_filter(self, sender: str, parameter: str | None = None) -> dict[str, Any]:
        candidates = self._pending_user_candidates(sender)
        filt: dict[str, Any] = {}
        if len(candidates) == 1:
            filt["user"] = candidates[0]
        elif len(candidates) > 1:
            filt["user"] = {"$in": candidates}
        else:
            filt["user"] = sender
        if parameter:
            filt["parameter"] = parameter
        else:
            filt["parameter"] = {"$in": ["send_message", "send_file"]}
        return filt

    def db_list_pending_messages(
        self,
        sender: str,
        *,
        parameter: str | None = None,
        wa_integration: Any | None = None,
    ) -> list[dict[str, Any]]:
        """List ALL active on-hold messages/files for sender in chronological order with mandatory recipient info."""
        collection = self.db.get_collection(self.tmp_msg_collection)
        cursor = collection.find(self._pending_query_filter(sender, parameter))
        docs = list(cursor) if cursor is not None else []
        docs.sort(key=lambda d: (str(d.get("created_at") or ""), str(d.get("_id") or "")))

        items: list[dict[str, Any]] = []
        for idx, doc in enumerate(docs, start=1):
            raw_oid = doc.get("_id")
            pending_id = str(doc.get("pending_id") or (str(raw_oid) if raw_oid is not None else f"pm_{idx}")).strip()
            number = str(doc.get("pending_number") or "").strip()
            recipient_name = str(doc.get("recipient_name") or "").strip()
            if (not recipient_name or recipient_name == number) and wa_integration is not None and number:
                try:
                    resolved_name = wa_integration._resolve_recipient_display_name(number)
                    if resolved_name:
                        recipient_name = resolved_name
                except Exception:
                    pass
            if not recipient_name:
                recipient_name = number or "unknown"

            param = str(doc.get("parameter") or "send_message").strip()
            items.append({
                "index": idx,
                "pending_id": pending_id,
                "_raw_id": raw_oid,
                "user": str(doc.get("user") or sender),
                "type": "file" if param == "send_file" else "message",
                "parameter": param,
                "recipient_number": number,
                "recipient_name": recipient_name,
                "message": str(doc.get("pending_message") or ""),
                "file_path": str(doc.get("pending_file") or ""),
                "caption": str(doc.get("pending_caption") or ""),
                "created_at": str(doc.get("created_at") or ""),
            })
        return items

    @staticmethod
    def _public_pending_item(item: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in item.items() if k != "_raw_id"}

    @staticmethod
    def _select_pending_by_ref(items: list[dict[str, Any]], ref: str) -> tuple[list[dict[str, Any]], str]:
        if not items:
            return [], "Tidak ada pesan pending saat ini."
        clean = str(ref or "").strip()
        if not clean:
            if len(items) == 1:
                return [items[0]], ""
            return [], f"Ada {len(items)} pesan pending. Sebutkan nomor urut (1..{len(items)}), pending_id, atau 'all'."
        low = clean.lower()
        if low in {"all", "semua", "*"}:
            return list(items), ""
        num_str = low.lstrip("#").strip()
        if num_str.isdigit():
            idx = int(num_str)
            if 1 <= idx <= len(items):
                return [items[idx - 1]], ""
            return [], f"Pending message #{idx} tidak ditemukan (total pending saat ini: {len(items)})."
        for item in items:
            if item["pending_id"].lower() == low or str(item.get("_raw_id") or "").lower() == low:
                return [item], ""
        return [], f"Pending message dengan referensi '{clean}' tidak ditemukan."

    def _delete_pending_doc(self, item: dict[str, Any]) -> bool:
        collection = self.db.get_collection(self.tmp_msg_collection)
        if item.get("_raw_id") is not None:
            res = collection.delete_one({"_id": item["_raw_id"]})
        elif item.get("pending_id"):
            res = collection.delete_one({"pending_id": item["pending_id"]})
        else:
            res = collection.delete_one({
                "user": item.get("user"),
                "parameter": item.get("parameter"),
                "pending_number": item.get("recipient_number"),
            })
        return bool(getattr(res, "deleted_count", 0) > 0)

    def db_create_pending_message(
        self,
        *,
        sender: str,
        recipient: str,
        message: str = "",
        file_path: str = "",
        caption: str = "",
        wa_integration: Any | None = None,
    ) -> dict[str, Any]:
        collection = self.db.get_collection(self.tmp_msg_collection)
        clean_recipient = str(recipient or "").strip()
        if not clean_recipient:
            raise ValueError("recipient wajib diisi.")
        is_file = bool(str(file_path or "").strip())
        if not is_file and not str(message or "").strip():
            raise ValueError("message atau file_path wajib diisi.")
        recipient_name = clean_recipient
        if wa_integration is not None:
            try:
                recipient_name = wa_integration._resolve_recipient_display_name(clean_recipient) or clean_recipient
            except Exception:
                pass
        pending_id = f"pm_{uuid.uuid4().hex[:8]}"
        now_iso = datetime.now(timezone.utc).isoformat()
        doc: dict[str, Any] = {
            "pending_id": pending_id,
            "user": sender,
            "parameter": "send_file" if is_file else "send_message",
            "pending_number": clean_recipient,
            "recipient_name": recipient_name,
            "created_at": now_iso,
        }
        if is_file:
            doc["pending_file"] = str(file_path).strip()
            doc["pending_caption"] = str(caption or "").strip()
        else:
            doc["pending_message"] = str(message).strip()
        collection.insert_one(doc)
        all_items = self.db_list_pending_messages(sender, wa_integration=wa_integration)
        for it in all_items:
            if it["pending_id"] == pending_id:
                return self._public_pending_item(it)
        return {
            "index": len(all_items) or 1,
            "pending_id": pending_id,
            "type": "file" if is_file else "message",
            "recipient_number": clean_recipient,
            "recipient_name": recipient_name,
            "message": str(message or "").strip(),
            "file_path": str(file_path or "").strip(),
            "caption": str(caption or "").strip(),
            "created_at": now_iso,
        }

    def db_update_pending_message(
        self,
        *,
        sender: str,
        ref: str,
        recipient: str = "",
        message: str = "",
        caption: str = "",
        wa_integration: Any | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        items = self.db_list_pending_messages(sender, wa_integration=wa_integration)
        selected, err = self._select_pending_by_ref(items, ref)
        if err:
            return None, err
        if len(selected) != 1:
            return None, "Update hanya bisa dilakukan ke 1 pending message spesifik (misal ref='1')."
        target = selected[0]
        updates: dict[str, Any] = {}
        if str(recipient or "").strip():
            new_rec = str(recipient).strip()
            updates["pending_number"] = new_rec
            new_name = new_rec
            if wa_integration is not None:
                try:
                    new_name = wa_integration._resolve_recipient_display_name(new_rec) or new_rec
                except Exception:
                    pass
            updates["recipient_name"] = new_name
        if target["parameter"] == "send_file":
            if str(caption or "").strip():
                updates["pending_caption"] = str(caption).strip()
            elif str(message or "").strip():
                updates["pending_caption"] = str(message).strip()
        else:
            if str(message or "").strip():
                updates["pending_message"] = str(message).strip()
        if not updates:
            return None, "Tidak ada field yang diubah (isi message, caption, atau recipient)."

        collection = self.db.get_collection(self.tmp_msg_collection)
        if target.get("_raw_id") is not None:
            collection.update_one({"_id": target["_raw_id"]}, {"$set": updates})
        else:
            collection.update_one({"pending_id": target["pending_id"]}, {"$set": updates})

        refreshed = self.db_list_pending_messages(sender, wa_integration=wa_integration)
        for it in refreshed:
            if it["pending_id"] == target["pending_id"]:
                return self._public_pending_item(it), ""
        return self._public_pending_item({**target, **updates}), ""

    def db_get_current_pending_message(self, sender: str) -> str:
        """Read all current on-hold messages/files for one sender from temporary storage."""
        items = self.db_list_pending_messages(sender)
        if not items:
            return ""
        return json.dumps([self._public_pending_item(it) for it in items], ensure_ascii=False)

    def get_current_pending_message(self, sender: str, wa_integration: Any | None = None) -> StructuredTool:
        """
        Build an AI-facing tool to check ALL active on-hold messages/files with mandatory recipient info.
        """
        def _get() -> str:
            items = self.db_list_pending_messages(sender, wa_integration=wa_integration)
            if items:
                public_items = [self._public_pending_item(it) for it in items]
                lines = [
                    "PENDING_STATUS: ON_HOLD_EXISTS",
                    "has_on_hold_message: true",
                    f"total_pending: {len(public_items)}",
                    "IMPORTANT: Wajib tampilkan informasi PENERIMA (recipient_name & recipient_number) untuk setiap pesan pending!",
                    f"pending_messages: {json.dumps(public_items, ensure_ascii=False)}",
                ]
                return "\n".join(lines)

            return (
                "PENDING_STATUS: NO_ON_HOLD_MESSAGE\n"
                "has_on_hold_message: false\n"
                "total_pending: 0\n"
                "pending_messages: []"
            )

        return StructuredTool.from_function(
            func=_get,
            name="get_current_pending_message",
            description=(
                "List ALL active on-hold/pending messages & files for the current sender, numbered 1..N, "
                "always including recipient_name and recipient_number. "
                "Use this for pending/sent status verification before answering. "
                "Interpret output strictly: PENDING_STATUS=ON_HOLD_EXISTS means still queued; "
                "PENDING_STATUS=NO_ON_HOLD_MESSAGE means queue is empty."
            ),
        )

    def manage_pending_messages(self, sender: str, wa_integration: Any) -> StructuredTool:
        """Full CRUD + Send tool for multi-item pending messages queue."""

        class _ManagePendingInput(BaseModel):
            action: Literal["list", "get", "create", "update", "delete", "send"] = Field(
                validation_alias=AliasChoices("action", "operation"),
                description=(
                    "Operation on the multi-item pending message queue: "
                    "'list' (show all with index & recipient info), 'get' (inspect 1 item), "
                    "'create' (add new pending without overwriting existing ones), "
                    "'update' (edit message/caption/recipient of item #ref in-place), "
                    "'delete' (cancel item #ref or 'all'), "
                    "'send' (actually send item #ref or 'all' when user explicitly instructs, e.g. 'pending message 1 kirim')."
                ),
            )
            ref: str = Field(
                default="",
                description="1-based index ('1', '2'), pending_id ('pm_...'), or 'all' (required for get/update/delete/send when >1 pending).",
            )
            recipient: str = Field(
                default="",
                description="Recipient phone number or JID (required for create, optional for update).",
            )
            message: str = Field(
                default="",
                description="Text message content (for create or update).",
            )
            file_path: str = Field(
                default="",
                description="Optional playground file path when creating a pending file.",
            )
            caption: str = Field(
                default="",
                description="Optional caption when creating or updating a pending file.",
            )

        def _run(
            action: Literal["list", "get", "create", "update", "delete", "send"],
            ref: str = "",
            recipient: str = "",
            message: str = "",
            file_path: str = "",
            caption: str = "",
        ) -> str:
            try:
                if action == "list":
                    items = [self._public_pending_item(it) for it in self.db_list_pending_messages(sender, wa_integration=wa_integration)]
                    return json.dumps({
                        "ok": True,
                        "action": "list",
                        "pending_status": "ON_HOLD_EXISTS" if items else "NO_ON_HOLD_MESSAGE",
                        "total_pending": len(items),
                        "items": items,
                        "display_rule": "Wajib sebutkan nomor urut (#index), nama & nomor penerima (recipient_name + recipient_number), dan isi pesan saat menampilkan ke user.",
                    }, ensure_ascii=False)

                if action == "get":
                    items = self.db_list_pending_messages(sender, wa_integration=wa_integration)
                    selected, err = self._select_pending_by_ref(items, ref)
                    if err:
                        return json.dumps({"ok": False, "error": err, "items": [self._public_pending_item(i) for i in items]}, ensure_ascii=False)
                    return json.dumps({
                        "ok": True,
                        "action": "get",
                        "items": [self._public_pending_item(i) for i in selected],
                    }, ensure_ascii=False)

                if action == "create":
                    created = self.db_create_pending_message(
                        sender=sender,
                        recipient=recipient,
                        message=message,
                        file_path=file_path,
                        caption=caption,
                        wa_integration=wa_integration,
                    )
                    return json.dumps({
                        "ok": True,
                        "action": "create",
                        "item": created,
                        "note": "Ditambahkan ke antrean pending tanpa menimpa pesan pending lain. Wajib tampilkan nomor urut dan informasi penerima ke user.",
                    }, ensure_ascii=False)

                if action == "update":
                    updated, err = self.db_update_pending_message(
                        sender=sender,
                        ref=ref,
                        recipient=recipient,
                        message=message,
                        caption=caption,
                        wa_integration=wa_integration,
                    )
                    if err:
                        return json.dumps({"ok": False, "error": err}, ensure_ascii=False)
                    return json.dumps({
                        "ok": True,
                        "action": "update",
                        "item": updated,
                    }, ensure_ascii=False)

                if action == "delete":
                    items = self.db_list_pending_messages(sender, wa_integration=wa_integration)
                    selected, err = self._select_pending_by_ref(items, ref)
                    if err:
                        return json.dumps({"ok": False, "error": err, "items": [self._public_pending_item(i) for i in items]}, ensure_ascii=False)
                    deleted = []
                    for it in selected:
                        if it["parameter"] == "send_file" and it.get("file_path"):
                            try:
                                if os.path.exists(it["file_path"]):
                                    os.remove(it["file_path"])
                            except Exception:
                                pass
                        if self._delete_pending_doc(it):
                            deleted.append(self._public_pending_item(it))
                    remaining = [self._public_pending_item(i) for i in self.db_list_pending_messages(sender, wa_integration=wa_integration)]
                    return json.dumps({
                        "ok": True,
                        "action": "delete",
                        "deleted": deleted,
                        "remaining_count": len(remaining),
                    }, ensure_ascii=False)

                if action == "send":
                    items = self.db_list_pending_messages(sender, wa_integration=wa_integration)
                    selected, err = self._select_pending_by_ref(items, ref)
                    if err:
                        return json.dumps({"ok": False, "error": err, "items": [self._public_pending_item(i) for i in items]}, ensure_ascii=False)
                    sent_results = []
                    failed_results = []
                    for it in selected:
                        if it["parameter"] == "send_file":
                            res = wa_integration.request_send_file(
                                it["recipient_number"],
                                it["file_path"],
                                it.get("caption") or "",
                                sender=sender,
                                hitl=False,
                            )
                        else:
                            res = wa_integration.request_send_message(
                                it["recipient_number"],
                                it["message"],
                                sender=sender,
                                hitl=False,
                            )
                        if getattr(res, "success", False):
                            self._delete_pending_doc(it)
                            sent_results.append({
                                **self._public_pending_item(it),
                                "delivery_status": "sent",
                            })
                        else:
                            failed_results.append({
                                **self._public_pending_item(it),
                                "delivery_status": "failed",
                                "error": getattr(res, "message", "unknown error"),
                            })
                    remaining = [self._public_pending_item(i) for i in self.db_list_pending_messages(sender, wa_integration=wa_integration)]
                    return json.dumps({
                        "ok": len(failed_results) == 0 and len(sent_results) > 0,
                        "action": "send",
                        "sent": sent_results,
                        "failed": failed_results,
                        "remaining_count": len(remaining),
                        "display_rule": "Wajib konfirmasi pengiriman dengan menyebutkan nama & nomor penerima (recipient_name + recipient_number).",
                    }, ensure_ascii=False)

                return json.dumps({"ok": False, "error": f"Unknown action: {action}"}, ensure_ascii=False)
            except Exception as exc:
                logger.exception("manage_pending_messages failed: %s", exc)
                return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)

        return StructuredTool.from_function(
            func=_run,
            name="manage_pending_messages",
            description=(
                "Manage the sender's multi-item pending/on-hold WhatsApp messages queue (CRUD + Send). "
                "Supports: list (all queued messages/files with index & recipient), get, create, update (edit text/recipient in-place), "
                "delete (cancel #ref or 'all'), and send (send pending #ref or 'all' when user explicitly commands e.g. 'pending message 1 kirim'). "
                "ALWAYS display recipient_name and recipient_number when reporting pending messages to the user."
            ),
            args_schema=_ManagePendingInput,
        )
        
    # TODO: GUI - implement in GUI for see historical log system
    def db_set_log_system(self, log_entry: LogSystemEntry) -> bool:
        """Insert a log entry into the log system collection. This is currently used for recording pending messages and their status changes."""
        collection = self.db.get_collection(self.log_system_collection)
        result = collection.insert_one(log_entry.model_dump())
        return bool(result.inserted_id)
    
    def get_agent_input_log(self, sender: str, func_name: str) -> list[InputHistory]:
        """
Session Resume (IMPORTANT):
- When the user's message implies continuing or resuming previous work (e.g., "lanjutkan", "continue",
    "fix the code from before", "tambahkan fitur di project tadi", "perbaiki yang tadi", "update the previous project"),
    you MUST first call `agent_input_log` with `func_name='run_worker'` to check for existing sessions.
- If `agent_input_log` returns session(s), pick the most relevant `session_id` based on the task context
    and timestamp, then pass it to `run_code_agent` via the `session_id` parameter.
- This allows the worker to resume from the previous conversation context (files, tool calls, decisions)
    instead of starting from scratch, which is significantly more efficient and accurate.
- If `agent_input_log` returns NO_SESSIONS_FOUND, proceed normally with a new worker session (no session_id).
- Do NOT ask the user for a session_id; always look it up automatically via `agent_input_log`.
- When multiple sessions exist, prefer the most recent one unless the user's message clearly references an older task.
        """
        key_pattern = f"session:{sender}:{func_name}:*"
        parsed_results: list[InputHistory] = []

        try:
            for redis_key in self.redis_client.scan_iter(match=key_pattern):
                data = self.redis_client.hgetall(redis_key)
                if not data:
                    continue

                decoded = self._decode_redis_hash(data)
                decoded.setdefault("sender", sender)
                decoded.setdefault("func_name", func_name)
                decoded.setdefault("message", "")
                decoded.setdefault("timestamp", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))

                if not decoded.get("session_id"):
                    key_text = self._decode_redis_value(redis_key)
                    parts = key_text.rsplit(":", 1)
                    if len(parts) == 2:
                        decoded["session_id"] = parts[1]

                try:
                    parsed_results.append(InputHistory(**decoded))
                except Exception as exc:
                    logger.warning(
                        "Skipping invalid input history record for sender=%s func=%s: %s",
                        sender,
                        func_name,
                        exc,
                    )
        except Exception as exc:
            logger.warning("Failed to read Redis session logs for sender=%s func=%s: %s", sender, func_name, exc)
            return []

        parsed_results.sort(key=lambda item: item.timestamp, reverse=True)
        return parsed_results

    def get_latest_agent_input_log(self, sender: str, func_name: str) -> InputHistory | None:
        sessions = self.get_agent_input_log(sender=sender, func_name=func_name)
        return sessions[0] if sessions else None
        

    def find_session_agent_input_log(self,sender: str, func_name: str, session_id: str) -> dict | None:
        """Get an input log entry based on task_id. This is currently used for retrieving input history after task completion."""
        key = f"session:{sender}:{func_name}:{session_id}"
        try:
            data = self.redis_client.hgetall(key)
            if not data:
                return None

            self.redis_client.expire(key, self._session_ttl)  # Refresh expiration on access
            return self._decode_redis_hash(data)
        except Exception as exc:
            logger.warning("Failed to read Redis session key=%s: %s", key, exc)
            return None
        
    
    def add_agent_input_log(self, input_history: InputHistory) -> bool:
        """Insert log for every agent action base on sender and message content. This is currently used for recording pending messages and their status changes."""
        key = f"session:{input_history.sender}:{input_history.func_name}:{input_history.session_id}"
        record_map = input_history.model_dump()
        if not record_map.get("timestamp"):
            record_map["timestamp"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        try:
            self.redis_client.hset(key, mapping=record_map)
            self.redis_client.expire(key, self._session_ttl)
            data = self.redis_client.hgetall(key)
            if not data:
                return False
            return True
        except Exception as exc:
            logger.warning("Failed to write Redis input history key=%s: %s", key, exc)
            return False
    
    def update_agent_status_input_log(self, sender: str, session_id: str, func_name: str, message: str) -> bool:
        """Update the status of an existing input log entry based on task_id. This is currently used for updating the status of pending messages (e.g., from 'processing' to 'completed')."""
        if not session_id:
            return False

        key = f"session:{sender}:{func_name}:{session_id}"
        try:
            self.redis_client.hset(
                key,
                mapping={
                    "sender": sender,
                    "func_name": func_name,
                    "session_id": session_id,
                    "message": message,
                    "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                },
            )
            self.redis_client.expire(key, self._session_ttl)
            return bool(self.redis_client.hgetall(key))
        except Exception as exc:
            logger.warning("Failed to update Redis session key=%s: %s", key, exc)
            return False
    
    def clear_agent_input_log(self):
        """Clear all input logs. This is currently used for cleaning up all session logs, e.g., during testing or when resetting the system."""
        key_pattern = f"session:*"
        try:
            keys_deleted = 0
            for redis_key in self.redis_client.scan_iter(match=key_pattern):
                self.redis_client.delete(redis_key)
                keys_deleted += 1
            logger.info("Cleared %d Redis session logs with pattern=%s", keys_deleted, key_pattern)
            return True
        except Exception as exc:
            logger.warning("Failed to clear Redis session logs with pattern=%s: %s", key_pattern, exc)
            return False

    def delete_agent_input_log(self, session_id: str) -> bool:
        """Delete log for every agent action base on sender. This is currently used for cleaning up input history after task completion."""
        collection = self.db.get_collection(self.input_history_collection)
        result = collection.delete_many({"session_id": session_id})
        return result.deleted_count > 0

    def db_get_historical_pending_messages(self, sender: str) -> list:
        """Reserved for future historical pending-message lookup."""
        collection = self.db.get_collection(self.log_system_collection)
        results = collection.find(
            {
                "$or": [
                    {"sender": sender},
                    {"metadata.sender": sender},
                ]
            }
        ).sort("timestamp", -1)
        return list(results)
    
    def get_historical_pending_messages(self, sender: str) -> StructuredTool:
        """Reserved for future historical pending-message lookup."""
        def _get() -> list:
            historical_messages = self.db_get_historical_pending_messages(sender)
            return historical_messages
        
        return StructuredTool.from_function(
            func=_get,
            name="get_historical_pending_messages",
            description=(
                "Check the historical pending messages for the sender. "
                "This is reserved for future use and currently returns all historical pending messages as a string."
            ) 
        )
    
    @staticmethod
    def _normalize_admin_data(admin: Any) -> AdminData | None:
        """Normalize admin records from API input or legacy database shape."""
        try:
            if isinstance(admin, AdminData):
                admin_data = admin
            elif isinstance(admin, dict):
                number = str(admin.get("number") or "").strip()
                name = str(admin.get("name") or number).strip()
                admin_data = AdminData(name=name, number=number)
            elif isinstance(admin, str):
                number = admin.strip()
                if not number:
                    return None
                admin_data = AdminData(name=number, number=number)
            else:
                return None
        except Exception as exc:
            logger.warning("Skipping invalid admin record=%r: %s", admin, exc)
            return None

        name = admin_data.name.strip() or admin_data.number.strip()
        number = admin_data.number.strip()
        if not number:
            return None

        return AdminData(name=name, number=number)

    @classmethod
    def _normalize_admins_data(cls, admins: list[Any]) -> list[AdminData]:
        normalized_admins: list[AdminData] = []
        seen_numbers: set[str] = set()

        for admin in admins:
            admin_data = cls._normalize_admin_data(admin)
            if admin_data is None or admin_data.number in seen_numbers:
                continue

            normalized_admins.append(admin_data)
            seen_numbers.add(admin_data.number)

        return normalized_admins

    @staticmethod
    def _dump_admins_data(admins: list[AdminData]) -> list[dict[str, str]]:
        return [admin.model_dump() for admin in admins]

    def get_admins_data(self) -> AdminDataOutput:
        """Get admin configuration using the same shape as the database document."""
        collection = self.db.get_collection(self.manager_bot_config)
        results = collection.find_one({
            "parameter": "admins"
        })

        # Fetch waiting list from escalation log collection instead of admins document
        escalation_collection = self.db.get_collection(self.escalation_log_collection)
        waiting_for_admins = [
            doc["identifier"]
            for doc in escalation_collection.find({}, {"identifier": 1})
            if "identifier" in doc
        ]
        waiting_for_admins = sorted(list(set(waiting_for_admins)))

        if results is None:
            output = AdminDataOutput(waiting_for_admins=waiting_for_admins)
            collection.insert_one({
                "parameter": "admins",
                "numbers": self._dump_admins_data(output.numbers),
            })
            return output
        
        raw_admins = results.get("numbers", [])
        should_update_admins = False
        if not isinstance(raw_admins, list):
            raw_admins = []
            should_update_admins = True

        admins = self._normalize_admins_data(raw_admins)
        normalized_admins = self._dump_admins_data(admins)
        
        output = AdminDataOutput(
            parameter="admins",
            numbers=admins,
            waiting_for_admins=waiting_for_admins,
        )

        if should_update_admins or raw_admins != normalized_admins:
            collection.update_one(
                {"parameter": "admins"},
                {
                    "$set": {
                        "numbers": normalized_admins,
                    }
                },
            )

        return output

    @staticmethod
    def _normalize_admin_number(number: Any) -> str:
        """Normalize a phone number or WhatsApp JID for admin-list comparison.

        Defensive and never raises:
        - Trim whitespace from the string form of the input.
        - Drop any "@suffix" resource part ("...@s.whatsapp.net", "...@lid").
        - Remove formatting noise: leading "+", dashes, spaces, parentheses, dots.
        - Digits-only fallback: if nothing survives the cleanup, keep just the
          digits of the raw input (e.g. "@628123" -> "628123").
        """
        try:
            raw = str(number or "").strip()
        except Exception:
            return ""

        if not raw:
            return ""

        if "@" in raw:
            raw = raw.split("@", 1)[0].strip()

        cleaned = re.sub(r"[\s\-().]", "", raw)
        if cleaned.startswith("+"):
            cleaned = cleaned.lstrip("+")

        if cleaned:
            return cleaned

        return re.sub(r"\D", "", str(number or ""))

    def is_admin(self, number: Any) -> bool:
        """Check whether a sender number/JID is an authorized admin.

        Authorization is resolved SERVER-SIDE from the sender's WhatsApp
        identity only — never from anything the user types. Two allowlists
        are consulted, either one is sufficient:

        1. the brain admins list (``manager_bot_config`` doc
           ``parameter="admins"``, e.g. escalation contacts);
        2. the Go-side Manager Access Dashboard allowlist (``manager_access``
           collection) — the access list the bot owner manages from the
           dashboard — while the entry is not expired (mirrors Go
           ``CheckAccess`` semantics; expired entries simply deny).

        Both the candidate and every stored number go through
        _normalize_admin_number so formatting differences (JID suffix, "+"
        prefix, dashes, spaces) never cause a false denial.

        Fail-closed: ANY exception (database outage, malformed document,
        unexpected error) is logged and denied, so a broken dependency can
        never accidentally grant admin privileges.
        """
        try:
            candidate = self._normalize_admin_number(number)
            if not candidate:
                return False

            admin_numbers = {
                self._normalize_admin_number(admin.number)
                for admin in self.get_admins_data().numbers
            }
            if candidate in admin_numbers:
                return True

            return self._is_manager_access_member(candidate)
        except Exception as exc:
            logger.error(
                "Admin check failed for number=%r; denying access: %s",
                number,
                exc,
            )
            return False

    def _is_manager_access_member(self, candidate: str) -> bool:
        """Whether ``candidate`` (normalized digits) holds a live Manager
        Access (dashboard) entry.

        Read-only against the Go-managed ``manager_access`` collection: the
        Go side lazily deletes expired rows; the brain just denies on them
        and never mutates the collection. Fail-closed is provided by the
        caller's try/except (an outage here denies).
        """
        access_collection = self.db.get_collection(MongoDB.MONGO_MANAGER_ACCESS_COLLECTION)
        now_ts = time.time()
        for row in access_collection.find({}, {"number": 1, "expired_at": 1}):
            if self._normalize_admin_number(row.get("number")) != candidate:
                continue
            expired_at = row.get("expired_at")
            if not isinstance(expired_at, (int, float)) or expired_at <= now_ts:
                return False  # expired (or malformed) entry: deny
            return True
        return False

    def set_admins_data(self, numbers: List[AdminData]) -> bool:
        """Add or update admin users in the database, deduplicated by number."""
        new_admins = self._normalize_admins_data(numbers)
        if not new_admins:
            return False

        collection = self.db.get_collection(self.manager_bot_config)
        existing_admins = self.get_admins_data().numbers
        admins_by_number = {admin.number: admin for admin in existing_admins}

        for admin in new_admins:
            admins_by_number[admin.number] = admin

        merged_admins = list(admins_by_number.values())
        result = collection.update_one(
            {"parameter": "admins"},
            {"$set": {"numbers": self._dump_admins_data(merged_admins)}},
            upsert=True
        )
        return result.modified_count > 0 or result.upserted_id is not None
    
    def remove_admins_data(self, numbers: List[AdminData]) -> bool:
        """Remove admin users from the database by number."""
        admins_to_remove = self._normalize_admins_data(numbers)
        if not admins_to_remove:
            return False

        collection = self.db.get_collection(self.manager_bot_config)
        remove_numbers = {admin.number for admin in admins_to_remove}
        remaining_admins = [
            admin
            for admin in self.get_admins_data().numbers
            if admin.number not in remove_numbers
        ]

        result = collection.update_one(
            {"parameter": "admins"},
            {"$set": {"numbers": self._dump_admins_data(remaining_admins)}}
        )
        return result.modified_count > 0
    
    def get_waiting_for_admin_list(self) -> List[str]:
        """Get the list of identifiers that are currently waiting for admin approval."""
        collection = self.db.get_collection(self.escalation_log_collection)
        results = collection.find()
        waiting_list = []
        for result in results:
            if "identifier" in result:
                waiting_list.append(result["identifier"])
        return sorted(waiting_list)

    def get_waiting_for_admin(self, identifier: str) -> Optional[str]:
        """Get the identifier that are currently waiting for admin approval."""
        collection = self.db.get_collection(self.escalation_log_collection)
        results = collection.find_one({"identifier": identifier})
        if results is None:
            return None
        return results.get("identifier", None)

    def disable_ai_reply(self, identifier: str) -> bool:
        """Add a phone number to the admin waiting list."""
        identifier = (identifier or "").strip()
        if not identifier:
            return False

        collection = self.db.get_collection(self.escalation_log_collection)
        find = collection.find_one({"identifier": identifier})
        if find:
            return True
        collection.insert_one({
            "identifier": identifier,
            "created_at": datetime.utcnow(),
        })
        return True
    
    def enable_ai_reply(self, identifier: str) -> bool:
        """Remove a phone number from the admin waiting list."""
        identifier = (identifier or "").strip()
        if not identifier:
            return False

        collection = self.db.get_collection(self.escalation_log_collection)
        result = collection.delete_one({"identifier": identifier})
        return result.deleted_count > 0