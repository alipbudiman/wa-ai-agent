from datetime import datetime, timezone
from pprint import pprint
import random
import time
import uuid

from backend.application.ai.tools.models import SendFileInput
import logging
import os
from pathlib import Path
import re
from urllib.parse import quote, urlparse

import requests
from backend.application.ai.tools.models import (
    BroadcastToAdminsInput,
    CheckWhatsAppNumbersInput,
    EditMessageInput,
    ForwardMessageInput,
    GetProfilePictureInput,
    GetUserDetailInput,
    GetUserInformationResponse,
    ReactToMessageInput,
    RevokeMessageInput,
    SendFileInput,
    SendMessageInput,
    SendMessageResponse,
    SendRichLinkInput,
)
from backend.application.ai.tools.parse import ParseTool
from backend.application.ai.tools.dbaccess import DBAcess
from config.config import Config, BASE_DIR

from langchain_core.tools import StructuredTool

from backend.infrastructure.database.database import MongoDB



logger = logging.getLogger("uvicorn.error")

MARKDOWN_LINK_RE = re.compile(r"^\s*\[([^\]]+)\]\(([^)]+)\)\s*$")
TRAILING_URL_PUNCTUATION = ".,;:"


def _clean_file_path_or_url(file_path: str) -> str:
    clean_path = (file_path or "").strip()
    markdown_match = MARKDOWN_LINK_RE.match(clean_path)
    if markdown_match:
        clean_path = markdown_match.group(2).strip()

    parsed = urlparse(clean_path)
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        clean_path = clean_path.rstrip(TRAILING_URL_PUNCTUATION)

    return clean_path


class WhatsAppIntegration:
    def __init__(self):
        self.config = Config()
        self.ver = "v1"
        self.parse_tool = ParseTool()
        self.db = MongoDB()
        self.tmp_msg_collection = self.db.MONGO_TEMPLATE_MSG_COLLECTION
        self.access_db = DBAcess()
        
    def __get_self_url(self) -> str:
        """Get the base URL for the Gin server, which serves as the integration point for WhatsApp interactions."""
        gin_config = self.config.get_gin_server_config()
        # Runtime env should override persisted DB config, especially in Docker.
        host = (os.getenv("GIN_SERVER_HOST") or "").strip() or gin_config.host
        port = (os.getenv("GIN_SERVER_PORT") or "").strip() or gin_config.port
        return f"http://{host}:{port}/{self.ver}/"

    # Send Message Tools
    def _safe_normalize_identifier(self, identifier: str) -> str:
        normalized = (identifier or "").strip()
        if not normalized:
            return ""

        try:
            return self.parse_tool.parse_phone_number(normalized)
        except ValueError:
            return normalized

    def _identity_key(self, identifier: str) -> str:
        normalized = self._safe_normalize_identifier(identifier)
        if "@" in normalized:
            return normalized.split("@", 1)[0]
        return normalized

    def _is_group_jid(self, identifier: str) -> bool:
        return (identifier or "").strip().lower().endswith("@g.us")

    def _resolve_recipient_display_name(self, number: str) -> str:
        clean = str(number or "").strip()
        if not clean:
            return ""
        try:
            info = self.request_user_detail(clean)
            if info and getattr(info, "success", False) and getattr(info, "data", None):
                data = info.data
                full_name = str(getattr(data, "full_name", "") or "").strip()
                push_name = str(getattr(data, "push_name", "") or "").strip()
                if full_name:
                    return full_name
                if push_name:
                    return push_name
        except Exception:
            pass
        return clean

    def request_send_message(
        self,
        number: str,
        message: str,
        sender: str | None = None,
        hitl: bool = True,
        reply_to_message_id: str | None = None,
        reply_to_participant: str | None = None,
        quoted_text: str | None = None,
        mentions: list[str] | None = None,
        is_forwarded: bool = False,
        forwarding_score: int = 0,
        rich_link: dict | None = None,
    ) -> SendMessageResponse:
        """send message to a whatsapp user"""
        
        number = (number or "").strip()
        message = (message or "").strip()
        sender = (sender or "").strip()

        if not message:
            return SendMessageResponse(
                success=False,
                message="message is a required field, ask the user to provide it",
                data=None,
                status="failed",
                on_hold=False,
            )
        
        if not number:
            return SendMessageResponse(
                success=False,
                message="number is a required field, ask the user to provide it",
                data=None,
                status="failed",
                on_hold=False,
            )
        
        try:
            number = self.parse_tool.parse_phone_number(number)
        except ValueError as e:
            return SendMessageResponse(
                success=False,
                message=str(e),
                data=None,
                status="failed",
                on_hold=False,
            )

        sender_identifier = self._safe_normalize_identifier(sender) if sender else number
        sender_key = self._identity_key(sender_identifier)
        target_key = self._identity_key(number)

        # Determine if confirmation (HITL on-hold) is needed.
        # Skip on-hold when HITL is disabled (e.g. autonomous scheduled turns)
        # or when the target is the same as the requester (sender).
        is_different_recipient = False
        if sender_key and target_key:
            is_different_recipient = (target_key != sender_key)
        should_hold = bool(hitl) and is_different_recipient

        logger.debug(
            "request_send_message sender=%s number=%s sender_key=%s target_key=%s is_different_recipient=%s hitl=%s should_hold=%s",
            sender,
            number,
            sender_key,
            target_key,
            is_different_recipient,
            hitl,
            should_hold,
        )
        
        try:
            if should_hold:
                collection = self.db.get_collection(self.tmp_msg_collection)
                recipient_name = self._resolve_recipient_display_name(number)
                pending_id = f"pm_{uuid.uuid4().hex[:8]}"
                now_iso = datetime.now(timezone.utc).isoformat()
                collection.insert_one({
                    "pending_id": pending_id,
                    "user": sender,
                    "parameter": "send_message",
                    "pending_number": number,
                    "recipient_name": recipient_name,
                    "pending_message": message,
                    "created_at": now_iso,
                })
                total_pending = collection.count_documents({
                    "user": sender,
                    "parameter": {"$in": ["send_message", "send_file"]},
                })
                slot_num = max(1, int(total_pending))
                recipient_label = (
                    f"*{recipient_name}* ({number})"
                    if recipient_name and recipient_name != number
                    else f"*{number}*"
                )

                # Notify the original sender with slot index + mandatory recipient info.
                if sender:
                    build_msg = f"💬 [#{slot_num}] Pesan on-hold, menunggu konfirmasi (ID: `{pending_id}`)"
                    build_msg += f"\nPenerima: {recipient_label}"
                    build_msg += f"\nKetik `/send {slot_num}` (atau bilang _\"pending message {slot_num} kirim\"_) untuk kirim, `/unsend {slot_num}` untuk batal."
                    build_msg += "\n*Message Preview:*```\n" + message + "\n```"
                    notification_result = self.request_send_message(
                        sender,
                        build_msg,
                        sender,
                        hitl=False,
                    )
                    if not notification_result.success:
                        logger.warning(
                            "Failed to send on-hold notification to '%s': %s",
                            sender,
                            notification_result.message,
                        )
                return SendMessageResponse(
                    success=False,
                    message=(
                        f"message [#{slot_num}] (id={pending_id}) is on-hold and has NOT been sent yet. "
                        f"Pending confirmation for recipient: {recipient_name or number} ({number})."
                    ),
                    data={
                        "pending_id": pending_id,
                        "index": slot_num,
                        "recipient_number": number,
                        "recipient_name": recipient_name or number,
                    },
                    status="on_hold",
                    on_hold=True,
                )
                
            body: dict = {"number": number, "message": message}
            if is_different_recipient and sender:
                body["requester_chat_jid"] = sender
                body["requester_sender_jid"] = sender
            if reply_to_message_id:
                body["reply_to_message_id"] = reply_to_message_id.strip()
            if reply_to_participant:
                body["reply_to_participant"] = reply_to_participant.strip()
            if quoted_text:
                body["quoted_text"] = quoted_text.strip()
            if mentions:
                body["mentions"] = [str(m).strip() for m in mentions if str(m).strip()]
            if is_forwarded:
                body["is_forwarded"] = True
                if forwarding_score and forwarding_score > 0:
                    body["forwarding_score"] = int(forwarding_score)
            if rich_link:
                body["rich_link"] = rich_link

            response = requests.post(
                f"{self.__get_self_url()}message/send",
                json=body,
                timeout=120,
            )
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict):
                raise ValueError("invalid response format")

            payload.setdefault("data", None)
            payload.setdefault("status", "sent" if payload.get("success") else "failed")
            payload.setdefault("on_hold", False)
            res_obj = SendMessageResponse(**payload)

            # Non-blocking expressive reaction subprocess on outbound messages when enabled.
            if res_obj.success and isinstance(res_obj.data, dict) and res_obj.data.get("message_id"):
                try:
                    from backend.application.ai.helper.reaction_subprocess import ReactionSubprocess
                    ReactionSubprocess(wa_integration=self).schedule_reaction(
                        chat_jid=number,
                        message_id=str(res_obj.data["message_id"]),
                        text=message,
                        direction="output",
                        from_me=True,
                    )
                except Exception:
                    pass
            return res_obj
        except (requests.exceptions.RequestException, ValueError) as e:
            logger.error("Error sending message to '%s': %s", number, e)
            return SendMessageResponse(
                success=False,
                message=f"failed to send message: {e}",
                data=None,
                status="failed",
                on_hold=False,
            )
        except Exception as e:
            logger.exception("Unexpected error sending message to '%s'", number)
            return SendMessageResponse(
                success=False,
                message=f"failed to send message: {e}",
                data=None,
                status="failed",
                on_hold=False,
            )
    
    def send_message(self, sender: str, hitl: bool = True):
        """Send a message to a WhatsApp user and return a normalized success/failure response."""
        def _send(
            number: str,
            message: str,
            reply_to_message_id: str | None = None,
            reply_to_participant: str | None = None,
            quoted_text: str | None = None,
            mentions: list[str] | None = None,
        ) -> SendMessageResponse:
            return self.request_send_message(
                number,
                message,
                sender,
                hitl=hitl,
                reply_to_message_id=reply_to_message_id,
                reply_to_participant=reply_to_participant,
                quoted_text=quoted_text,
                mentions=mentions,
            )

        hitl_note = (
            "Interpret tool response status carefully: status='on_hold' means message has NOT "
            "been sent and still needs explicit user confirmation."
            if hitl
            else (
                "Human-in-the-loop (HITL) on-hold confirmation is DISABLED for this execution "
                "context (scheduled task); messages are sent directly without waiting for /send."
            )
        )
        
        return StructuredTool.from_function(
            func=_send,
            name="send_message",
            description=(
                "Send a WhatsApp message to a recipient identifier. Recipient can be a clean "
                "numeric user ID (for default server) or a full JID with server suffix such as "
                "@s.whatsapp.net or @lid. Only call this tool when both recipient and message are "
                "available. If one field is missing, ask for it first and do not execute this tool. "
                "Do not pass name-only aliases (example: 'ke reyhan' or 'to reyhan' without a phone number) as recipient identifier. "
                "If recipient is not numeric/JID and no confirmed number exists in context, use get_all_contacts first, "
                "ask the user to confirm the matched contact, then pass the confirmed JID/ID/Number here. "
                "For multi-turn chat, you may combine values from previous turns before calling. "
                f"{hitl_note}"
            ),
            args_schema=SendMessageInput
        )
        
    def request_send_file(
        self,
        number: str,
        file_path: str,
        caption: str | None = None,
        sender: str | None = None,
        allow_url: bool = False,
        hitl: bool = True,
        mode: str = "auto",
        view_once: bool = False,
        is_animated: bool = False,
        audio_seconds: int | None = None,
        reply_to_message_id: str | None = None,
        reply_to_participant: str | None = None,
        mentions: list[str] | None = None,
    ) -> SendMessageResponse:
        """send file to a whatsapp user"""
        number = (number or "").strip()
        file_path = _clean_file_path_or_url(file_path)
        caption = (caption or "").strip()
        sender = (sender or "").strip()
        mode = (mode or "auto").strip().lower()

        # Enforce Bot Configuration feature flags (default OFF) for Sticker, GIF, and View-Once.
        behavior_cfg = self.config.get_bot_behavior_config()
        if mode == "sticker" and not behavior_cfg.sticker_feature_enabled:
            return SendMessageResponse(
                success=False,
                message="Sticker feature is currently disabled (default OFF). Enable it via Dashboard #12 (Bot Configuration) or command `/sticker-mode on`.",
                data=None,
                status="failed",
                on_hold=False,
            )
        if mode == "gif" and not behavior_cfg.gif_feature_enabled:
            return SendMessageResponse(
                success=False,
                message="GIF playback feature is currently disabled (default OFF). Enable it via Dashboard #12 (Bot Configuration) or command `/gif-mode on`.",
                data=None,
                status="failed",
                on_hold=False,
            )
        if view_once and not behavior_cfg.view_once_feature_enabled:
            return SendMessageResponse(
                success=False,
                message="View-Once media feature is currently disabled (default OFF). Enable it via Dashboard #12 (Bot Configuration) or command `/viewonce-mode on`.",
                data=None,
                status="failed",
                on_hold=False,
            )

        if not file_path:
            return SendMessageResponse(
                success=False,
                message="file_path is a required field, ask the user to provide it",
                data=None,
                status="failed",
                on_hold=False,
            )
        
        # Remote URLs are restricted to trusted internal flows; local files must stay in playground/.
        parsed_file_url = urlparse(file_path)
        is_remote_file_url = parsed_file_url.scheme in {"http", "https"} and bool(parsed_file_url.netloc)
        if is_remote_file_url:
            if not allow_url:
                return SendMessageResponse(
                    success=False,
                    message="URL file sending is only allowed for trusted internal flows.",
                    data=None,
                    status="failed",
                    on_hold=False,
                )
        else:
            playground_root = str(Path(BASE_DIR, "playground").resolve())
            resolved_path = str(Path(file_path).resolve())
            if not resolved_path.startswith(playground_root):
                return SendMessageResponse(
                    success=False,
                    message="File must be inside the playground/ directory. Move or compress the file to playground/ first.",
                    data=None,
                    status="failed",
                    on_hold=False,
                )
            if not Path(resolved_path).is_file():
                return SendMessageResponse(
                    success=False,
                    message=f"File not found: {file_path}",
                    data=None,
                    status="failed",
                    on_hold=False,
                )
        
        if not number:
            return SendMessageResponse(
                success=False,
                message="number is a required field, ask the user to provide it",
                data=None,
                status="failed",
                on_hold=False,
            )

        try:
            number = self.parse_tool.parse_phone_number(number)
        except ValueError as e:
            return SendMessageResponse(
                success=False,
                message=str(e),
                data=None,
                status="failed",
                on_hold=False,
            )
            
        sender_identifier = self._safe_normalize_identifier(sender) if sender else number
        sender_key = self._identity_key(sender_identifier)
        target_key = self._identity_key(number)
        
        # Determine if confirmation (HITL on-hold) is needed.
        # Skip on-hold when HITL is disabled (e.g. autonomous scheduled turns)
        # or when the target is the same as the requester (sender).
        is_different_recipient = False
        if sender_key and target_key:
            is_different_recipient = (target_key != sender_key)
        should_hold = bool(hitl) and is_different_recipient

        logger.debug(
            "request_send_file sender=%s number=%s sender_key=%s target_key=%s is_different_recipient=%s hitl=%s should_hold=%s",
            sender,
            number,
            sender_key,
            target_key,
            is_different_recipient,
            hitl,
            should_hold,
        )
        
        try:
            if should_hold:
                collection = self.db.get_collection(self.tmp_msg_collection)
                recipient_name = self._resolve_recipient_display_name(number)
                pending_id = f"pm_{uuid.uuid4().hex[:8]}"
                now_iso = datetime.now(timezone.utc).isoformat()
                collection.insert_one({
                    "pending_id": pending_id,
                    "user": sender,
                    "parameter": "send_file",
                    "pending_number": number,
                    "recipient_name": recipient_name,
                    "pending_file": file_path,
                    "pending_caption": caption,
                    "created_at": now_iso,
                })
                total_pending = collection.count_documents({
                    "user": sender,
                    "parameter": {"$in": ["send_message", "send_file"]},
                })
                slot_num = max(1, int(total_pending))
                recipient_label = (
                    f"*{recipient_name}* ({number})"
                    if recipient_name and recipient_name != number
                    else f"*{number}*"
                )

                # Notify the original sender with slot index + mandatory recipient info.
                if sender:
                    build_msg = f"📎 [#{slot_num}] File on-hold, menunggu konfirmasi (ID: `{pending_id}`)"
                    build_msg += f"\nPenerima: {recipient_label}"
                    build_msg += f"\nKetik `/send {slot_num}` atau `/file-send` untuk kirim, `/unsend {slot_num}` untuk batal."
                    build_msg += "\n*File Path:*```\n" + file_path + "\n```"
                    if caption:
                        build_msg += f"\n*Caption:* {caption}"
                    notification_result = self.request_send_message(
                        sender,
                        build_msg,
                        sender,
                        hitl=False,
                    )
                    if not notification_result.success:
                        logger.warning(
                            "Failed to send on-hold notification to '%s': %s",
                            sender,
                            notification_result.message,
                        )
                return SendMessageResponse(
                    success=False,
                    message=(
                        f"file [#{slot_num}] (id={pending_id}) is on-hold and has NOT been sent yet. "
                        f"Pending confirmation for recipient: {recipient_name or number} ({number})."
                    ),
                    data={
                        "pending_id": pending_id,
                        "index": slot_num,
                        "recipient_number": number,
                        "recipient_name": recipient_name or number,
                    },
                    status="on_hold",
                    on_hold=True,
                )
            
            file_payload: dict = {
                "number": number,
                "file_path": file_path,
                "caption": caption,
                "mode": mode,
                "view_once": bool(view_once),
                "is_animated": bool(is_animated),
            }
            if audio_seconds and audio_seconds > 0:
                file_payload["audio_seconds"] = int(audio_seconds)
            if reply_to_message_id:
                file_payload["reply_to_message_id"] = reply_to_message_id.strip()
            if reply_to_participant:
                file_payload["reply_to_participant"] = reply_to_participant.strip()
            if mentions:
                file_payload["mentions"] = [str(m).strip() for m in mentions if str(m).strip()]
            if is_different_recipient and sender:
                file_payload["requester_chat_jid"] = sender
                file_payload["requester_sender_jid"] = sender

            response = requests.post(
                f"{self.__get_self_url()}message/send-file",
                json=file_payload,
                timeout=120,
            )
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict):
                raise ValueError("invalid response format")

            payload.setdefault("data", None)
            payload.setdefault("status", "sent" if payload.get("success") else "failed")
            payload.setdefault("on_hold", False)
            return SendMessageResponse(**payload)
        except (requests.exceptions.RequestException, ValueError) as e:
            logger.error("Error sending file to '%s': %s", number, e)
            return SendMessageResponse(
                success=False,
                message=f"failed to send file: {e}",
                data=None,
                status="failed",
                on_hold=False,
            )
    
    def send_file(self, sender: str, hitl: bool = True):
        """Send a file to a WhatsApp user and return a normalized success/failure response."""
        def _send(
            number: str,
            file_path: str,
            caption: str | None = None,
            mode: str = "auto",
            view_once: bool = False,
            is_animated: bool = False,
            audio_seconds: int | None = None,
            reply_to_message_id: str | None = None,
            reply_to_participant: str | None = None,
            mentions: list[str] | None = None,
        ) -> SendMessageResponse:
            return self.request_send_file(
                number,
                file_path,
                caption,
                sender,
                hitl=hitl,
                mode=mode,
                view_once=view_once,
                is_animated=is_animated,
                audio_seconds=audio_seconds,
                reply_to_message_id=reply_to_message_id,
                reply_to_participant=reply_to_participant,
                mentions=mentions,
            )

        hitl_note = (
            "Interpret tool response status: status='on_hold' means file on hold status and waiting for user confirmation to send."
            "On-hold status only applies when the recipient is different from the sender,"
            "and needs explicit user confirmation via /file-send or /file-unsend."
            if hitl
            else (
                "Human-in-the-loop (HITL) on-hold confirmation is DISABLED for this execution "
                "context (scheduled task); files are sent directly without waiting for /file-send."
            )
        )
        
        return StructuredTool.from_function(
            func=_send,
            name="send_file",
            description=(
                "Send a file to a WhatsApp recipient. The file_path MUST point to a file "
                "inside the 'playground/' directory — files outside playground are blocked. "
                "Before calling this tool, ALWAYS compress (except for images, videos or audio files) the target file/folder first using the "
                "'compress' tool (default format: zip). Pass the compressed file path as file_path. "
                "Workflow: compress → send_file. "
                "Only call this tool when recipient, file_path, and optional caption are available. "
                "If the recipient is missing, ask for it first. Do not pass name-only aliases as recipient. "
                "If recipient is not numeric/JID and no confirmed number exists in context, use get_all_contacts first, "
                "ask the user to confirm the matched contact, then pass the confirmed JID/ID/Number here. "
                f"{hitl_note}"
            ),
            args_schema=SendFileInput
        )
        
    def broadcast_message(self, message: str):
        """Broadcast a message to contacts.
        and return a normalized success/failure response. This is for one-way announcements.
        """
        message = (message or "").strip()

        if not message:
            return SendMessageResponse(
                success=False,
                message="message is a required field, ask the user to provide it",
                data=None,
                status="failed",
                on_hold=False,
            )        
        
        try:
            response = requests.post(
                f"{self.__get_self_url()}message/broadcast",
                json={"message": message},
                timeout=120,
            )
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict):
                raise ValueError("invalid response format")

            payload.setdefault("data", None)
            payload.setdefault("status", "sent" if payload.get("success") else "failed")
            payload.setdefault("on_hold", False)
            return SendMessageResponse(**payload)
        except requests.exceptions.HTTPError as e:
            response_body = ""
            if e.response is not None:
                response_body = (e.response.text or "").strip()

            detail = str(e)
            if response_body:
                detail = f"{detail}; response_body={response_body}"

            logger.error("Error sending broadcast message: %s", detail)
            return SendMessageResponse(
                success=False,
                message=f"failed to send broadcast message: {detail}",
                data=None,
                status="failed",
                on_hold=False,
            )
        except (requests.exceptions.RequestException, ValueError) as e:
            logger.error("Error sending broadcast message: %s", e)
            return SendMessageResponse(
                success=False,
                message=f"failed to send broadcast message: {e}",
                data=None,
                status="failed",
                on_hold=False,
            )

    # Get User Information Tool
    def get_user_information(self, number: str) -> GetUserInformationResponse:
        """Fetch WhatsApp contact information for a provided target number.

        This tool accepts a clean number or a full WhatsApp JID (e.g. @lid) for information about user in WhatsApp.
        It is only for lookup by explicit target input.
        Do not use this tool to get information about the current client/human
        who is currently chatting unless their number is explicitly provided as
        the lookup target.

        Returns a normalized response with explicit success/failure status.
        """
        
        try:
            number = self.parse_tool.parse_phone_number(number)
        except ValueError as e:
            return GetUserInformationResponse(
                success=False,
                message=str(e),
                data=None,
            )

        try:
            response = requests.get(f"{self.__get_self_url()}contact/info/{quote(number, safe='')}", timeout=120)
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict):
                raise ValueError("invalid response format")

            payload.setdefault("data", None)
            return GetUserInformationResponse(**payload)
        except (requests.exceptions.RequestException, ValueError) as e:
            logger.error("Error fetching user information for '%s': %s", number, e)
            return GetUserInformationResponse(
                success=False,
                message=f"failed to get user information: {e}",
                data=None,
            )
    
    def get_all_commands(self):
        """Get all available commands and their descriptions."""
        try:
            response = requests.get(f"{self.__get_self_url()}commands", timeout=120)
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict):
                raise ValueError("invalid response format")
            return payload.get("data", [])
        except (requests.exceptions.RequestException, ValueError) as e:
            logger.error("Error fetching commands: %s", e)
            return {"success": False, "message": f"failed to get commands: {e}", "data": None}
    
    def request_get_all_contacts(self):
        """Get all contacts from the WhatsApp server endpoint."""
        try:
            response = requests.get(f"{self.__get_self_url()}show-contacts", timeout=120)
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict):
                raise ValueError("invalid response format")
            return payload.get("data", [])
        except (requests.exceptions.RequestException, ValueError) as e:
            logger.error("Error fetching contacts: %s", e)
            return {"success": False, "message": f"failed to get contacts: {e}", "data": None}

    def get_all_contacts(self, sender: str | None = None):
        """Build a tool for listing/searching WhatsApp contacts."""
        def _get_all_contacts():
            return self.request_get_all_contacts()

        return StructuredTool.from_function(
            func=_get_all_contacts,
            name="get_all_contacts",
            description=(
                "Get the user's saved WhatsApp contacts, including names and JID/ID/Number when available. "
                "Use this when the user asks to search, list, or find a contact by name, and before "
                "send_message/send_file when the recipient is name-only. Match names case-insensitively "
                "against First Name, Full Name, and Push Name. Partial names can be likely matches, but "
                "you must ask the user to confirm a likely match before using its JID/ID/Number for a send action."
            ),
        )

    def store_ai_message_to_inbox(self, message: str, number: str):
        """Store a message from AI to the inbox collection in MongoDB."""
        try:
            number = self.parse_tool.parse_phone_number(number)
        except Exception as e:
            logger.error("Error parsing phone number: %s", e)
            return {"success": False, "message": f"invalid phone number: {e}", "data": None}

        sender_identifier = self._safe_normalize_identifier(number)
        try:
            response = requests.post(
                f"{self.__get_self_url()}store-ai-message", 
                json={"message": message, "number": sender_identifier}, 
                timeout=120
            )
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict):
                raise ValueError("invalid response format")
            return payload.get("data", [])
        except Exception as e:
            logger.error(f"Error storing AI message to inbox for number '{sender_identifier}': {e}")
            return {"success": False, "message": f"failed to store AI message to inbox: {e}", "data": None}

    def get_chat_history(self, number: str, limit: int = 25) -> list[dict]:
        """Fetch chronological WhatsApp chat history from Go WA Bot inbox store."""
        clean_num = (number or "").strip()
        if not clean_num:
            return []
        try:
            safe_limit = max(1, min(100, int(limit)))
            resp = requests.get(
                f"{self.__get_self_url()}chat/history/{quote(clean_num, safe='')}",
                params={"limit": safe_limit},
                timeout=15,
            )
            if not resp.ok:
                return []
            payload = resp.json()
            data = payload.get("data") if isinstance(payload, dict) else None
            return data if isinstance(data, list) else []
        except Exception as exc:
            logger.debug("WhatsAppIntegration.get_chat_history skipped for %s: %s", clean_num, exc)
            return []

    def requests_broadcast_to_admins(
        self,
        client_number: str,
        message: str,
        pause_ai_reply: bool = True,
        notify_type: str = "escalation",
        file_paths: list[str] | None = None,
    ):
        """Broadcast an alert/escalation to all configured admin contacts.

        Supports dynamic flow:
        - `pause_ai_reply=True`: pauses AI auto-reply for `client_number` (only if delivery succeeds).
        - `pause_ai_reply=False`: sends a silent background alert to admins while AI stays active.
        - `notify_type`: 'important_info' | 'handoff' | 'escalation'.
        """
        client_number = (client_number or "").strip()
        message = (message or "").strip()
        clean_type = str(notify_type or "escalation").strip().lower()
        if clean_type not in {"escalation", "important_info", "handoff"}:
            clean_type = "escalation"
        should_pause = bool(pause_ai_reply)

        if not message:
            time.sleep(random.uniform(0.5, 2))  # Small delay to avoid rapid-fire logging
            return SendMessageResponse(
                success=False,
                message="message is a required field",
                data=None,
                status="failed",
                on_hold=False,
            )

        admin_config = self.access_db.get_admins_data()
        admins = admin_config.numbers
        if not admins:
            logger.warning("No admin contacts found for broadcasting.")
            return SendMessageResponse(
                success=False,
                message="No admin contacts found for broadcasting.",
                data={"sent_count": 0, "failed_admins": [], "paused_ai_reply": False, "notify_type": clean_type},
                status="failed",
                on_hold=False,
            )

        header_map = {
            "important_info": f"📌 Important Update from {client_number}:",
            "handoff": f"🙋 Handoff Request from {client_number}:",
            "escalation": f"🔔 Escalation Alert from {client_number}:",
        }
        status_footer = (
            "[AI Auto-Reply: PAUSED — awaiting admin takeover]"
            if should_pause
            else "[AI Auto-Reply: ACTIVE — silent notification]"
        )
        formatted_admin_msg = f"{header_map[clean_type]}\n\n{message}\n\n{status_footer}"

        sent_count = 0
        failed_admins: list[str] = []
        for admin in admins:
            admin_number = admin.number.strip()
            if not admin_number:
                continue

            notification_result = self.request_send_message(
                admin_number,
                message=formatted_admin_msg,
                sender=admin_number,
                hitl=False,
            )
            if not notification_result.success:
                failed_admins.append(admin_number)
                logger.warning(
                    "Failed to send admin notification to '%s': %s",
                    admin_number,
                    notification_result.message,
                )
            else:
                sent_count += 1
                # Dynamically forward any attached guest media/files to this admin
                for fpath in (file_paths or []):
                    clean_fp = str(fpath or "").strip()
                    if not clean_fp:
                        continue
                    try:
                        self.request_send_file(
                            admin_number,
                            clean_fp,
                            caption=f"📎 Lampiran dari {client_number}",
                            sender=admin_number,
                            hitl=False,
                        )
                    except Exception as fwd_exc:
                        logger.warning("Failed forwarding attachment '%s' to admin '%s': %s", clean_fp, admin_number, fwd_exc)

        paused_ai_reply = False
        if sent_count > 0 and should_pause:
            self.access_db.disable_ai_reply(client_number)
            paused_ai_reply = True

        return SendMessageResponse(
            success=sent_count > 0,
            message=(
                "Notification sent to admins."
                if sent_count > 0
                else "Failed to send notification to admins."
            ),
            data={
                "sent_count": sent_count,
                "failed_admins": failed_admins,
                "paused_ai_reply": paused_ai_reply,
                "notify_type": clean_type,
            },
            status="sent" if sent_count > 0 else "failed",
            on_hold=False,
        )

    def broadcast_to_admins(self, client_number: str, chat_storage=None):
        """Broadcast an escalation or silent important alert (optionally forwarding guest files) to configured admins."""
        def _broadcast(
            message: str,
            pause_ai_reply: bool = True,
            notify_type: str = "escalation",
            file_ids: list[str] | None = None,
        ) -> SendMessageResponse:
            resolved_paths: list[str] = []
            if file_ids and chat_storage is not None:
                try:
                    resolved_paths = chat_storage.resolve_file_paths_for_chat(client_number, list(file_ids))
                except Exception as exc:
                    logger.warning("Failed resolving chat_storage file_ids for admin broadcast: %s", exc)
            return self.requests_broadcast_to_admins(
                client_number,
                message,
                pause_ai_reply=pause_ai_reply,
                notify_type=notify_type,
                file_paths=resolved_paths,
            )

        return StructuredTool.from_function(
            func=_broadcast,
            name="broadcast_to_admins",
            description=(
                "Send an internal alert or escalation to configured admins/owner (optionally forwarding guest "
                "images/files via `file_ids` from chat_storage when relevant). "
                "Supports both full human handoff (pause_ai_reply=True, notify_type='handoff'|'escalation') "
                "and silent important-info relay (pause_ai_reply=False, notify_type='important_info') "
                "so the LLM can adjust its user-facing response dynamically according to the active persona "
                "(including stealth/human-mimic personas that must NOT reveal admin/AI mechanics to the chat partner)."
            ),
            args_schema=BroadcastToAdminsInput,
        )

    # ------------------------------------------------------------------
    # Phase 1 WhatsApp Rich Primitives & Lookup Tools
    # ------------------------------------------------------------------

    def request_react_to_message(
        self,
        chat_jid: str,
        message_id: str,
        emoji: str,
        sender_jid: str | None = None,
        from_me: bool = False,
    ) -> dict:
        try:
            chat_jid = self.parse_tool.parse_phone_number(chat_jid)
        except ValueError as e:
            return {"success": False, "message": str(e), "data": None}
        try:
            resp = requests.post(
                f"{self.__get_self_url()}message/react",
                json={
                    "chat_jid": chat_jid,
                    "sender_jid": (sender_jid or "").strip(),
                    "message_id": (message_id or "").strip(),
                    "emoji": (emoji or "").strip(),
                    "from_me": bool(from_me),
                },
                timeout=60,
            )
            resp.raise_for_status()
            return resp.json()
        except Exception as e:
            logger.error("Error reacting to message '%s': %s", message_id, e)
            return {"success": False, "message": f"failed to react: {e}", "data": None}

    def react_to_message(self):
        return StructuredTool.from_function(
            func=self.request_react_to_message,
            name="react_to_message",
            description=(
                "Add or remove an emoji reaction on a specific WhatsApp message. "
                "Pass emoji='remove' or '' to remove an existing reaction."
            ),
            args_schema=ReactToMessageInput,
        )

    def request_edit_message(self, chat_jid: str, message_id: str, new_text: str) -> dict:
        try:
            chat_jid = self.parse_tool.parse_phone_number(chat_jid)
        except ValueError as e:
            return {"success": False, "message": str(e), "data": None}
        try:
            resp = requests.post(
                f"{self.__get_self_url()}message/edit",
                json={
                    "chat_jid": chat_jid,
                    "message_id": (message_id or "").strip(),
                    "new_text": (new_text or "").strip(),
                },
                timeout=60,
            )
            resp.raise_for_status()
            return resp.json()
        except Exception as e:
            logger.error("Error editing message '%s': %s", message_id, e)
            return {"success": False, "message": f"failed to edit message: {e}", "data": None}

    def edit_message(self):
        return StructuredTool.from_function(
            func=self.request_edit_message,
            name="edit_message",
            description=(
                "Edit a WhatsApp message previously sent by the bot using its message_id. "
                "Useful for updating progress messages or correcting a typo in place."
            ),
            args_schema=EditMessageInput,
        )

    def request_revoke_message(
        self,
        chat_jid: str,
        message_id: str,
        sender_jid: str | None = None,
    ) -> dict:
        try:
            chat_jid = self.parse_tool.parse_phone_number(chat_jid)
        except ValueError as e:
            return {"success": False, "message": str(e), "data": None}
        try:
            resp = requests.post(
                f"{self.__get_self_url()}message/revoke",
                json={
                    "chat_jid": chat_jid,
                    "sender_jid": (sender_jid or "").strip(),
                    "message_id": (message_id or "").strip(),
                },
                timeout=60,
            )
            resp.raise_for_status()
            return resp.json()
        except Exception as e:
            logger.error("Error revoking message '%s': %s", message_id, e)
            return {"success": False, "message": f"failed to revoke message: {e}", "data": None}

    def revoke_message(self):
        return StructuredTool.from_function(
            func=self.request_revoke_message,
            name="revoke_message",
            description=(
                "Unsend/revoke a WhatsApp message using its message_id. "
                "When a user replies to one of the bot's messages asking to delete/unsend it, "
                "use the quoted message's stanza/message ID with sender_jid=None to unsend the bot's message."
            ),
            args_schema=RevokeMessageInput,
        )

    def request_check_whatsapp_numbers(self, numbers: list[str]) -> dict:
        try:
            resp = requests.post(
                f"{self.__get_self_url()}contact/check",
                json={"numbers": [str(n).strip() for n in numbers if str(n).strip()]},
                timeout=60,
            )
            resp.raise_for_status()
            return resp.json()
        except Exception as e:
            logger.error("Error checking WhatsApp numbers: %s", e)
            return {"success": False, "message": f"failed to check numbers: {e}", "data": None}

    def check_whatsapp_numbers(self):
        return StructuredTool.from_function(
            func=self.request_check_whatsapp_numbers,
            name="check_whatsapp_numbers",
            description=(
                "Verify whether one or more phone numbers are registered on WhatsApp and get their canonical JIDs."
            ),
            args_schema=CheckWhatsAppNumbersInput,
        )

    def request_get_profile_picture(self, target: str, preview: bool = False) -> dict:
        try:
            normalized = self.parse_tool.parse_phone_number(target)
        except ValueError as e:
            return {"success": False, "message": str(e), "data": None}
        try:
            resp = requests.get(
                f"{self.__get_self_url()}contact/picture/{quote(normalized, safe='')}",
                params={"preview": "true" if preview else "false"},
                timeout=60,
            )
            resp.raise_for_status()
            return resp.json()
        except Exception as e:
            logger.error("Error fetching profile picture for '%s': %s", target, e)
            return {"success": False, "message": f"failed to get profile picture: {e}", "data": None}

    def get_profile_picture(self):
        return StructuredTool.from_function(
            func=self.request_get_profile_picture,
            name="get_profile_picture",
            description=(
                "Fetch the WhatsApp profile picture URL/info for a user phone number, JID, or group JID."
            ),
            args_schema=GetProfilePictureInput,
        )

    def request_get_user_detail(self, targets: list[str]) -> dict:
        cleaned = []
        for t in targets:
            try:
                cleaned.append(self.parse_tool.parse_phone_number(str(t)))
            except ValueError:
                if str(t).strip():
                    cleaned.append(str(t).strip())
        try:
            resp = requests.post(
                f"{self.__get_self_url()}contact/user-info",
                json={"targets": cleaned},
                timeout=60,
            )
            resp.raise_for_status()
            return resp.json()
        except Exception as e:
            logger.error("Error fetching server user info: %s", e)
            return {"success": False, "message": f"failed to get user detail: {e}", "data": None}

    def get_user_detail(self):
        return StructuredTool.from_function(
            func=self.request_get_user_detail,
            name="get_user_detail",
            description=(
                "Fetch live server-side WhatsApp profile details (about/status, verified business name, picture ID, device count) for one or more numbers/JIDs."
            ),
            args_schema=GetUserDetailInput,
        )

    def forward_message(self, sender: str, hitl: bool = True):
        def _forward(number: str, message: str, forwarding_score: int = 1) -> SendMessageResponse:
            return self.request_send_message(
                number=number,
                message=message,
                sender=sender,
                hitl=hitl,
                is_forwarded=True,
                forwarding_score=forwarding_score,
            )

        return StructuredTool.from_function(
            func=_forward,
            name="forward_message",
            description=(
                "Send a WhatsApp message with the native 'Forwarded' flag enabled. "
                "ONLY use this tool when the user EXPLICITLY asks to forward or relay a message "
                "(e.g., 'tolong teruskan pesan ini ke...', 'forward this to...'). "
                "Do not use for ordinary replies or normal send_message calls."
            ),
            args_schema=ForwardMessageInput,
        )

    def send_rich_link_message(self, sender: str, hitl: bool = True):
        def _send_rich(
            number: str,
            message: str,
            title: str,
            source_url: str,
            body: str | None = None,
            media_url: str | None = None,
            thumbnail_path: str | None = None,
            mentions: list[str] | None = None,
        ) -> SendMessageResponse:
            resolved_thumb = ""
            if thumbnail_path:
                playground_root = str(Path(BASE_DIR, "playground").resolve())
                cand = str(Path(thumbnail_path).resolve())
                if cand.startswith(playground_root) and Path(cand).is_file():
                    resolved_thumb = cand
            return self.request_send_message(
                number=number,
                message=message,
                sender=sender,
                hitl=hitl,
                mentions=mentions,
                rich_link={
                    "title": title,
                    "body": body or "",
                    "source_url": source_url,
                    "media_url": media_url or source_url,
                    "thumbnail_path": resolved_thumb,
                },
            )

        return StructuredTool.from_function(
            func=_send_rich,
            name="send_rich_link_message",
            description=(
                "Send a WhatsApp message with a rich ExternalAdReply preview card (title, body, clickable URL, and optional thumbnail inside playground/)."
            ),
            args_schema=SendRichLinkInput,
        )
    
