"""Group, Chat, Contact & Moderation tools for the AI agent.

Communicates with the Go Gin server ``/v1/group/*``, ``/v1/contact/*``, and
``/v1/chat/*`` endpoints and respects per-group / global HITL switches
(``auto`` vs ``manual``) plus admin authorization via ``DBAcess.is_admin``.
"""

from __future__ import annotations

import logging
import os
from typing import Literal
from urllib.parse import quote

import requests
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

from backend.application.ai.tools.dbaccess import DBAcess
from config.config import Config

logger = logging.getLogger("uvicorn.error")


class GetGroupInfoInput(BaseModel):
    group_jid: str = Field(description="WhatsApp group JID (e.g. 120363xxx@g.us). Required.")


class ManageGroupParticipantsInput(BaseModel):
    group_jid: str = Field(description="Target WhatsApp group JID. Required.")
    targets: list[str] = Field(description="List of participant phone numbers or JIDs. Required.")
    action: Literal["add", "remove", "promote", "demote"] = Field(description="Action to execute on participants. Required.")
    confirmed: bool = Field(
        default=False,
        description="Set True ONLY after the admin explicitly confirmed when group member HITL mode is 'manual'.",
    )


class UpdateGroupSettingsInput(BaseModel):
    group_jid: str = Field(description="Target WhatsApp group JID. Required.")
    name: str | None = Field(default=None, description="New group name.")
    topic: str | None = Field(default=None, description="New group topic/description.")
    photo_path: str | None = Field(default=None, description="Local image path inside playground/ (empty string '' removes group photo).")
    announce: bool | None = Field(default=None, description="True = only admins can send messages; False = everyone can send.")
    locked: bool | None = Field(default=None, description="True = only admins can edit group info; False = everyone can edit.")
    confirmed: bool = Field(
        default=False,
        description="Set True ONLY after admin explicitly confirmed when group settings HITL mode is 'manual'.",
    )


class GroupInviteActionInput(BaseModel):
    action: Literal["get_link", "reset_link", "preview_link", "join_link"] = Field(description="Invite link operation. Required.")
    group_jid: str | None = Field(default=None, description="Group JID (required for get_link / reset_link).")
    link: str | None = Field(default=None, description="Invite link or code (required for preview_link / join_link).")
    confirmed: bool = Field(default=False, description="Set True after explicit confirmation for reset_link or join_link.")


class LeaveGroupInput(BaseModel):
    group_jid: str = Field(description="Group JID to leave. Required.")
    confirmed: bool = Field(default=False, description="Must be True after explicit user/admin confirmation before leaving.")


class MentionGroupMembersInput(BaseModel):
    group_jid: str = Field(description="Target group JID. Required.")
    message: str = Field(description="Message text to send. Required.")
    target_jids: list[str] | None = Field(
        default=None,
        description="Specific participant JIDs to mention. Leave empty and set tag_all=True to mention everyone in the group.",
    )
    tag_all: bool = Field(default=False, description="True to mention all members in the group.")


class ManageGroupModerationInput(BaseModel):
    group_jid: str = Field(description="Target group JID. Required.")
    action: Literal[
        "set_policy",
        "timeout_add",
        "timeout_remove",
        "timeout_clear",
    ] = Field(description="Moderation operation. Required.")
    anti_link_enabled: bool | None = Field(default=None)
    welcome_msg_enabled: bool | None = Field(default=None)
    leave_msg_enabled: bool | None = Field(default=None)
    group_event_memory_enabled: bool | None = Field(default=None)
    anti_unsend_enabled: bool | None = Field(default=None)
    member_management_hitl: Literal["", "manual", "auto"] | None = Field(default=None)
    group_settings_hitl: Literal["", "manual", "auto"] | None = Field(default=None)
    user_jid: str | None = Field(default=None, description="Target user JID/number for timeout_add or timeout_remove.")
    duration: str | None = Field(default="10m", description="Duration string (e.g. 5m, 1h, 1d) for timeout_add.")
    reason: str | None = Field(default="", description="Optional reason for timeout.")


class ManageBlocklistInput(BaseModel):
    action: Literal["list", "block", "unblock"] = Field(description="Blocklist operation. Required.")
    target: str | None = Field(default=None, description="Phone number or JID (required for block/unblock).")
    confirmed: bool = Field(default=False, description="Must be True after explicit confirmation for block/unblock.")


class MuteChatInput(BaseModel):
    chat_jid: str = Field(description="Chat or group JID. Required.")
    mute: bool = Field(description="True to mute, False to unmute.")
    duration: str | None = Field(default="8h", description="Duration (e.g. 8h, 1d, 1w, or 'forever').")


class DeleteChatInput(BaseModel):
    chat_jid: str = Field(description="Chat JID to delete via AppState. Required.")
    confirmed: bool = Field(default=False, description="Must be True after explicit confirmation.")


class UpdateBotProfileInput(BaseModel):
    name: str = Field(description="New WhatsApp push name for the bot (1-25 characters). Required.")
    confirmed: bool = Field(default=False, description="Must be True after explicit confirmation.")


class GroupChatTools:
    def __init__(self):
        self.config = Config()
        self.db_access = DBAcess()

    def _base_url(self) -> str:
        gin_cfg = self.config.get_gin_server_config()
        host = (os.getenv("GIN_SERVER_HOST") or "").strip() or gin_cfg.host
        port = (os.getenv("GIN_SERVER_PORT") or "").strip() or gin_cfg.port
        return f"http://{host}:{port}/v1/"

    def _get_group_policy(self, group_jid: str) -> dict:
        try:
            r = requests.get(f"{self._base_url()}group/policy/{quote(group_jid, safe='')}", timeout=30)
            r.raise_for_status()
            return r.json().get("data") or {}
        except Exception:
            return {}

    def _effective_hitl(self, group_jid: str, kind: str) -> str:
        policy = self._get_group_policy(group_jid)
        val = (policy.get(f"{kind}_hitl") or "").strip().lower()
        if val in {"auto", "manual"}:
            return val
        beh = self.config.get_bot_behavior_config()
        if kind == "member_management":
            return (beh.default_group_member_hitl or "manual").lower()
        return (beh.default_group_settings_hitl or "manual").lower()

    def _require_admin(self, actor: str) -> str | None:
        if not actor:
            return "[ERROR] admin-only: sender identity unavailable."
        try:
            if not self.db_access.is_admin(actor):
                return "[ERROR] admin-only: you are not authorized to perform this management action."
        except Exception:
            return "[ERROR] admin-only: failed to verify admin authorization."
        return None

    def _require_bot_group_admin(self, group_jid: str) -> str | None:
        """Verify the WhatsApp bot/AI agent account itself is an admin in the target group."""
        clean_jid = (group_jid or "").strip()
        if not clean_jid:
            return "[ERROR] group_jid is required."
        try:
            r = requests.get(f"{self._base_url()}group/info/{quote(clean_jid, safe='')}", timeout=30)
            r.raise_for_status()
            payload = r.json()
            detail = (payload.get("data") or {}).get("detail") or {}
            if not detail.get("bot_is_admin", False):
                return (
                    f"[ERROR] bot_not_group_admin: AI Agent / bot is NOT an admin in group {clean_jid}. "
                    "Group management CRUD is disabled unless the bot is promoted to group admin."
                )
            return None
        except Exception as exc:
            return f"[ERROR] bot_not_group_admin: failed to verify bot admin status in group {clean_jid}: {exc}"

    # --- Tool Builders ---

    def list_joined_groups(self):
        def _list() -> dict:
            try:
                r = requests.get(f"{self._base_url()}groups", timeout=60)
                r.raise_for_status()
                return r.json()
            except Exception as e:
                return {"success": False, "message": f"failed to list groups: {e}", "data": None}

        return StructuredTool.from_function(
            func=_list,
            name="list_joined_groups",
            description="List all WhatsApp groups and communities the bot has joined, including JIDs, names, member counts, and whether the bot is an admin.",
        )

    def get_group_info(self):
        def _info(group_jid: str) -> dict:
            try:
                r = requests.get(f"{self._base_url()}group/info/{quote(group_jid, safe='')}", timeout=60)
                r.raise_for_status()
                return r.json()
            except Exception as e:
                return {"success": False, "message": f"failed to get group info: {e}", "data": None}

        return StructuredTool.from_function(
            func=_info,
            name="get_group_info",
            description=(
                "Get full detail for a WhatsApp group: name, topic, member list (JIDs, names, phone numbers, admin roles), "
                "and per-group moderation/memory policies. Call this before tagging specific members by name in a group."
            ),
            args_schema=GetGroupInfoInput,
        )

    def manage_group_participants(self, actor: str):
        def _manage(group_jid: str, targets: list[str], action: str, confirmed: bool = False) -> dict:
            if err := self._require_admin(actor):
                return {"success": False, "message": err}
            if bot_err := self._require_bot_group_admin(group_jid):
                return {"success": False, "status": "bot_not_group_admin", "message": bot_err}
            hitl_mode = self._effective_hitl(group_jid, "member_management")
            if hitl_mode == "manual" and not confirmed:
                return {
                    "success": False,
                    "status": "confirmation_required",
                    "message": (
                        f"HITL mode for member management in {group_jid} is 'manual'. "
                        f"Ask the admin to confirm before executing '{action}' on {targets}, then call again with confirmed=True."
                    ),
                }
            try:
                r = requests.post(
                    f"{self._base_url()}group/participants",
                    json={"group_jid": group_jid, "targets": targets, "action": action},
                    timeout=60,
                )
                r.raise_for_status()
                return r.json()
            except Exception as e:
                return {"success": False, "message": f"failed to {action} participants: {e}"}

        return StructuredTool.from_function(
            func=_manage,
            name="manage_group_participants",
            description="Add, remove (kick), promote, or demote WhatsApp group members. Admin-only; respects per-group HITL switch (auto vs manual).",
            args_schema=ManageGroupParticipantsInput,
        )

    def update_group_settings(self, actor: str):
        def _update(
            group_jid: str,
            name: str | None = None,
            topic: str | None = None,
            photo_path: str | None = None,
            announce: bool | None = None,
            locked: bool | None = None,
            confirmed: bool = False,
        ) -> dict:
            if err := self._require_admin(actor):
                return {"success": False, "message": err}
            if bot_err := self._require_bot_group_admin(group_jid):
                return {"success": False, "status": "bot_not_group_admin", "message": bot_err}
            hitl_mode = self._effective_hitl(group_jid, "group_settings")
            if hitl_mode == "manual" and not confirmed:
                return {
                    "success": False,
                    "status": "confirmation_required",
                    "message": (
                        f"HITL mode for group settings in {group_jid} is 'manual'. "
                        "Ask the admin to confirm the requested setting changes, then call again with confirmed=True."
                    ),
                }
            payload: dict = {"group_jid": group_jid}
            if name is not None:
                payload["name"] = name
            if topic is not None:
                payload["topic"] = topic
            if photo_path is not None:
                payload["photo_path"] = photo_path
            if announce is not None:
                payload["announce"] = announce
            if locked is not None:
                payload["locked"] = locked
            try:
                r = requests.patch(f"{self._base_url()}group/settings", json=payload, timeout=60)
                r.raise_for_status()
                return r.json()
            except Exception as e:
                return {"success": False, "message": f"failed to update group settings: {e}"}

        return StructuredTool.from_function(
            func=_update,
            name="update_group_settings",
            description="Update WhatsApp group settings (name, topic, photo, announce mode, lock info). Admin-only; respects per-group HITL switch (auto vs manual).",
            args_schema=UpdateGroupSettingsInput,
        )

    def group_invite_actions(self, actor: str):
        def _invite(action: str, group_jid: str | None = None, link: str | None = None, confirmed: bool = False) -> dict:
            if action in {"get_link", "reset_link"}:
                if bot_err := self._require_bot_group_admin(group_jid or ""):
                    return {"success": False, "status": "bot_not_group_admin", "message": bot_err}
            if action in {"reset_link", "join_link"}:
                if err := self._require_admin(actor):
                    return {"success": False, "message": err}
                if not confirmed:
                    return {
                        "success": False,
                        "status": "confirmation_required",
                        "message": f"Ask the admin to confirm before running '{action}', then call with confirmed=True.",
                    }
            try:
                if action in {"get_link", "reset_link"}:
                    r = requests.post(
                        f"{self._base_url()}group/invite-link",
                        json={"group_jid": group_jid or "", "reset": action == "reset_link"},
                        timeout=60,
                    )
                elif action == "preview_link":
                    r = requests.post(f"{self._base_url()}group/preview-link", json={"link": link or ""}, timeout=60)
                else:
                    r = requests.post(f"{self._base_url()}group/join", json={"link": link or ""}, timeout=60)
                r.raise_for_status()
                return r.json()
            except Exception as e:
                return {"success": False, "message": f"group invite action failed: {e}"}

        return StructuredTool.from_function(
            func=_invite,
            name="group_invite_actions",
            description="Get or reset a group's invite link, preview a group from an invite link, or join a group via invite link.",
            args_schema=GroupInviteActionInput,
        )

    def leave_group(self, actor: str):
        def _leave(group_jid: str, confirmed: bool = False) -> dict:
            if err := self._require_admin(actor):
                return {"success": False, "message": err}
            if not confirmed:
                return {
                    "success": False,
                    "status": "confirmation_required",
                    "message": f"Leaving group {group_jid} is irreversible without re-invite. Ask admin to confirm, then call with confirmed=True.",
                }
            try:
                r = requests.post(f"{self._base_url()}group/leave", json={"group_jid": group_jid}, timeout=60)
                r.raise_for_status()
                return r.json()
            except Exception as e:
                return {"success": False, "message": f"failed to leave group: {e}"}

        return StructuredTool.from_function(
            func=_leave,
            name="leave_group",
            description="Make the bot leave a WhatsApp group or community. Admin-only and requires explicit confirmation.",
            args_schema=LeaveGroupInput,
        )

    def mention_group_members(self):
        def _mention(group_jid: str, message: str, target_jids: list[str] | None = None, tag_all: bool = False) -> dict:
            mentions = list(target_jids or [])
            final_msg = message.strip()
            if tag_all or not mentions:
                try:
                    info_r = requests.get(f"{self._base_url()}group/info/{quote(group_jid, safe='')}", timeout=60)
                    info_r.raise_for_status()
                    participants = (info_r.json().get("data") or {}).get("detail", {}).get("participants") or []
                    if tag_all:
                        mentions = [p["jid"] for p in participants if p.get("jid")]
                        tags = " ".join(f"@{j.split('@')[0]}" for j in mentions)
                        final_msg = f"{final_msg}\n\n{tags}"
                except Exception as e:
                    return {"success": False, "message": f"failed to resolve group members: {e}"}
            try:
                r = requests.post(
                    f"{self._base_url()}message/send",
                    json={"number": group_jid, "message": final_msg, "mentions": mentions},
                    timeout=60,
                )
                r.raise_for_status()
                return r.json()
            except Exception as e:
                return {"success": False, "message": f"failed to send mention message: {e}"}

        return StructuredTool.from_function(
            func=_mention,
            name="mention_group_members",
            description=(
                "Send a message to a group mentioning specific members (use get_group_info first to map names to JIDs) "
                "or tagging everyone (tag_all=True). Use naturally like a human teammate when addressing specific people in a group."
            ),
            args_schema=MentionGroupMembersInput,
        )

    def manage_group_moderation(self, actor: str):
        def _mod(
            group_jid: str,
            action: str,
            anti_link_enabled: bool | None = None,
            welcome_msg_enabled: bool | None = None,
            leave_msg_enabled: bool | None = None,
            group_event_memory_enabled: bool | None = None,
            anti_unsend_enabled: bool | None = None,
            member_management_hitl: str | None = None,
            group_settings_hitl: str | None = None,
            user_jid: str | None = None,
            duration: str | None = "10m",
            reason: str | None = "",
        ) -> dict:
            if err := self._require_admin(actor):
                return {"success": False, "message": err}
            if bot_err := self._require_bot_group_admin(group_jid):
                return {"success": False, "status": "bot_not_group_admin", "message": bot_err}
            try:
                if action == "set_policy":
                    current = self._get_group_policy(group_jid)
                    updates = {
                        "anti_link_enabled": anti_link_enabled,
                        "welcome_msg_enabled": welcome_msg_enabled,
                        "leave_msg_enabled": leave_msg_enabled,
                        "group_event_memory_enabled": group_event_memory_enabled,
                        "anti_unsend_enabled": anti_unsend_enabled,
                        "member_management_hitl": member_management_hitl,
                        "group_settings_hitl": group_settings_hitl,
                    }
                    for k, v in updates.items():
                        if v is not None:
                            current[k] = v
                    r = requests.put(f"{self._base_url()}group/policy/{quote(group_jid, safe='')}", json=current, timeout=60)
                elif action == "timeout_add":
                    r = requests.post(
                        f"{self._base_url()}group/timeout",
                        json={"group_jid": group_jid, "user_jid": user_jid or "", "duration": duration or "10m", "reason": reason or ""},
                        timeout=60,
                    )
                elif action == "timeout_remove":
                    r = requests.delete(
                        f"{self._base_url()}group/timeout",
                        json={"group_jid": group_jid, "user_jid": user_jid or ""},
                        timeout=60,
                    )
                else:
                    r = requests.delete(
                        f"{self._base_url()}group/timeout",
                        json={"group_jid": group_jid, "user_jid": "all"},
                        timeout=60,
                    )
                r.raise_for_status()
                return r.json()
            except Exception as e:
                return {"success": False, "message": f"moderation update failed: {e}"}

        return StructuredTool.from_function(
            func=_mod,
            name="manage_group_moderation",
            description=(
                "Configure per-group moderation & policies (anti-link, welcome/leave message, opt-in group event memory, "
                "opt-in anti-unsend, member/settings HITL switch) or add/remove/clear member timeouts. Admin-only."
            ),
            args_schema=ManageGroupModerationInput,
        )

    def manage_blocklist(self, actor: str):
        def _block(action: str, target: str | None = None, confirmed: bool = False) -> dict:
            if err := self._require_admin(actor):
                return {"success": False, "message": err}
            if action in {"block", "unblock"} and not confirmed:
                return {
                    "success": False,
                    "status": "confirmation_required",
                    "message": f"Ask admin to confirm before running '{action}' on '{target}', then call with confirmed=True.",
                }
            try:
                if action == "list":
                    r = requests.get(f"{self._base_url()}contact/blocklist", timeout=60)
                elif action == "block":
                    r = requests.post(f"{self._base_url()}contact/block", json={"target": target or ""}, timeout=60)
                else:
                    r = requests.post(f"{self._base_url()}contact/unblock", json={"target": target or ""}, timeout=60)
                r.raise_for_status()
                return r.json()
            except Exception as e:
                return {"success": False, "message": f"blocklist action failed: {e}"}

        return StructuredTool.from_function(
            func=_block,
            name="manage_blocklist",
            description="List blocked WhatsApp contacts, or block/unblock a number or JID. Admin-only.",
            args_schema=ManageBlocklistInput,
        )

    def mute_chat(self, actor: str):
        def _mute(chat_jid: str, mute: bool, duration: str | None = "8h") -> dict:
            if err := self._require_admin(actor):
                return {"success": False, "message": err}
            try:
                r = requests.post(
                    f"{self._base_url()}chat/mute",
                    json={"chat_jid": chat_jid, "mute": mute, "duration": duration or ""},
                    timeout=60,
                )
                r.raise_for_status()
                return r.json()
            except Exception as e:
                return {"success": False, "message": f"mute chat failed: {e}"}

        return StructuredTool.from_function(
            func=_mute,
            name="mute_chat",
            description="Mute or unmute WhatsApp notifications for a chat or group. Admin-only.",
            args_schema=MuteChatInput,
        )

    def delete_chat(self, actor: str):
        def _delete(chat_jid: str, confirmed: bool = False) -> dict:
            if err := self._require_admin(actor):
                return {"success": False, "message": err}
            if not confirmed:
                return {
                    "success": False,
                    "status": "confirmation_required",
                    "message": f"Ask admin to confirm deleting chat {chat_jid}, then call with confirmed=True.",
                }
            try:
                r = requests.post(f"{self._base_url()}chat/delete", json={"chat_jid": chat_jid}, timeout=60)
                r.raise_for_status()
                return r.json()
            except Exception as e:
                return {"success": False, "message": f"delete chat failed: {e}"}

        return StructuredTool.from_function(
            func=_delete,
            name="delete_chat",
            description="Delete a WhatsApp chat via AppState patch. Admin-only and requires explicit confirmation.",
            args_schema=DeleteChatInput,
        )

    def update_bot_profile(self, actor: str):
        def _profile(name: str, confirmed: bool = False) -> dict:
            if err := self._require_admin(actor):
                return {"success": False, "message": err}
            if not confirmed:
                return {
                    "success": False,
                    "status": "confirmation_required",
                    "message": f"Ask admin to confirm changing bot push name to '{name}', then call with confirmed=True.",
                }
            try:
                r = requests.put(f"{self._base_url()}bot/profile-name", json={"name": name}, timeout=60)
                r.raise_for_status()
                return r.json()
            except Exception as e:
                return {"success": False, "message": f"update bot profile failed: {e}"}

        return StructuredTool.from_function(
            func=_profile,
            name="update_bot_profile",
            description="Update the bot's WhatsApp push name (max 25 chars). Admin-only and requires confirmation.",
            args_schema=UpdateBotProfileInput,
        )
