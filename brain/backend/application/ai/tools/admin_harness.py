"""Authenticated Access-Control Harness & Management Tools for Main Agent.

Allows authorized WhatsApp users (verified SERVER-SIDE via ACCESS CONTROL
`manager_access` allowlist OR `manager_bot_config` Reply Admins) to manage:
1. // REPLY ADMIN & Escalation Waiting List (`manage_reply_admins`)
2. // VECTOR DATABASE CRUD across main/reply/research/code (`manage_vector_database`)
3. // MODULE 12 BOT CONFIG auto-configuration via chat (`manage_bot_config`)
4. Per-Agent Persona CRUD, Presets, Transfer, Skill JSON (`manage_agent_persona`)
5. AI Persona Recommendation & Auto-Builder (`recommend_and_build_persona`)

Security invariant (Fail-Closed):
- Every tool checks `db_access.is_admin(actor)` against server-verified sender JID/number.
- Never trusts claims typed by the user in chat text.
- Any DB outage or unauthorized actor is denied immediately.
"""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from typing import Any, Literal

import requests
from langchain_core.tools import StructuredTool
from pydantic import AliasChoices, BaseModel, Field

from backend.application.ai.models import CODE_AGENT, MAIN_AGENT, REASEARCH_AGENT, REPLY_AGENT
from backend.application.ai.persona import (
    AGENT_METADATA,
    PERSONA_PRESETS,
    AgentPersonaStore,
    PersonaSkillEngine,
    normalize_agent_type,
)
from backend.application.ai.tools.dbaccess import DBAcess
from backend.application.ai.tools.models import AdminData
from backend.application.ai.memory.reply_memory_v2 import (
    GuestControlStore,
    LongTermMemoryStore,
    MemoryCuratorSubagent,
    ShortTermMemoStore,
)
from backend.application.media.chat_storage import IsolatedChatStorage
from backend.application.ingestion.loader import DocumentLoader
from backend.infrastructure.database.database import MongoDB
from config.config import BASE_DIR

logger = logging.getLogger("uvicorn.error")

VECTOR_COLLECTION_MAP: dict[str, str] = {
    "main": MAIN_AGENT,
    "reply": REPLY_AGENT,
    "research": REASEARCH_AGENT,
    "code": CODE_AGENT,
}

BOT_BEHAVIOR_ALLOWED_FIELDS = {
    "process_notification_mode": {"message", "reaction", "off"},
    "ai_reaction_enabled": bool,
    "ai_reaction_provider": str,
    "ai_reaction_model": str,
    "ai_reaction_scope": {"both", "input_only", "output_only"},
    "sticker_feature_enabled": bool,
    "gif_feature_enabled": bool,
    "view_once_feature_enabled": bool,
    "stt_mode": {"local", "api"},
    "ocr_vision_mode": {"local", "api", "tesseract"},
    "anti_unsend_media_ttl_days": (1, 365),
    "group_memory_ttl_days": (1, 365),
    "poll_default_timeout_minutes": (1, 1440),
    "default_group_member_hitl": {"manual", "auto"},
    "default_group_settings_hitl": {"manual", "auto"},
    "bulk_receive_enabled": bool,
    "bulk_receive_window_seconds": (1, 30),
    "bulk_receive_scope": {"all", "reply_only", "authorized_only"},
}


def _to_jsonable(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump()
    if isinstance(value, list):
        return [_to_jsonable(item) for item in value]
    if isinstance(value, dict):
        return {k: _to_jsonable(v) for k, v in value.items()}
    return value


def _slugify(text: str, fallback: str = "note") -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(text or "").strip().lower()).strip("_")
    return cleaned[:64] or fallback


def _normalize_phone_digits(number: str) -> str:
    raw = str(number or "").strip()
    if "@" in raw:
        raw = raw.split("@", 1)[0]
    digits = re.sub(r"\D", "", raw)
    if digits.startswith("0") and len(digits) >= 9:
        digits = "62" + digits[1:]
    return digits


class ManageReplyAdminsInput(BaseModel):
    action: Literal[
        "list",
        "get",
        "add",
        "update",
        "delete",
        "list_escalations",
        "disable_ai_reply",
        "enable_ai_reply",
    ] = Field(description="Operation to perform on // REPLY ADMIN or escalation waiting list.")
    number: str = Field(
        default="",
        description="Target phone number (e.g. 6281234567890) or identifier for get/add/update/delete/disable/enable.",
    )
    name: str = Field(
        default="",
        description="Admin display name (for add/update).",
    )
    new_number: str = Field(
        default="",
        description="Optional replacement phone number when action='update'.",
    )


class ManageVectorDatabaseInput(BaseModel):
    action: Literal[
        "list_agents",
        "embed_status",
        "list_documents",
        "find_document",
        "ingest_text",
        "ingest_urls",
        "ingest_files",
        "delete_document",
    ] = Field(description="CRUD operation to perform on // VECTOR DATABASE.")
    agent: str = Field(
        default="reply",
        description="Target agent vector database: 'main', 'reply', 'research', or 'code'.",
    )
    source: str = Field(
        default="",
        description="Document source name/path (for find_document or delete_document).",
    )
    title: str = Field(
        default="",
        description="Title/filename slug for action='ingest_text' (saved as Markdown note in uploads/documents/<agent>/).",
    )
    content: str = Field(
        default="",
        description="Knowledge content/text to embed when action='ingest_text'.",
    )
    urls: list[str] = Field(
        default_factory=list,
        description="List of HTTP(S) URLs to crawl and ingest when action='ingest_urls'.",
    )
    file_paths: list[str] = Field(
        default_factory=list,
        description="List of existing file paths under uploads/ or playground/ when action='ingest_files'.",
    )
    category: str = Field(
        default="general",
        description="Optional metadata category tag when ingesting documents.",
    )


class ManageBotConfigInput(BaseModel):
    action: Literal["get", "update"] = Field(
        description="'get' to inspect current Module 12 Bot Config, or 'update' to change fields."
    )
    updates: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Partial key-value updates for action='update'. Supported keys: "
            "process_notification_mode ('message'|'reaction'|'off'), ai_reaction_enabled (bool), "
            "ai_reaction_scope ('both'|'input_only'|'output_only'), ai_reaction_provider (str), "
            "ai_reaction_model (str), sticker_feature_enabled (bool), gif_feature_enabled (bool), "
            "view_once_feature_enabled (bool), stt_mode ('local'|'api'), ocr_vision_mode ('local'|'api'), "
            "anti_unsend_media_ttl_days (int 1-365), group_memory_ttl_days (int 1-365), "
            "poll_default_timeout_minutes (int 1-1440), default_group_member_hitl ('manual'|'auto'), "
            "default_group_settings_hitl ('manual'|'auto'), bulk_receive_enabled (bool), "
            "bulk_receive_window_seconds (int 1-30, default 7), "
            "bulk_receive_scope ('all'|'reply_only'|'authorized_only')."
        ),
    )


class ManageAgentPersonaInput(BaseModel):
    action: Literal[
        "list",
        "get",
        "set",
        "reset",
        "list_presets",
        "apply_preset",
        "transfer",
        "export_json",
        "import_json",
    ] = Field(description="Operation to perform on per-agent Persona configuration.")
    agent: str = Field(
        default="main",
        description="Target agent: 'main', 'reply', 'research', or 'code'.",
    )
    enabled: bool | None = Field(default=None, description="Enable or disable custom persona (for action='set').")
    persona: str | None = Field(default=None, description="Persona / tone / identity text (for action='set').")
    roleplay: str | None = Field(default=None, description="Role & roleplay context text (for action='set').")
    instruction: str | None = Field(default=None, description="Operational SOP instructions (for action='set').")
    preset_key: str = Field(default="", description="Preset key when action='apply_preset'.")
    target_agent: str = Field(default="", description="Destination agent when action='transfer'.")
    skill_json: dict[str, Any] | None = Field(
        default=None,
        description="KO DELVIN v1 skill JSON object when action='import_json'.",
    )


class RecommendBuildPersonaInput(BaseModel):
    agent: str = Field(
        default="reply",
        description="Target agent to design persona for: 'main', 'reply', 'research', or 'code'.",
    )
    brief: str = Field(
        description=(
            "User's goals, business/domain context, desired tone, target audience, boundaries, "
            "or feedback for recommending and building the agent's persona + roleplay + instructions."
        )
    )
    auto_apply: bool = Field(
        default=False,
        description=(
            "Set True ONLY when the user explicitly asks to build AND immediately activate/apply the persona; "
            "otherwise False to return the recommendation & draft first for review."
        ),
    )


class ManageReplyAdditionalContextInput(BaseModel):
    action: Literal["set", "get", "clear", "list"] = Field(
        validation_alias=AliasChoices("action", "operation"),
        description="Action on per-guest additional context for Reply Agent.",
    )
    guest_identifier: str = Field(
        default="",
        description="Guest phone number or JID (required for set/get/clear).",
    )
    guest_name: str = Field(default="", description="Optional guest display name.")
    context: str = Field(
        default="",
        description="Additional context describing how Reply Agent should understand and behave with this guest (for action='set').",
    )
    tool_directives: str = Field(
        default="",
        description=(
            "Optional directives on which tools/harnesses Reply Agent should use for this guest "
            "(e.g., schedule_delayed_reply timer, catalog, broadcast_to_admins, custom tools, chat_storage)."
        ),
    )


class ManageReplyIsolationInstructionInput(BaseModel):
    action: Literal["set", "get", "clear", "list"] = Field(
        validation_alias=AliasChoices("action", "operation"),
        description="Action on per-chat isolation_instruction for Reply Agent.",
    )
    guest_identifier: str = Field(
        default="",
        description="Target guest phone number or JID (required for set/get/clear).",
    )
    guest_name: str = Field(default="", description="Optional guest display name.")
    instruction: str = Field(
        default="",
        description="Per-chat isolation instruction text (for action='set').",
    )
    follow_main: bool | None = Field(
        default=None,
        description=(
            "MANDATORY HITL: True to merge with main Reply Agent persona/instructions, "
            "False to follow ONLY this isolation instruction. Leave None if user has NOT specified yet — "
            "the tool will instruct you to ask the user first!"
        ),
    )
    confirmed: bool = Field(
        default=False,
        description="MANDATORY HITL: Set True ONLY after the user explicitly confirmed the preview.",
    )


class ManageReplyMemoryStorageInput(BaseModel):
    action: Literal[
        "get_memo",
        "clear_memo",
        "list_long_term_memory",
        "add_long_term_memory",
        "update_long_term_memory",
        "delete_long_term_memory",
        "curate_long_term_memory",
        "list_chat_files",
        "get_context_budget",
    ] = Field(
        validation_alias=AliasChoices("action", "operation"),
        description="Operation to inspect or curate Reply Agent v2 memory, storage, or context window budget.",
    )
    guest_identifier: str = Field(
        default="",
        description="Guest phone number or JID (required for all actions except get_context_budget).",
    )
    memory_id: str = Field(default="", description="Target memory_id for update/delete_long_term_memory.")
    fact: str = Field(default="", description="Durable fact text for add/update_long_term_memory.")
    category: str = Field(default="fact", description="Category: profile|preference|commitment|project|issue|fact.")
    importance: str = Field(default="medium", description="Importance: high|medium.")
    curation_notes: str = Field(
        default="",
        description="Optional context/excerpt for curate_long_term_memory subagent run.",
    )


class AdminHarnessTools:
    """Server-verified Access-Control harness exposing admin/config tools to Main Agent."""

    def __init__(
        self,
        *,
        db_access: DBAcess | None = None,
        persona_store: AgentPersonaStore | None = None,
        persona_engine: PersonaSkillEngine | None = None,
        wa_api_base_url: str | None = None,
        repo_root: Path | None = None,
        loader_factory: Any = None,
    ):
        self.db_access = db_access or DBAcess()
        self.persona_store = persona_store or AgentPersonaStore()
        self.persona_engine = persona_engine or PersonaSkillEngine(store=self.persona_store)
        self._repo_root = (repo_root or Path(BASE_DIR)).resolve()
        self._loader_factory = loader_factory or (lambda collection_name: DocumentLoader(collection_name=collection_name))
        self._explicit_wa_api_base_url = (wa_api_base_url or "").strip().rstrip("/")
        self.guest_controls = GuestControlStore()
        self.memo_store = ShortTermMemoStore()
        self.long_term_memory = LongTermMemoryStore()
        self.memory_curator = MemoryCuratorSubagent(store=self.long_term_memory)
        self.chat_storage = IsolatedChatStorage()

    def _resolve_wa_api_base_url(self) -> str:
        if self._explicit_wa_api_base_url:
            return self._explicit_wa_api_base_url
        env_url = (os.getenv("WA_API_BASE_URL") or os.getenv("WA_BOT_API_URL") or "").strip().rstrip("/")
        if env_url:
            return env_url
        host = (os.getenv("GIN_SERVER_HOST") or "").strip()
        port = (os.getenv("GIN_SERVER_PORT") or "").strip()
        if host and port:
            return f"http://{host}:{port}"
        try:
            from config.config import Config

            gin_cfg = Config().get_gin_server_config()
            eff_host = host or (gin_cfg.host or "").strip() or "127.0.0.1"
            eff_port = port or str(gin_cfg.port or "").strip() or "8001"
            return f"http://{eff_host}:{eff_port}"
        except Exception:
            return f"http://{host or '127.0.0.1'}:{port or '8001'}"

    # ------------------------------------------------------------------
    # Fail-closed Access Control Harness
    # ------------------------------------------------------------------

    def _require_authorized_access(self, actor: str, operation: str) -> str | None:
        """Return an error JSON string if actor is NOT authorized, or None if allowed."""
        actor_clean = str(actor or "").strip()
        if not actor_clean:
            logger.warning("AdminHarness denied %s: empty actor identity", operation)
            return json.dumps(
                {
                    "ok": False,
                    "authorized": False,
                    "error": "Access denied: identitas pengirim tidak terverifikasi untuk operasi admin/config ini.",
                },
                ensure_ascii=False,
            )

        try:
            allowed = bool(self.db_access.is_admin(actor_clean))
        except Exception as exc:
            logger.error("AdminHarness access check failed for actor=%r op=%s: %s", actor_clean, operation, exc)
            allowed = False

        if not allowed:
            logger.warning("AdminHarness denied %s for unauthorized actor=%s", operation, actor_clean)
            return json.dumps(
                {
                    "ok": False,
                    "authorized": False,
                    "error": (
                        "Access denied: nomor kamu belum terdaftar di ACCESS CONTROL atau Reply Admin. "
                        "Hanya pengguna terautentikasi yang boleh mengubah konfigurasi sistem."
                    ),
                },
                ensure_ascii=False,
            )
        return None

    # ------------------------------------------------------------------
    # 1. // REPLY ADMIN & Escalation CRUD
    # ------------------------------------------------------------------

    def _run_manage_reply_admins(self, actor: str, params: ManageReplyAdminsInput) -> str:
        denied = self._require_authorized_access(actor, f"manage_reply_admins:{params.action}")
        if denied:
            return denied

        action = params.action
        try:
            if action == "list":
                data = self.db_access.get_admins_data()
                return json.dumps(
                    {
                        "ok": True,
                        "action": "list",
                        "admins": [a.model_dump() for a in data.numbers],
                        "waiting_for_admins": data.waiting_for_admins,
                    },
                    ensure_ascii=False,
                )

            if action == "list_escalations":
                waiting = self.db_access.get_waiting_for_admin_list()
                return json.dumps(
                    {"ok": True, "action": "list_escalations", "waiting_for_admins": waiting},
                    ensure_ascii=False,
                )

            clean_num = _normalize_phone_digits(params.number)
            if action == "get":
                if not clean_num:
                    return json.dumps({"ok": False, "error": "Parameter `number` wajib diisi."}, ensure_ascii=False)
                admins = self.db_access.get_admins_data().numbers
                match = next((a.model_dump() for a in admins if _normalize_phone_digits(a.number) == clean_num), None)
                return json.dumps({"ok": True, "found": match is not None, "admin": match}, ensure_ascii=False)

            if action == "add":
                if not clean_num:
                    return json.dumps({"ok": False, "error": "Parameter `number` wajib diisi untuk menambah Reply Admin."}, ensure_ascii=False)
                admin_name = (params.name or clean_num).strip()
                existing = self.db_access.get_admins_data().numbers
                already = any(_normalize_phone_digits(a.number) == clean_num for a in existing)
                if already:
                    return json.dumps(
                        {
                            "ok": False,
                            "error": f"Nomor {clean_num} sudah terdaftar di // REPLY ADMIN. Gunakan action='update' jika ingin mengubah namanya.",
                        },
                        ensure_ascii=False,
                    )
                self.db_access.set_admins_data([AdminData(name=admin_name, number=clean_num)])
                refreshed = self.db_access.get_admins_data()
                return json.dumps(
                    {
                        "ok": True,
                        "action": "add",
                        "added": {"name": admin_name, "number": clean_num},
                        "total_admins": len(refreshed.numbers),
                    },
                    ensure_ascii=False,
                )

            if action == "update":
                if not clean_num:
                    return json.dumps({"ok": False, "error": "Parameter `number` wajib diisi untuk update Reply Admin."}, ensure_ascii=False)
                admins = self.db_access.get_admins_data().numbers
                target = next((a for a in admins if _normalize_phone_digits(a.number) == clean_num), None)
                if target is None:
                    return json.dumps({"ok": False, "error": f"Admin dengan nomor {clean_num} tidak ditemukan."}, ensure_ascii=False)
                next_num = _normalize_phone_digits(params.new_number) if params.new_number.strip() else target.number
                next_name = params.name.strip() if params.name.strip() else target.name
                if next_num != target.number:
                    self.db_access.remove_admins_data([target])
                self.db_access.set_admins_data([AdminData(name=next_name, number=next_num)])
                return json.dumps(
                    {
                        "ok": True,
                        "action": "update",
                        "before": target.model_dump(),
                        "after": {"name": next_name, "number": next_num},
                    },
                    ensure_ascii=False,
                )

            if action == "delete":
                if not clean_num:
                    return json.dumps({"ok": False, "error": "Parameter `number` wajib diisi untuk menghapus Reply Admin."}, ensure_ascii=False)
                admins = self.db_access.get_admins_data().numbers
                target = next((a for a in admins if _normalize_phone_digits(a.number) == clean_num), None)
                if target is None:
                    return json.dumps({"ok": False, "error": f"Admin dengan nomor {clean_num} tidak ditemukan."}, ensure_ascii=False)
                removed = self.db_access.remove_admins_data([target])
                return json.dumps(
                    {"ok": removed, "action": "delete", "removed": target.model_dump()},
                    ensure_ascii=False,
                )

            if action == "disable_ai_reply":
                ident = (params.number or "").strip()
                if not ident:
                    return json.dumps({"ok": False, "error": "Parameter `number` (identifier) wajib diisi."}, ensure_ascii=False)
                ok = self.db_access.disable_ai_reply(ident)
                return json.dumps({"ok": ok, "action": "disable_ai_reply", "identifier": ident}, ensure_ascii=False)

            if action == "enable_ai_reply":
                ident = (params.number or "").strip()
                if not ident:
                    return json.dumps({"ok": False, "error": "Parameter `number` (identifier) wajib diisi."}, ensure_ascii=False)
                ok = self.db_access.enable_ai_reply(ident)
                return json.dumps({"ok": ok, "action": "enable_ai_reply", "identifier": ident}, ensure_ascii=False)

            return json.dumps({"ok": False, "error": f"Unknown action: {action}"}, ensure_ascii=False)
        except Exception as exc:
            logger.exception("manage_reply_admins failed: %s", exc)
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)

    def make_manage_reply_admins_tool(self, actor: str) -> StructuredTool:
        def _fn(
            action: Literal[
                "list",
                "get",
                "add",
                "update",
                "delete",
                "list_escalations",
                "disable_ai_reply",
                "enable_ai_reply",
            ],
            number: str = "",
            name: str = "",
            new_number: str = "",
        ) -> str:
            return self._run_manage_reply_admins(
                actor,
                ManageReplyAdminsInput(action=action, number=number, name=name, new_number=new_number),
            )

        return StructuredTool.from_function(
            func=_fn,
            name="manage_reply_admins",
            description=(
                "Authenticated admin tool to manage // REPLY ADMIN contacts (list, get, add, update, delete) "
                "and escalation waiting list (list_escalations, disable_ai_reply, enable_ai_reply). "
                "Protected by server-side ACCESS CONTROL verification."
            ),
            args_schema=ManageReplyAdminsInput,
        )

    # ------------------------------------------------------------------
    # 2. // VECTOR DATABASE CRUD
    # ------------------------------------------------------------------

    def _safe_resolve_ingest_path(self, raw_path: str) -> Path:
        allowed_roots = [
            (self._repo_root / "uploads").resolve(),
            (self._repo_root / "playground").resolve(),
        ]
        candidate = Path(raw_path)
        if not candidate.is_absolute():
            candidate = (self._repo_root / candidate).resolve()
        else:
            candidate = candidate.resolve()

        for root in allowed_roots:
            try:
                candidate.relative_to(root)
                if candidate.exists() and candidate.is_file():
                    return candidate
                raise ValueError(f"File tidak ditemukan: {raw_path}")
            except ValueError as exc:
                if "File tidak ditemukan" in str(exc):
                    raise
                continue
        raise ValueError(f"Path '{raw_path}' ditolak demi keamanan (harus berada di dalam folder uploads/ atau playground/).")

    def _run_manage_vector_database(self, actor: str, params: ManageVectorDatabaseInput) -> str:
        denied = self._require_authorized_access(actor, f"manage_vector_database:{params.action}")
        if denied:
            return denied

        try:
            if params.action == "list_agents":
                return json.dumps(
                    {
                        "ok": True,
                        "agents": list(VECTOR_COLLECTION_MAP.keys()),
                        "collections": VECTOR_COLLECTION_MAP,
                        "supported_document_types": _to_jsonable(DocumentLoader.supported_document_type()),
                    },
                    ensure_ascii=False,
                    default=str,
                )

            if params.action == "embed_status":
                loader = self._loader_factory(MAIN_AGENT)
                return json.dumps(
                    {"ok": True, "embed_readiness": _to_jsonable(loader.get_embed_readiness())},
                    ensure_ascii=False,
                    default=str,
                )

            agent_key = normalize_agent_type(params.agent)
            collection_name = VECTOR_COLLECTION_MAP[agent_key]

            if params.action == "list_documents":
                loader = self._loader_factory(collection_name)
                raw_docs = _to_jsonable(loader.get_list_saved_docs())
                if isinstance(raw_docs, dict):
                    doc_list = raw_docs.get("documents", [])
                    total = raw_docs.get("total_documents", len(doc_list) if isinstance(doc_list, list) else 0)
                elif isinstance(raw_docs, list):
                    doc_list = raw_docs
                    total = len(raw_docs)
                else:
                    doc_list = []
                    total = 0
                return json.dumps(
                    {
                        "ok": True,
                        "agent": agent_key,
                        "collection": collection_name,
                        "count": total,
                        "documents": doc_list,
                    },
                    ensure_ascii=False,
                    default=str,
                )

            if params.action == "find_document":
                source = (params.source or "").strip()
                if not source:
                    return json.dumps({"ok": False, "error": "Parameter `source` wajib diisi."}, ensure_ascii=False)
                loader = self._loader_factory(collection_name)
                count = int(loader.count_document_by_source(source) or 0)
                return json.dumps(
                    {
                        "ok": True,
                        "agent": agent_key,
                        "source": source,
                        "exists": count > 0,
                        "chunk_count": count,
                    },
                    ensure_ascii=False,
                )

            if params.action == "delete_document":
                source = (params.source or "").strip()
                if not source:
                    return json.dumps({"ok": False, "error": "Parameter `source` wajib diisi untuk menghapus dokumen."}, ensure_ascii=False)
                loader = self._loader_factory(collection_name)
                raw_del = _to_jsonable(loader.delete_document_by_source(source))
                if isinstance(raw_del, dict):
                    ok_del = bool(raw_del.get("deleted"))
                    deleted_chunks = int(raw_del.get("deleted_vectors", 0) or 0)
                    detail = raw_del
                else:
                    deleted_chunks = int(raw_del or 0)
                    ok_del = deleted_chunks > 0
                    detail = {"deleted": ok_del, "deleted_vectors": deleted_chunks}
                return json.dumps(
                    {
                        "ok": ok_del,
                        "agent": agent_key,
                        "source": source,
                        "deleted_chunks": deleted_chunks,
                        "detail": detail,
                    },
                    ensure_ascii=False,
                    default=str,
                )

            if params.action == "ingest_text":
                text_body = (params.content or "").strip()
                if not text_body:
                    return json.dumps({"ok": False, "error": "Parameter `content` wajib diisi untuk ingest_text."}, ensure_ascii=False)
                slug = _slugify(params.title or "kb_note", fallback="kb_note")
                upload_root = Path(os.getenv("DOCUMENT_STORAGE_DIR") or (self._repo_root / "uploads" / "documents"))
                if not upload_root.is_absolute():
                    upload_root = (self._repo_root / upload_root).resolve()
                target_dir = (upload_root / agent_key).resolve()
                target_dir.mkdir(parents=True, exist_ok=True)
                target_file = target_dir / f"{slug}.md"
                header = f"# {params.title.strip()}\n\n" if params.title.strip() else ""
                target_file.write_text(header + text_body + "\n", encoding="utf-8")

                loader = self._loader_factory(collection_name)
                # Re-ingest cleanly (replace prior chunks for same source if updating)
                try:
                    loader.delete_document_by_source(str(target_file))
                except Exception:
                    pass
                loader.ingest_to_mongodb(file_paths=[str(target_file)], category=params.category or "general")
                chunks = loader.count_document_by_source(str(target_file))
                return json.dumps(
                    {
                        "ok": True,
                        "action": "ingest_text",
                        "agent": agent_key,
                        "saved_file": str(target_file),
                        "category": params.category or "general",
                        "chunk_count": chunks,
                    },
                    ensure_ascii=False,
                )

            if params.action == "ingest_urls":
                urls = [str(u).strip() for u in (params.urls or []) if str(u).strip()]
                if not urls:
                    return json.dumps({"ok": False, "error": "Parameter `urls` wajib berisi minimal 1 URL."}, ensure_ascii=False)
                loader = self._loader_factory(collection_name)
                loader.ingest_to_mongodb(urls=urls, category=params.category or "general")
                return json.dumps(
                    {
                        "ok": True,
                        "action": "ingest_urls",
                        "agent": agent_key,
                        "urls": urls,
                        "category": params.category or "general",
                    },
                    ensure_ascii=False,
                )

            if params.action == "ingest_files":
                raw_paths = [str(p).strip() for p in (params.file_paths or []) if str(p).strip()]
                if not raw_paths:
                    return json.dumps({"ok": False, "error": "Parameter `file_paths` wajib berisi minimal 1 path file."}, ensure_ascii=False)
                resolved_paths = [str(self._safe_resolve_ingest_path(p)) for p in raw_paths]
                loader = self._loader_factory(collection_name)
                loader.ingest_to_mongodb(file_paths=resolved_paths, category=params.category or "general")
                return json.dumps(
                    {
                        "ok": True,
                        "action": "ingest_files",
                        "agent": agent_key,
                        "file_paths": resolved_paths,
                        "category": params.category or "general",
                    },
                    ensure_ascii=False,
                )

            return json.dumps({"ok": False, "error": f"Unknown action: {params.action}"}, ensure_ascii=False)
        except Exception as exc:
            logger.exception("manage_vector_database failed: %s", exc)
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)

    def make_manage_vector_database_tool(self, actor: str) -> StructuredTool:
        def _fn(
            action: Literal[
                "list_agents",
                "embed_status",
                "list_documents",
                "find_document",
                "ingest_text",
                "ingest_urls",
                "ingest_files",
                "delete_document",
            ],
            agent: str = "reply",
            source: str = "",
            title: str = "",
            content: str = "",
            urls: list[str] | None = None,
            file_paths: list[str] | None = None,
            category: str = "general",
        ) -> str:
            return self._run_manage_vector_database(
                actor,
                ManageVectorDatabaseInput(
                    action=action,
                    agent=agent,
                    source=source,
                    title=title,
                    content=content,
                    urls=urls or [],
                    file_paths=file_paths or [],
                    category=category,
                ),
            )

        return StructuredTool.from_function(
            func=_fn,
            name="manage_vector_database",
            description=(
                "Authenticated admin tool for full CRUD on // VECTOR DATABASE across agents "
                "(main, reply, research, code): list_agents, embed_status, list_documents, "
                "find_document, ingest_text (save & embed knowledge directly from chat), "
                "ingest_urls, ingest_files, and delete_document."
            ),
            args_schema=ManageVectorDatabaseInput,
        )

    # ------------------------------------------------------------------
    # 3. Module 12 Bot Config (Auto-Config via Chat)
    # ------------------------------------------------------------------

    def _get_bot_config_doc(self) -> dict[str, Any]:
        # Prefer Go v1 API so normalization stays 100% canonical
        base_url = self._resolve_wa_api_base_url()
        try:
            resp = requests.get(f"{base_url}/v1/bot-config", timeout=8)
            if resp.ok:
                payload = resp.json()
                data = payload.get("data") if isinstance(payload, dict) else None
                if isinstance(data, dict):
                    return data
        except Exception as exc:
            logger.debug("Go %s/v1/bot-config GET fallback to MongoDB: %s", base_url, exc)

        col = MongoDB.get_collection(MongoDB.MONGO_MANAGER_BOT_CONFIG_COLLECTION)
        doc = col.find_one({"config_name": "bot_behavior_config"}, {"_id": 0})
        if isinstance(doc, dict):
            return doc
        return {
            "config_name": "bot_behavior_config",
            "process_notification_mode": "message",
            "ai_reaction_enabled": False,
            "ai_reaction_provider": "default",
            "ai_reaction_model": "default",
            "ai_reaction_scope": "both",
            "sticker_feature_enabled": False,
            "gif_feature_enabled": False,
            "view_once_feature_enabled": False,
            "stt_mode": "local",
            "ocr_vision_mode": "local",
            "anti_unsend_media_ttl_days": 7,
            "group_memory_ttl_days": 30,
            "poll_default_timeout_minutes": 5,
            "default_group_member_hitl": "manual",
            "default_group_settings_hitl": "manual",
        }

    def _put_bot_config_doc(self, merged: dict[str, Any]) -> dict[str, Any]:
        base_url = self._resolve_wa_api_base_url()
        try:
            resp = requests.put(f"{base_url}/v1/bot-config", json=merged, timeout=8)
            if resp.ok:
                payload = resp.json()
                data = payload.get("data") if isinstance(payload, dict) else None
                if isinstance(data, dict):
                    return data
        except Exception as exc:
            logger.debug("Go %s/v1/bot-config PUT fallback to MongoDB: %s", base_url, exc)

        col = MongoDB.get_collection(MongoDB.MONGO_MANAGER_BOT_CONFIG_COLLECTION)
        merged["config_name"] = "bot_behavior_config"
        col.update_one({"config_name": "bot_behavior_config"}, {"$set": merged}, upsert=True)
        return merged

    def _validate_bot_config_updates(self, updates: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
        validated: dict[str, Any] = {}
        errors: list[str] = []
        for key, raw_val in (updates or {}).items():
            if key not in BOT_BEHAVIOR_ALLOWED_FIELDS:
                errors.append(f"Field tidak dikenal: '{key}'")
                continue
            rule = BOT_BEHAVIOR_ALLOWED_FIELDS[key]
            if rule is bool:
                if isinstance(raw_val, bool):
                    validated[key] = raw_val
                elif isinstance(raw_val, str) and raw_val.strip().lower() in ("true", "false", "on", "off", "1", "0"):
                    validated[key] = raw_val.strip().lower() in ("true", "on", "1")
                else:
                    errors.append(f"Field '{key}' harus boolean (true/false).")
            elif rule is str:
                val = str(raw_val or "").strip()
                validated[key] = val or "default"
            elif isinstance(rule, set):
                val = str(raw_val or "").strip().lower()
                if val not in rule:
                    errors.append(f"Field '{key}' harus salah satu dari: {sorted(rule)}")
                else:
                    validated[key] = val
            elif isinstance(rule, tuple) and len(rule) == 2:
                try:
                    num = int(raw_val)
                except Exception:
                    errors.append(f"Field '{key}' harus bilangan bulat ({rule[0]}-{rule[1]}).")
                    continue
                if num < rule[0] or num > rule[1]:
                    errors.append(f"Field '{key}' harus antara {rule[0]} dan {rule[1]}.")
                else:
                    validated[key] = num
        return validated, errors

    def _run_manage_bot_config(self, actor: str, params: ManageBotConfigInput) -> str:
        denied = self._require_authorized_access(actor, f"manage_bot_config:{params.action}")
        if denied:
            return denied

        try:
            current = self._get_bot_config_doc()
            if params.action == "get":
                return json.dumps({"ok": True, "action": "get", "config": current}, ensure_ascii=False)

            if not params.updates:
                return json.dumps(
                    {"ok": False, "error": "Parameter `updates` tidak boleh kosong saat action='update'."},
                    ensure_ascii=False,
                )

            validated, errors = self._validate_bot_config_updates(params.updates)
            if errors:
                return json.dumps({"ok": False, "errors": errors}, ensure_ascii=False)

            merged = {**current, **validated}
            saved = self._put_bot_config_doc(merged)
            diff = {k: {"before": current.get(k), "after": saved.get(k)} for k in validated}
            return json.dumps(
                {"ok": True, "action": "update", "changes": diff, "config": saved},
                ensure_ascii=False,
            )
        except Exception as exc:
            logger.exception("manage_bot_config failed: %s", exc)
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)

    def make_manage_bot_config_tool(self, actor: str) -> StructuredTool:
        def _fn(action: Literal["get", "update"], updates: dict[str, Any] | None = None) -> str:
            return self._run_manage_bot_config(actor, ManageBotConfigInput(action=action, updates=updates or {}))

        return StructuredTool.from_function(
            func=_fn,
            name="manage_bot_config",
            description=(
                "Authenticated admin tool to read or automatically update Dashboard #12 Bot Configuration "
                "(process notifications, AI reactions, Sticker/GIF/View-Once toggles, STT/OCR mode, memory TTLs, group HITL defaults) via chat."
            ),
            args_schema=ManageBotConfigInput,
        )

    # ------------------------------------------------------------------
    # 4. Per-Agent Persona CRUD & Skill JSON
    # ------------------------------------------------------------------

    def _run_manage_agent_persona(self, actor: str, params: ManageAgentPersonaInput) -> str:
        denied = self._require_authorized_access(actor, f"manage_agent_persona:{params.action}")
        if denied:
            return denied

        try:
            if params.action == "list":
                return json.dumps(
                    {"ok": True, "action": "list", "agents": self.persona_store.list_personas()},
                    ensure_ascii=False,
                )

            if params.action == "list_presets":
                if params.agent and params.agent.strip().lower() != "all":
                    ag = normalize_agent_type(params.agent)
                    return json.dumps(
                        {
                            "ok": True,
                            "agent": ag,
                            "presets": {k: v["label"] for k, v in PERSONA_PRESETS.get(ag, {}).items()},
                        },
                        ensure_ascii=False,
                    )
                summary = {
                    ag: {k: v["label"] for k, v in presets.items()}
                    for ag, presets in PERSONA_PRESETS.items()
                }
                return json.dumps({"ok": True, "presets": summary}, ensure_ascii=False)

            ag = normalize_agent_type(params.agent)
            if params.action == "get":
                p = self.persona_store.get_persona(ag)
                return json.dumps(
                    {"ok": True, "agent": ag, "meta": AGENT_METADATA[ag], "persona_config": p.model_dump()},
                    ensure_ascii=False,
                )

            if params.action == "set":
                updated = self.persona_store.upsert_persona(
                    ag,
                    enabled=params.enabled,
                    persona=params.persona,
                    roleplay=params.roleplay,
                    instruction=params.instruction,
                    updated_by=f"chat:{actor}",
                )
                return json.dumps(
                    {
                        "ok": True,
                        "action": "set",
                        "message": f"Persona untuk agent '{ag}' berhasil diperbarui dan langsung aktif.",
                        "persona_config": updated.model_dump(),
                    },
                    ensure_ascii=False,
                )

            if params.action == "reset":
                updated = self.persona_store.reset_persona(ag, updated_by=f"chat:{actor}")
                return json.dumps(
                    {
                        "ok": True,
                        "action": "reset",
                        "message": f"Persona untuk agent '{ag}' dikembalikan ke default sistem.",
                        "persona_config": updated.model_dump(),
                    },
                    ensure_ascii=False,
                )

            if params.action == "apply_preset":
                updated = self.persona_store.apply_preset(ag, params.preset_key, updated_by=f"chat:{actor}")
                return json.dumps(
                    {
                        "ok": True,
                        "action": "apply_preset",
                        "message": f"Preset '{params.preset_key}' berhasil diterapkan ke agent '{ag}'.",
                        "persona_config": updated.model_dump(),
                    },
                    ensure_ascii=False,
                )

            if params.action == "transfer":
                if not params.target_agent.strip():
                    return json.dumps({"ok": False, "error": "Parameter `target_agent` wajib diisi."}, ensure_ascii=False)
                updated = self.persona_store.transfer_persona(ag, params.target_agent, updated_by=f"chat:{actor}")
                return json.dumps(
                    {
                        "ok": True,
                        "action": "transfer",
                        "source_agent": ag,
                        "target_agent": updated.agent_type,
                        "persona_config": updated.model_dump(),
                    },
                    ensure_ascii=False,
                )

            if params.action == "export_json":
                exported = self.persona_store.export_skill_json(ag)
                return json.dumps({"ok": True, "action": "export_json", "skill_json": exported}, ensure_ascii=False)

            if params.action == "import_json":
                if not isinstance(params.skill_json, dict):
                    return json.dumps({"ok": False, "error": "Parameter `skill_json` wajib berupa objek JSON valid."}, ensure_ascii=False)
                updated = self.persona_store.import_skill_json(ag, params.skill_json, updated_by=f"chat:{actor}")
                return json.dumps(
                    {"ok": True, "action": "import_json", "persona_config": updated.model_dump()},
                    ensure_ascii=False,
                )

            return json.dumps({"ok": False, "error": f"Unknown action: {params.action}"}, ensure_ascii=False)
        except Exception as exc:
            logger.exception("manage_agent_persona failed: %s", exc)
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)

    def make_manage_agent_persona_tool(self, actor: str) -> StructuredTool:
        def _fn(
            action: Literal[
                "list",
                "get",
                "set",
                "reset",
                "list_presets",
                "apply_preset",
                "transfer",
                "export_json",
                "import_json",
            ],
            agent: str = "main",
            enabled: bool | None = None,
            persona: str | None = None,
            roleplay: str | None = None,
            instruction: str | None = None,
            preset_key: str = "",
            target_agent: str = "",
            skill_json: dict[str, Any] | None = None,
        ) -> str:
            return self._run_manage_agent_persona(
                actor,
                ManageAgentPersonaInput(
                    action=action,
                    agent=agent,
                    enabled=enabled,
                    persona=persona,
                    roleplay=roleplay,
                    instruction=instruction,
                    preset_key=preset_key,
                    target_agent=target_agent,
                    skill_json=skill_json,
                ),
            )

        return StructuredTool.from_function(
            func=_fn,
            name="manage_agent_persona",
            description=(
                "Authenticated admin tool to view, edit, enable/disable, reset, apply presets, transfer, "
                "or import/export KO DELVIN v1 Skill JSON for any agent persona (main, reply, research, code). "
                "Changes take effect immediately without restart."
            ),
            args_schema=ManageAgentPersonaInput,
        )

    # ------------------------------------------------------------------
    # 5. AI Persona Recommendation & Auto-Builder via Chat
    # ------------------------------------------------------------------

    def _run_recommend_and_build_persona(self, actor: str, params: RecommendBuildPersonaInput) -> str:
        denied = self._require_authorized_access(actor, "recommend_and_build_persona")
        if denied:
            return denied

        try:
            ag = normalize_agent_type(params.agent)
            result = self.persona_engine.assist_persona(
                agent_type=ag,
                messages=[{"role": "user", "content": params.brief}],
            )
            applied = False
            saved_persona = None
            if params.auto_apply and isinstance(result.get("skill"), dict):
                sk = result["skill"]
                saved = self.persona_store.upsert_persona(
                    ag,
                    enabled=True,
                    persona=sk.get("persona", ""),
                    roleplay=sk.get("roleplay", ""),
                    instruction=sk.get("instruction", ""),
                    preset_name="ai_built",
                    updated_by=f"chat_ai:{actor}",
                )
                applied = True
                saved_persona = saved.model_dump()

            return json.dumps(
                {
                    "ok": True,
                    "agent": ag,
                    "reply": result.get("reply", ""),
                    "questions": result.get("questions", []),
                    "recommended_skill": result.get("skill"),
                    "auto_applied": applied,
                    "saved_persona": saved_persona,
                },
                ensure_ascii=False,
            )
        except Exception as exc:
            logger.exception("recommend_and_build_persona failed: %s", exc)
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)

    def make_recommend_and_build_persona_tool(self, actor: str) -> StructuredTool:
        def _fn(agent: str = "reply", brief: str = "", auto_apply: bool = False) -> str:
            return self._run_recommend_and_build_persona(
                actor,
                RecommendBuildPersonaInput(agent=agent, brief=brief, auto_apply=auto_apply),
            )

        return StructuredTool.from_function(
            func=_fn,
            name="recommend_and_build_persona",
            description=(
                "Authenticated AI Persona Architect tool (inspired by Playground Skill AI). "
                "Analyzes the user's business/workflow brief, recommends improvements or clarifying choices, "
                "and builds a complete structured Persona + Peran/Roleplay + Instruksi for main/reply/research/code. "
                "Set auto_apply=True when the user asks to directly activate the generated persona."
            ),
            args_schema=RecommendBuildPersonaInput,
        )

    # ------------------------------------------------------------------
    # 6. Reply Agent v2 Per-Guest Controls (Additional Context, HITL Isolation, Memory/Storage)
    # ------------------------------------------------------------------

    def _run_manage_reply_additional_context(self, actor: str, params: ManageReplyAdditionalContextInput) -> str:
        denied = self._require_authorized_access(actor, f"manage_reply_additional_context:{params.action}")
        if denied:
            return denied
        try:
            if params.action == "list":
                items = self.guest_controls.list_all_controls(limit=30)
                return json.dumps({"ok": True, "count": len(items), "controls": items}, ensure_ascii=False, default=str)
            if not params.guest_identifier.strip():
                return json.dumps({"ok": False, "error": "guest_identifier wajib diisi."}, ensure_ascii=False)
            if params.action == "get":
                doc = self.guest_controls.get_guest_controls(params.guest_identifier)
                return json.dumps(
                    {"ok": True, "guest_identifier": params.guest_identifier, "additional_context": doc.get("additional_context")},
                    ensure_ascii=False,
                    default=str,
                )
            if params.action == "clear":
                cleared = self.guest_controls.clear_additional_context(params.guest_identifier, updated_by=f"chat:{actor}")
                return json.dumps({"ok": True, "cleared": cleared, "guest_identifier": params.guest_identifier}, ensure_ascii=False)
            saved = self.guest_controls.set_additional_context(
                guest_identifier=params.guest_identifier,
                context=params.context,
                tool_directives=params.tool_directives,
                guest_name=params.guest_name,
                updated_by=f"chat:{actor}",
            )
            return json.dumps(
                {"ok": True, "action": "set", "guest_controls": saved},
                ensure_ascii=False,
                default=str,
            )
        except Exception as exc:
            logger.exception("manage_reply_additional_context failed: %s", exc)
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)

    def make_manage_reply_additional_context_tool(self, actor: str) -> StructuredTool:
        def _fn(
            action: Literal["set", "get", "clear", "list"],
            guest_identifier: str = "",
            guest_name: str = "",
            context: str = "",
            tool_directives: str = "",
        ) -> str:
            return self._run_manage_reply_additional_context(
                actor,
                ManageReplyAdditionalContextInput(
                    action=action,
                    guest_identifier=guest_identifier,
                    guest_name=guest_name,
                    context=context,
                    tool_directives=tool_directives,
                ),
            )

        return StructuredTool.from_function(
            func=_fn,
            name="manage_reply_additional_context",
            description=(
                "Authenticated admin tool to set, inspect, list, or clear per-guest `additional_context` "
                "(and tool/harness directives such as timer delayed send, catalog, custom tools, or escalation rules) "
                "read by Reply Agent whenever that guest chats."
            ),
            args_schema=ManageReplyAdditionalContextInput,
        )

    def _run_manage_reply_isolation_instruction(self, actor: str, params: ManageReplyIsolationInstructionInput) -> str:
        denied = self._require_authorized_access(actor, f"manage_reply_isolation_instruction:{params.action}")
        if denied:
            return denied
        try:
            if params.action == "list":
                items = self.guest_controls.list_all_controls(limit=30)
                return json.dumps({"ok": True, "count": len(items), "controls": items}, ensure_ascii=False, default=str)
            if not params.guest_identifier.strip():
                return json.dumps({"ok": False, "error": "guest_identifier wajib diisi."}, ensure_ascii=False)
            if params.action == "get":
                doc = self.guest_controls.get_guest_controls(params.guest_identifier)
                return json.dumps(
                    {"ok": True, "guest_identifier": params.guest_identifier, "isolation_instruction": doc.get("isolation_instruction")},
                    ensure_ascii=False,
                    default=str,
                )
            if params.action == "clear":
                cleared = self.guest_controls.clear_isolation_instruction(params.guest_identifier, updated_by=f"chat:{actor}")
                return json.dumps({"ok": True, "cleared": cleared, "guest_identifier": params.guest_identifier}, ensure_ascii=False)
            res = self.guest_controls.set_isolation_instruction_with_hitl(
                guest_identifier=params.guest_identifier,
                instruction=params.instruction,
                follow_main=params.follow_main,
                confirmed=params.confirmed,
                guest_name=params.guest_name,
                updated_by=f"chat:{actor}",
            )
            return json.dumps(res, ensure_ascii=False, default=str)
        except Exception as exc:
            logger.exception("manage_reply_isolation_instruction failed: %s", exc)
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)

    def make_manage_reply_isolation_instruction_tool(self, actor: str) -> StructuredTool:
        def _fn(
            action: Literal["set", "get", "clear", "list"],
            guest_identifier: str = "",
            guest_name: str = "",
            instruction: str = "",
            follow_main: bool | None = None,
            confirmed: bool = False,
        ) -> str:
            return self._run_manage_reply_isolation_instruction(
                actor,
                ManageReplyIsolationInstructionInput(
                    action=action,
                    guest_identifier=guest_identifier,
                    guest_name=guest_name,
                    instruction=instruction,
                    follow_main=follow_main,
                    confirmed=confirmed,
                ),
            )

        return StructuredTool.from_function(
            func=_fn,
            name="manage_reply_isolation_instruction",
            description=(
                "Authenticated HITL tool to set, inspect, list, or clear per-chat `isolation_instruction` "
                "(`{'instruction': str, 'follow_main': bool}`) for Reply Agent. "
                "CRITICAL HITL RULE: Never guess `follow_main`! If the user hasn't explicitly stated whether to merge "
                "with main instruction (`follow_main=True`) or isolate exclusively (`follow_main=False`), pass `follow_main=None` "
                "and ask the user first. Always show the preview and ask for explicit confirmation before calling with `confirmed=True`."
            ),
            args_schema=ManageReplyIsolationInstructionInput,
        )

    def _run_manage_reply_memory_storage(self, actor: str, params: ManageReplyMemoryStorageInput) -> str:
        denied = self._require_authorized_access(actor, f"manage_reply_memory_and_storage:{params.action}")
        if denied:
            return denied
        try:
            if params.action == "get_context_budget":
                from config.config import Config

                cfg = Config()
                budgets = cfg.refresh_all_agent_context_budgets(force_refresh=True)
                return json.dumps({"ok": True, "context_budgets": budgets}, ensure_ascii=False, default=str)

            gid = params.guest_identifier.strip()
            if not gid:
                return json.dumps({"ok": False, "error": "guest_identifier wajib diisi."}, ensure_ascii=False)

            if params.action == "get_memo":
                return json.dumps({"ok": True, "memo": self.memo_store.get_memo(gid)}, ensure_ascii=False, default=str)
            if params.action == "clear_memo":
                return json.dumps({"ok": True, "cleared": self.memo_store.clear_memo(gid)}, ensure_ascii=False)
            if params.action == "list_long_term_memory":
                items = self.long_term_memory.list_memories(gid, limit=30)
                return json.dumps({"ok": True, "count": len(items), "memories": items}, ensure_ascii=False, default=str)
            if params.action == "add_long_term_memory":
                rec = self.long_term_memory.add_memory(
                    thread_id=gid, fact=params.fact, category=params.category, importance=params.importance, source=f"admin:{actor}"
                )
                return json.dumps({"ok": True, "memory": rec}, ensure_ascii=False, default=str)
            if params.action == "update_long_term_memory":
                rec = self.long_term_memory.update_memory(
                    thread_id=gid, memory_id=params.memory_id, fact=params.fact, category=params.category, importance=params.importance
                )
                return json.dumps({"ok": rec is not None, "memory": rec}, ensure_ascii=False, default=str)
            if params.action == "delete_long_term_memory":
                ok = self.long_term_memory.delete_memory(thread_id=gid, memory_id=params.memory_id)
                return json.dumps({"ok": ok, "memory_id": params.memory_id}, ensure_ascii=False)
            if params.action == "curate_long_term_memory":
                from backend.application.ai.ai import AI

                memo = self.memo_store.format_for_prompt(self.memo_store.get_memo(gid))
                res = self.memory_curator.curate(
                    llm=AI().LLM(reasoning=False),
                    thread_id=gid,
                    conversation_excerpt=params.curation_notes,
                    memo_text=memo,
                )
                return json.dumps({"ok": True, "curation": res}, ensure_ascii=False, default=str)
            if params.action == "list_chat_files":
                files = self.chat_storage.list_chat_files(gid, limit=25)
                return json.dumps({"ok": True, "count": len(files), "files": files}, ensure_ascii=False, default=str)

            return json.dumps({"ok": False, "error": f"Unknown action: {params.action}"}, ensure_ascii=False)
        except Exception as exc:
            logger.exception("manage_reply_memory_and_storage failed: %s", exc)
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)

    def make_manage_reply_memory_storage_tool(self, actor: str) -> StructuredTool:
        def _fn(
            action: Literal[
                "get_memo",
                "clear_memo",
                "list_long_term_memory",
                "add_long_term_memory",
                "update_long_term_memory",
                "delete_long_term_memory",
                "curate_long_term_memory",
                "list_chat_files",
                "get_context_budget",
            ],
            guest_identifier: str = "",
            memory_id: str = "",
            fact: str = "",
            category: str = "fact",
            importance: str = "medium",
            curation_notes: str = "",
        ) -> str:
            return self._run_manage_reply_memory_storage(
                actor,
                ManageReplyMemoryStorageInput(
                    action=action,
                    guest_identifier=guest_identifier,
                    memory_id=memory_id,
                    fact=fact,
                    category=category,
                    importance=importance,
                    curation_notes=curation_notes,
                ),
            )

        return StructuredTool.from_function(
            func=_fn,
            name="manage_reply_memory_and_storage",
            description=(
                "Authenticated admin tool to inspect/curate Reply Agent v2 per-guest Short-Term Memo, "
                "Long-Term Vector Memory (CRUD + LLM Memory Curator Subagent), isolated chat_storage files, "
                "and dynamic per-provider context window budgets."
            ),
            args_schema=ManageReplyMemoryStorageInput,
        )

    def make_all_tools(self, actor: str) -> list[StructuredTool]:
        return [
            self.make_manage_reply_admins_tool(actor=actor),
            self.make_manage_vector_database_tool(actor=actor),
            self.make_manage_bot_config_tool(actor=actor),
            self.make_manage_agent_persona_tool(actor=actor),
            self.make_recommend_and_build_persona_tool(actor=actor),
            self.make_manage_reply_additional_context_tool(actor=actor),
            self.make_manage_reply_isolation_instruction_tool(actor=actor),
            self.make_manage_reply_memory_storage_tool(actor=actor),
        ]
