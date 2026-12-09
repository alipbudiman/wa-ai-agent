"""Peer-to-Peer Proactive Relay, Passive Context & Dynamic Reply-Data Workflow Harness.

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
3. Dynamic Reply-Data Workflow Harness (``workflow`` attached to a relay session):
   When an authorized requester gives a goal-driven instruction involving a peer
   (e.g. "tanya ke Riffat main futsal jam berapa, kalau kurang jelas tanyakan
   pagi/siang/sore/malam, lalu set reminder untuk saya"), the harness:
   - Evaluates each incoming peer reply with exact WIB temporal context
     (automatically resolving contextual times like "jam 5" when it's already
     13:30 WIB -> 17:00 WIB sore hari ini, while clarifying genuinely ambiguous
     answers directly with the peer).
   - Accumulates structured ``collected_data`` across multi-turn replies.
   - Once required data is complete, autonomously executes the requester's
     ``completion_instruction`` via Main Agent tools (e.g. ``create_scheduled_task``,
     ``schedule_quick_reminder``, ``group_notes_crud``, etc.) under server-side
     ACCESS CONTROL verification, then proactively reports results to requester.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

from backend.application.ai.ai import AI
from backend.application.ai.helper import minimax_helper
from backend.application.ai.tools.dbaccess import DBAcess
from backend.infrastructure.database.database import MongoDB

logger = logging.getLogger("uvicorn.error")

WIB_TZ = timezone(timedelta(hours=7))
INDONESIAN_DAYS = (
    "Senin",
    "Selasa",
    "Rabu",
    "Kamis",
    "Jumat",
    "Sabtu",
    "Minggu",
)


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


def build_wib_time_context(now_utc: datetime | None = None) -> dict[str, Any]:
    """Build structured WIB (UTC+7) temporal context for contextual time disambiguation."""
    dt_utc = now_utc or datetime.now(timezone.utc)
    if dt_utc.tzinfo is None:
        dt_utc = dt_utc.replace(tzinfo=timezone.utc)
    dt_wib = dt_utc.astimezone(WIB_TZ)
    hour = dt_wib.hour
    if 0 <= hour < 4:
        period = "dini hari"
    elif 4 <= hour < 11:
        period = "pagi"
    elif 11 <= hour < 15:
        period = "siang"
    elif 15 <= hour < 18:
        period = "sore"
    else:
        period = "malam"

    day_name = INDONESIAN_DAYS[dt_wib.weekday()]
    return {
        "iso_wib": dt_wib.isoformat(timespec="seconds"),
        "date_wib": dt_wib.strftime("%Y-%m-%d"),
        "time_wib": dt_wib.strftime("%H:%M"),
        "hour_24": hour,
        "day_name_id": day_name,
        "period_id": period,
        "human_label": f"{day_name}, {dt_wib.strftime('%Y-%m-%d %H:%M')} WIB ({period})",
    }


def _extract_json_object(raw_text: str) -> dict[str, Any] | None:
    text = minimax_helper.strip_think(str(raw_text or "")).strip()
    if not text:
        return None
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL | re.IGNORECASE)
    if fenced:
        text = fenced.group(1).strip()
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        try:
            parsed = json.loads(text[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            return None
    return None


def _content_to_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("text"):
                parts.append(str(item["text"]))
        return "\n".join(parts).strip()
    return str(content or "").strip()


class ManagePeerRelayInput(BaseModel):
    action: Literal["list", "get", "open", "close"] = Field(
        description="Action on peer-to-peer relay sessions: list active relays, get detail/turns/workflow data, open a link, or close a relay."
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


class ConfigurePeerRelayWorkflowInput(BaseModel):
    receiver: str = Field(
        description="Target recipient phone number or JID (e.g. '6281234567890' or '6281234567890@s.whatsapp.net')."
    )
    receiver_name: str = Field(
        default="",
        description="Human-friendly name of the target contact (e.g. 'Riffat').",
    )
    initial_message: str = Field(
        default="",
        description="Initial question/message being sent to the recipient.",
    )
    goal: str = Field(
        description=(
            "Canonical goal of this peer-reply workflow (e.g. 'Tanyakan ke Riffat jadwal main futsal jam berapa, "
            "pastikan waktunya jelas, lalu set jadwal reminder untuk requester')."
        )
    )
    required_fields: list[str] = Field(
        default_factory=list,
        description=(
            "List of structured data fields to collect from the recipient's reply "
            "(e.g. ['waktu_wib', 'tanggal', 'lokasi'] or ['status_konfirmasi', 'nominal'])."
        ),
    )
    clarification_policy: str = Field(
        default=(
            "Jika jawaban penerima masih ambigu atau ada data wajib yang belum lengkap "
            "(misal menyebut 'jam 7' tanpa keterangan pagi/siang/sore/malam padahal masih ambigu), "
            "tanyakan langsung ke penerima secara singkat, sopan, dan natural. "
            "Jika jawaban sudah jelas secara konteks waktu saat ini (misal sekarang siang jam 13:00 dan dijawab 'jam 5', maka artinya jam 17:00 sore hari ini), "
            "langsung simpulkan tanpa perlu bertanya ulang."
        ),
        description="Dynamic policy on when and how to ask follow-up clarifying questions to the recipient.",
    )
    completion_instruction: str = Field(
        description=(
            "Downstream action(s) to execute autonomously once required data is gathered from the recipient "
            "(e.g. 'Gunakan data waktu WIB hasil konfirmasi untuk memanggil create_scheduled_task membuat reminder bagi requester, "
            "lalu rangkum hasilnya ke requester')."
        )
    )
    auto_clarify: bool = Field(
        default=True,
        description="When True, the harness automatically sends follow-up clarifying questions to the recipient if their reply is ambiguous/incomplete.",
    )
    max_clarifications: int = Field(
        default=3,
        ge=1,
        le=5,
        description="Maximum number of automatic clarification follow-ups before escalating back to requester (1-5).",
    )
    auto_close_on_complete: bool = Field(
        default=True,
        description="Whether to mark the workflow completed and close the relay session once downstream actions finish.",
    )
    notify_requester_on_clarify: bool = Field(
        default=True,
        description="Whether to inform the requester briefly whenever the harness asks the recipient a clarifying follow-up.",
    )


WORKFLOW_EVALUATOR_SYSTEM_PROMPT = """Kamu adalah Dynamic Reply-Data Workflow Harness Evaluator untuk sistem WA AI Agent.
Tugasmu adalah menganalisis balasan terbaru dari lawan bicara (receiver/peer), mengekstrak data terstruktur yang menjadi acuan aksi lanjutan, dan memutuskan langkah selanjutnya secara dinamis.

ATURAN PENALARAN KONTEKS WAKTU (KRITIS — WAJIB DIIKUTI):
1. Selalu baca `CURRENT_LOCAL_TIME_WIB` (tanggal, hari, jam 24-jam, dan periode: dini hari/pagi/siang/sore/malam).
2. **Inferensi Kontekstual Otomatis (JANGAN bertanya hal yang sudah jelas!):**
   - Jika peer menyebut angka jam 12-jam TANPA keterangan pagi/siang/sore/malam untuk kegiatan HARI INI, cek jam saat ini:
     * Misal sekarang **siang 13:30 WIB** dan peer jawab `"jam 5"` → `05:00 pagi` sudah lewat! Secara konteks alami Bahasa Indonesia, itu PASTI **17:00 WIB (jam 5 sore hari ini)**. Langsung selesaikan (`decision="complete_and_execute"`) dengan `resolved_datetime_iso` & `resolved_time_wib="17:00 WIB"`, JANGAN tanya lagi "jam 5 pagi atau sore?".
     * Misal sekarang **siang 12:15 WIB** dan peer jawab `"jam 3"` → `03:00` sudah lewat → PASTI **15:00 WIB (sore hari ini)**.
     * Misal sekarang **sore 16:00 WIB** dan peer jawab `"jam 8"` → `08:00` sudah lewat → PASTI **20:00 WIB (malam hari ini)**.
3. **Klarifikasi Jika Benar-Benar Ambigu atau Diminta Eksplisit oleh Policy:**
   - Jika jam yang disebut MASIH ambigu (misal sekarang **pagi 06:00 WIB** dan peer jawab `"jam 7"` — bisa 07:00 pagi ini atau 19:00 malam ini; ATAU sekarang **10:30 / 11:30 WIB** dan peer jawab `"jam 7 bang"` — bisa 19:00 malam hari ini atau 07:00 besok pagi; ATAU `clarification_policy` secara spesifik meminta konfirmasi rentang waktu seperti pagi/siang/malam bila tidak disebutkan), maka pilih `decision="ask_clarification"` dan tulis `clarification_question` yang singkat, ramah, dan natural sesuai gaya chat sebelumnya (contoh: `"Siap, jam 7 pagi/siang atau jam 7 malam nih?"`).
4. **Akumulasi Jawaban Multi-Turn (Hormati Jawaban Peer):**
   - Gabungkan SEMUA turn percakapan sebelumnya + `previous_collected_data` + balasan terbaru.
   - Misal sebelumnya peer bilang `"jam 7 bang"`, lalu AI bertanya `"siang apa malam?"`, lalu peer balas `"siang"` atau `"malam"`:
     * Hormati klarifikasi eksplisit dari peer!
     * Jika peer jawab `"malam"` untuk `"jam 7"` → `19:00 WIB`.
     * Jika peer jawab `"pagi"` untuk `"jam 7"` → `07:00 WIB` (hari ini jika belum lewat, atau besok jika sudah lewat — cantumkan asumsi tanggal dengan jelas).
     * Jika peer jawab `"siang"` secara eksplisit untuk `"jam 7"` → catat sesuai maksud/jawaban eksplisit peer di `collected_data` (misal `period="siang"`, `hour_mention="jam 7 siang"`, dan resolve ke jam paling relevan/sesuai jawaban peer tanpa loop bertanya lagi kecuali peer benar-benar bercanda/membatalkan!).
5. **Fleksibel untuk Segala Jenis Data (Bukan Hanya Waktu):**
   - Jika `goal` / `required_fields` meminta data lain (lokasi, harga, konfirmasi ya/tidak, alamat, jumlah orang, dll), cek apakah semua field penting sudah terjawab. Jika baru sebagian, simpan yang sudah ada di `collected_data` dan tanyakan HANYA yang masih kurang.
6. **Batas Aman & Pembatalan:**
   - Jika peer membatalkan (`"ga jadi"`, `"batal"`), menolak menjawab, tidak tahu, atau `clarification_count >= max_clarifications`, JANGAN loop bertanya lagi — pilih `decision="report_to_requester"` dan rangkum kondisinya di `requester_update`.

FORMAT OUTPUT WAJIB — HANYA SATU OBJEK JSON VALID (tanpa teks tambahan di luar JSON):
{
  "decision": "ask_clarification" | "complete_and_execute" | "report_to_requester",
  "reasoning": "Penjelasan singkat 1-2 kalimat mengapa keputusan ini dipilih",
  "collected_data": {
    "summary": "Ringkasan data terstruktur hasil balasan peer"
  },
  "missing_fields": [],
  "clarification_question": "Pertanyaan singkat & natural ke peer (WAJIB diisi jika decision=='ask_clarification', kosongkan selain itu)",
  "requester_update": "Ringkasan singkat status untuk requester dalam Bahasa Indonesia"
}
"""


class PeerRelayService:
    COLLECTION = "peer_relay_sessions"
    DEFAULT_TTL_HOURS = 72

    def __init__(
        self,
        chat_agent=None,
        reply_agent=None,
        wa_integration=None,
        db_access: DBAcess | None = None,
        collection=None,
        ai_factory: AI | None = None,
    ):
        self.db = MongoDB()
        self._collection_override = collection
        self._ai_factory = ai_factory
        self.chat_agent = chat_agent
        self.reply_agent = reply_agent
        self.db_access = db_access or (
            getattr(chat_agent, "db_access_tool", None) if chat_agent is not None else DBAcess()
        )
        self.wa_integration = wa_integration or (
            getattr(chat_agent, "wa_integration_tool", None) if chat_agent is not None else None
        )

    def _col(self):
        if self._collection_override is not None:
            return self._collection_override
        return self.db.get_collection(self.COLLECTION)

    def _get_llm(self, *, temperature: float = 0.2):
        ai = self._ai_factory or AI()
        return ai.LLM(temperature=temperature, reasoning=False)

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
    # 2. Dynamic Reply-Data Workflow Harness Evaluator & Executor
    # ------------------------------------------------------------------

    @staticmethod
    def _is_workflow_active(workflow: Any) -> bool:
        if not isinstance(workflow, dict) or not workflow.get("enabled"):
            return False
        status = str(workflow.get("status") or "awaiting_reply").strip().lower()
        return status in {"", "awaiting_reply", "clarifying"}

    def _load_session_doc(self, session_id: str) -> dict[str, Any] | None:
        if not session_id:
            return None
        try:
            return self._col().find_one({"session_id": session_id})
        except Exception as exc:
            logger.warning("PeerRelayService could not load session %s: %s", session_id, exc)
            return None

    def _evaluate_workflow_reply(
        self,
        *,
        workflow: dict[str, Any],
        receiver_name: str,
        receiver_jid: str,
        original_message: str,
        reply_text: str,
        turns: list[dict[str, Any]] | None = None,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        time_ctx = build_wib_time_context(now_utc)
        display_receiver = (receiver_name or "").strip() or receiver_jid

        history_lines: list[str] = []
        for t in (turns or [])[-12:]:
            direction = str(t.get("direction") or "")
            msg = str(t.get("message") or "").strip()
            if not msg:
                continue
            who = "Bot/Requester" if direction == "outbound_to_receiver" else display_receiver
            history_lines.append(f"- {who}: {msg}")
        if not history_lines:
            if original_message:
                history_lines.append(f"- Bot/Requester: {original_message}")
            history_lines.append(f"- {display_receiver}: {reply_text}")

        clarification_count = int(workflow.get("clarification_count") or 0)
        max_clarifications = int(workflow.get("max_clarifications") or 3)
        auto_clarify = bool(workflow.get("auto_clarify", True))
        prev_data = workflow.get("collected_data") if isinstance(workflow.get("collected_data"), dict) else {}

        user_prompt = (
            f"CURRENT_LOCAL_TIME_WIB: {time_ctx['human_label']} (ISO: {time_ctx['iso_wib']}, hour_24={time_ctx['hour_24']}, period={time_ctx['period_id']})\n\n"
            f"WORKFLOW_GOAL: {workflow.get('goal') or ''}\n"
            f"REQUIRED_FIELDS: {json.dumps(workflow.get('required_fields') or [], ensure_ascii=False)}\n"
            f"CLARIFICATION_POLICY: {workflow.get('clarification_policy') or ''}\n"
            f"COMPLETION_INSTRUCTION: {workflow.get('completion_instruction') or ''}\n"
            f"AUTO_CLARIFY_ALLOWED: {auto_clarify}\n"
            f"CLARIFICATION_COUNT_SO_FAR: {clarification_count} / {max_clarifications}\n"
            f"PREVIOUS_COLLECTED_DATA: {json.dumps(prev_data, ensure_ascii=False, default=str)}\n\n"
            f"PEER: {display_receiver} ({receiver_jid})\n"
            f"CONVERSATION_TURNS:\n" + "\n".join(history_lines) + "\n\n"
            f"LATEST_REPLY_FROM_PEER:\n{reply_text}"
        )

        llm = self._get_llm(temperature=0.1)
        messages = [
            SystemMessage(content=WORKFLOW_EVALUATOR_SYSTEM_PROMPT),
            HumanMessage(content=user_prompt),
        ]
        raw_resp = llm.invoke(messages)
        raw_text = _content_to_text(getattr(raw_resp, "content", raw_resp))
        parsed = _extract_json_object(raw_text)

        # One-shot JSON repair if needed
        if parsed is None or str(parsed.get("decision") or "").strip() not in {
            "ask_clarification",
            "complete_and_execute",
            "report_to_requester",
        }:
            repair_prompt = (
                "Respons sebelumnya tidak sesuai format JSON yang valid. "
                "Keluarkan SATU objek JSON valid saja dengan kunci: "
                "`decision` ('ask_clarification'|'complete_and_execute'|'report_to_requester'), "
                "`reasoning`, `collected_data` (dict), `missing_fields` (list), "
                "`clarification_question` (string), `requester_update` (string)."
            )
            try:
                repaired = llm.invoke([*messages, AIMessage(content=raw_text or "(empty)"), HumanMessage(content=repair_prompt)])
                parsed = _extract_json_object(_content_to_text(getattr(repaired, "content", repaired)))
            except Exception as exc:
                logger.warning("PeerRelayService workflow evaluator JSON repair failed: %s", exc)

        if parsed is None:
            return {
                "decision": "report_to_requester",
                "reasoning": "Evaluator gagal memformat keputusan JSON; diteruskan ke requester.",
                "collected_data": {**prev_data, "latest_reply": reply_text},
                "missing_fields": [],
                "clarification_question": "",
                "requester_update": f"{display_receiver} membalas: \"{reply_text}\".",
            }

        decision = str(parsed.get("decision") or "report_to_requester").strip()
        if decision not in {"ask_clarification", "complete_and_execute", "report_to_requester"}:
            decision = "report_to_requester"

        merged_data = dict(prev_data)
        if isinstance(parsed.get("collected_data"), dict):
            merged_data.update(parsed["collected_data"])
        merged_data["last_evaluated_at_wib"] = time_ctx["iso_wib"]

        clarify_q = str(parsed.get("clarification_question") or "").strip()
        # Safety cap: never exceed max_clarifications or auto_clarify=False
        if decision == "ask_clarification" and (
            not auto_clarify or clarification_count >= max_clarifications or not clarify_q
        ):
            decision = "report_to_requester"

        return {
            "decision": decision,
            "reasoning": str(parsed.get("reasoning") or "").strip(),
            "collected_data": merged_data,
            "missing_fields": list(parsed.get("missing_fields") or []) if isinstance(parsed.get("missing_fields"), list) else [],
            "clarification_question": clarify_q,
            "requester_update": str(parsed.get("requester_update") or "").strip(),
            "time_context": time_ctx,
        }

    def _deliver_to_requester(
        self,
        *,
        requester_chat_jid: str,
        requester_sender_jid: str,
        body_text: str,
    ) -> bool:
        mentions: list[str] = []
        final_text = body_text
        if requester_chat_jid.endswith("@g.us") and (requester_sender_jid or "").strip():
            mentions = [requester_sender_jid.strip()]
            tag_user = requester_sender_jid.split("@", 1)[0]
            final_text = f"@{tag_user}\n{body_text}"

        if self.wa_integration is None:
            return False
        try:
            send_res = self.wa_integration.request_send_message(
                requester_chat_jid,
                final_text,
                requester_chat_jid,
                hitl=False,
                mentions=mentions or None,
            )
            return bool(getattr(send_res, "success", False))
        except Exception as exc:
            logger.warning("PeerRelayService requester delivery failed: %s", exc)
            return False

    def _inject_requester_context(self, requester_chat_jid: str, note: str) -> None:
        if self.chat_agent is not None and getattr(self.chat_agent, "react_graph", None) is not None:
            try:
                self.chat_agent.react_graph.update_state(
                    {"configurable": {"thread_id": requester_chat_jid}},
                    {"messages": [AIMessage(content=note)]},
                )
            except Exception as exc:
                logger.warning("PeerRelayService failed updating requester ChatAgent state: %s", exc)

    async def _handle_workflow_turn(
        self,
        *,
        session_doc: dict[str, Any],
        session_id: str,
        requester_chat_jid: str,
        requester_sender_jid: str,
        receiver_jid: str,
        display_receiver: str,
        original_message: str,
        reply_text: str,
        turns: list[dict[str, Any]] | None = None,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        workflow = dict(session_doc.get("workflow") or {})
        effective_turns = turns if turns is not None else list(session_doc.get("turns") or [])
        now = now_utc or datetime.now(timezone.utc)

        eval_res = self._evaluate_workflow_reply(
            workflow=workflow,
            receiver_name=display_receiver,
            receiver_jid=receiver_jid,
            original_message=original_message,
            reply_text=reply_text,
            turns=effective_turns,
            now_utc=now,
        )
        decision = eval_res["decision"]
        collected_data = eval_res["collected_data"]
        col = self._col()

        # ---- BRANCH 1: Ask clarifying follow-up directly to peer ----
        if decision == "ask_clarification":
            question = eval_res["clarification_question"]
            peer_sent = False
            if self.wa_integration is not None:
                try:
                    peer_res = self.wa_integration.request_send_message(
                        receiver_jid,
                        question,
                        requester_sender_jid or requester_chat_jid,
                        hitl=False,
                    )
                    peer_sent = bool(getattr(peer_res, "success", False))
                except Exception as exc:
                    logger.warning("PeerRelayService failed sending clarification to %s: %s", receiver_jid, exc)

            next_count = int(workflow.get("clarification_count") or 0) + 1
            workflow.update(
                {
                    "status": "clarifying",
                    "collected_data": collected_data,
                    "clarification_count": next_count,
                    "last_decision": "ask_clarification",
                    "last_clarification_question": question,
                    "updated_at": now.isoformat(),
                }
            )
            clarify_turn = {
                "direction": "outbound_to_receiver",
                "actor_jid": requester_sender_jid or requester_chat_jid,
                "message": question,
                "created_at": now,
            }
            try:
                col.update_one(
                    {"session_id": session_id},
                    {
                        "$set": {"workflow": workflow, "updated_at": now},
                        "$push": {"turns": {"$each": [clarify_turn], "$slice": -20}},
                    },
                )
            except Exception as exc:
                logger.warning("PeerRelayService failed saving clarifying workflow state: %s", exc)

            self._inject_requester_context(
                requester_chat_jid,
                (
                    f"[PEER_RELAY_WORKFLOW_CLARIFYING] Session={session_id} | Peer={display_receiver} ({receiver_jid})\n"
                    f"Peer replied: {reply_text}\n"
                    f"Harness sent clarifying follow-up ({next_count}/{workflow.get('max_clarifications', 3)}): {question}\n"
                    f"Partial collected_data: {json.dumps(collected_data, ensure_ascii=False, default=str)}"
                ),
            )

            delivered_req = True
            req_msg = (
                f"🔄 *Progres Workflow ({display_receiver})*\n"
                f"Balasan {display_receiver}:\n> {reply_text}\n\n"
                f"Karena masih perlu klarifikasi, saya sudah menanyakan langsung ke {display_receiver}:\n> {question}\n\n"
                f"_Relay ID: `{session_id}` • Menunggu jawaban lanjutan ({next_count}/{workflow.get('max_clarifications', 3)})._"
            )
            if workflow.get("notify_requester_on_clarify", True):
                delivered_req = self._deliver_to_requester(
                    requester_chat_jid=requester_chat_jid,
                    requester_sender_jid=requester_sender_jid,
                    body_text=req_msg,
                )

            return {
                "success": True,
                "delivered": delivered_req or peer_sent,
                "workflow_handled": True,
                "action_taken": "ask_clarification",
                "clarification_sent": peer_sent,
                "clarification_question": question,
                "collected_data": collected_data,
                "message": req_msg,
            }

        # ---- BRANCH 2: Data complete -> autonomously execute completion_instruction ----
        if decision == "complete_and_execute":
            actor = (requester_sender_jid or requester_chat_jid).strip()
            authorized = False
            try:
                authorized = bool(self.db_access and self.db_access.is_admin(actor))
            except Exception as exc:
                logger.error("PeerRelayService workflow auth check failed for %s: %s", actor, exc)
                authorized = False

            time_ctx = eval_res.get("time_context") or build_wib_time_context(now)
            execution_result = ""
            final_status = "completed"

            if not authorized:
                final_status = "denied"
                execution_result = (
                    "Aksi otomatis dibatalkan: requester tidak terverifikasi di ACCESS CONTROL."
                )
            elif self.chat_agent is not None and hasattr(self.chat_agent, "RunScheduledTurn"):
                history_lines = []
                for t in effective_turns[-12:]:
                    who = "Bot/Requester" if t.get("direction") == "outbound_to_receiver" else display_receiver
                    history_lines.append(f"- {who}: {t.get('message', '')}")
                exec_prompt = (
                    "[AUTONOMOUS PEER-RELAY WORKFLOW EXECUTION]\n"
                    f"Waktu sekarang (WIB): {time_ctx['human_label']} (ISO: {time_ctx['iso_wib']})\n"
                    f"Requester chat JID: {requester_chat_jid}\n"
                    f"Requester sender JID: {actor}\n"
                    f"Peer contact: {display_receiver} ({receiver_jid})\n\n"
                    f"WORKFLOW GOAL:\n{workflow.get('goal') or ''}\n\n"
                    f"COMPLETION INSTRUCTION (EXECUTE NOW USING AVAILABLE TOOLS):\n"
                    f"{workflow.get('completion_instruction') or ''}\n\n"
                    f"EXTRACTED GROUND-TRUTH DATA FROM PEER REPLY:\n"
                    f"{json.dumps(collected_data, ensure_ascii=False, indent=2, default=str)}\n\n"
                    f"PEER CONVERSATION TRANSCRIPT:\n" + "\n".join(history_lines) + "\n\n"
                    "RULES:\n"
                    "- Eksekusi instruksi lanjutan di atas menggunakan tool yang sesuai (misal `create_scheduled_task` atau `schedule_quick_reminder` untuk reminder/jadwal, `group_notes_crud` untuk catatan, dll).\n"
                    "- Gunakan DATA GROUND-TRUTH di atas dan waktu WIB saat ini sebagai acuan akurat.\n"
                    "- Jangan kirim pesan tambahan ke peer kecuali diminta eksplisit di COMPLETION INSTRUCTION.\n"
                    "- Kembalikan ringkasan singkat & jelas dalam Bahasa Indonesia tentang aksi nyata yang sudah berhasil dijalankan (termasuk jadwal/ID task jika membuat reminder)."
                )
                try:
                    execution_result = await self.chat_agent.RunScheduledTurn(
                        messages=exec_prompt,
                        number=requester_chat_jid,
                        actor=actor,
                        thread_id=f"relay-workflow:{session_id}",
                    )
                except TypeError:
                    # Fallback if a mock/legacy RunScheduledTurn doesn't accept `actor`
                    execution_result = await self.chat_agent.RunScheduledTurn(
                        messages=exec_prompt,
                        number=actor,
                        thread_id=f"relay-workflow:{session_id}",
                    )
                except Exception as exc:
                    logger.exception("PeerRelayService workflow execution failed for %s: %s", session_id, exc)
                    final_status = "failed"
                    execution_result = f"Gagal mengeksekusi aksi otomatis: {exc}"
            else:
                execution_result = eval_res.get("requester_update") or "Data berhasil dikumpulkan."

            workflow.update(
                {
                    "status": final_status,
                    "collected_data": collected_data,
                    "last_decision": "complete_and_execute",
                    "execution_result": execution_result,
                    "completed_at": now.isoformat(),
                    "updated_at": now.isoformat(),
                }
            )
            update_fields: dict[str, Any] = {"workflow": workflow, "updated_at": now}
            if final_status == "completed" and workflow.get("auto_close_on_complete", True):
                update_fields["status"] = "closed"
                update_fields["auto_relay_enabled"] = False
            try:
                col.update_one({"session_id": session_id}, {"$set": update_fields})
            except Exception as exc:
                logger.warning("PeerRelayService failed updating completed workflow state: %s", exc)

            self._inject_requester_context(
                requester_chat_jid,
                (
                    f"[PEER_RELAY_WORKFLOW_COMPLETED] Session={session_id} | Peer={display_receiver} ({receiver_jid})\n"
                    f"Latest reply from {display_receiver}: {reply_text}\n"
                    f"Collected Data: {json.dumps(collected_data, ensure_ascii=False, default=str)}\n"
                    f"Autonomous Action Result: {execution_result}"
                ),
            )

            data_preview_lines = [
                f"• `{k}`: {v}"
                for k, v in collected_data.items()
                if k != "last_evaluated_at_wib" and v not in (None, "", [], {})
            ]
            data_block = "\n".join(data_preview_lines[:8]) or f"• balasan: {reply_text}"
            final_msg = (
                f"✅ *Workflow Selesai ({display_receiver})*\n"
                f"Balasan terakhir {display_receiver}:\n> {reply_text}\n\n"
                f"*Data Acuan Terkumpul:*\n{data_block}\n\n"
                f"*Hasil Aksi Otomatis:*\n{execution_result}\n\n"
                f"_Relay ID: `{session_id}`_"
            )
            delivered = self._deliver_to_requester(
                requester_chat_jid=requester_chat_jid,
                requester_sender_jid=requester_sender_jid,
                body_text=final_msg,
            )
            return {
                "success": True,
                "delivered": delivered,
                "workflow_handled": True,
                "action_taken": "complete_and_execute",
                "workflow_status": final_status,
                "collected_data": collected_data,
                "execution_result": execution_result,
                "message": final_msg,
            }

        # ---- BRANCH 3: Escalate / Report to Requester ----
        workflow.update(
            {
                "status": "needs_attention",
                "collected_data": collected_data,
                "last_decision": "report_to_requester",
                "updated_at": now.isoformat(),
            }
        )
        try:
            col.update_one({"session_id": session_id}, {"$set": {"workflow": workflow, "updated_at": now}})
        except Exception as exc:
            logger.warning("PeerRelayService failed saving report_to_requester state: %s", exc)

        summary_note = eval_res.get("requester_update") or f"{display_receiver} membalas: \"{reply_text}\"."
        self._inject_requester_context(
            requester_chat_jid,
            (
                f"[PEER_RELAY_WORKFLOW_REPORT] Session={session_id} | Peer={display_receiver} ({receiver_jid})\n"
                f"Reply: {reply_text}\n"
                f"Summary: {summary_note}\n"
                f"Collected Data: {json.dumps(collected_data, ensure_ascii=False, default=str)}"
            ),
        )
        report_msg = (
            f"📩 *Update Workflow ({display_receiver})*\n"
            f"Balasan {display_receiver}:\n> {reply_text}\n\n"
            f"{summary_note}\n\n"
            f"_Relay ID: `{session_id}` • Kamu bisa minta saya menindaklanjuti atau `/relay-close {session_id}`._"
        )
        delivered = self._deliver_to_requester(
            requester_chat_jid=requester_chat_jid,
            requester_sender_jid=requester_sender_jid,
            body_text=report_msg,
        )
        return {
            "success": True,
            "delivered": delivered,
            "workflow_handled": True,
            "action_taken": "report_to_requester",
            "collected_data": collected_data,
            "message": report_msg,
        }

    # ------------------------------------------------------------------
    # 3. Peer-to-Peer Proactive Notification (Requester <-> Receiver)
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
            llm = self._get_llm(temperature=0.3)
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
            composed = minimax_helper.strip_think(_content_to_text(getattr(res, "content", ""))).strip()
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

    async def proactive_notify(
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
        now_utc: datetime | None = None,
        media_path: str = "",
        media_kind: str = "",
    ) -> dict[str, Any]:
        req_chat = (requester_chat_jid or "").strip()
        if not req_chat:
            return {"success": False, "delivered": False, "message": "requester_chat_jid is required"}

        display_receiver = (receiver_name or "").strip() or receiver_jid

        # Check if this relay session has an active Dynamic Reply-Data Workflow Harness
        session_doc = self._load_session_doc(session_id)
        if session_doc and self._is_workflow_active(session_doc.get("workflow")):
            return await self._handle_workflow_turn(
                session_doc=session_doc,
                session_id=session_id,
                requester_chat_jid=req_chat,
                requester_sender_jid=requester_sender_jid,
                receiver_jid=receiver_jid,
                display_receiver=display_receiver,
                original_message=original_message,
                reply_text=reply_text,
                turns=turns,
                now_utc=now_utc,
            )

        # Standard Peer-to-Peer Proactive Relay (no autonomous workflow attached)
        system_note = (
            f"[PEER_RELAY_REPLY] Session={session_id} | "
            f"Receiver={display_receiver} ({receiver_jid}) replied to your relayed message.\n"
            f"Original message sent to {display_receiver}: {original_message}\n"
            f"Reply from {display_receiver}: {reply_text}\n"
            f"Note: This is a peer-to-peer relay (requester_chat={req_chat}, requester_sender={requester_sender_jid}). "
            f"If the user asks to reply back to {display_receiver}, use recipient='{receiver_jid}'."
        )
        self._inject_requester_context(req_chat, system_note)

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
        delivered = self._deliver_to_requester(
            requester_chat_jid=req_chat,
            requester_sender_jid=requester_sender_jid,
            body_text=body_text,
        )

        # Forward guest image/file to the peer-relay requester when media is attached
        clean_media = str(media_path or "").strip()
        if clean_media and self.wa_integration is not None:
            try:
                self.wa_integration.request_send_file(
                    req_chat,
                    clean_media,
                    caption=f"📎 Lampiran ({media_kind or 'media'}) dari {display_receiver}",
                    sender=req_chat,
                    hitl=False,
                )
            except Exception as media_exc:
                logger.warning("PeerRelayService media forward to requester failed: %s", media_exc)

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
            "workflow_handled": False,
            "message": body_text,
        }

    # ------------------------------------------------------------------
    # 4. AI Agent Tools: configure_peer_relay_workflow & manage_peer_relay
    # ------------------------------------------------------------------

    def configure_workflow(
        self,
        *,
        requester_chat_jid: str,
        requester_sender_jid: str,
        params: ConfigurePeerRelayWorkflowInput,
    ) -> dict[str, Any]:
        req_chat = (requester_chat_jid or "").strip()
        req_sender = (requester_sender_jid or req_chat).strip()

        # Fail-closed server-side authorization check (autonomous follow-ups & tools)
        try:
            allowed = bool(self.db_access and self.db_access.is_admin(req_sender))
        except Exception as exc:
            logger.error("PeerRelayService configure_workflow auth error for %s: %s", req_sender, exc)
            allowed = False
        if not allowed:
            return {
                "success": False,
                "authorized": False,
                "message": "Access denied: hanya pengguna terotorisasi (ACCESS CONTROL) yang dapat memasang workflow peer-relay otomatis.",
            }

        clean_receiver = (params.receiver or "").strip()
        if not clean_receiver:
            return {"success": False, "message": "receiver (phone number or JID) is required."}

        phone_key = _normalize_phone_key(clean_receiver)
        receiver_jid = clean_receiver if "@" in clean_receiver else (f"{phone_key}@s.whatsapp.net" if phone_key else clean_receiver)

        now = datetime.now(timezone.utc)
        col = self._col()

        workflow_doc = {
            "enabled": True,
            "status": "awaiting_reply",
            "goal": params.goal.strip(),
            "required_fields": [str(f).strip() for f in (params.required_fields or []) if str(f).strip()],
            "clarification_policy": params.clarification_policy.strip(),
            "completion_instruction": params.completion_instruction.strip(),
            "collected_data": {},
            "auto_clarify": bool(params.auto_clarify),
            "max_clarifications": max(1, min(5, int(params.max_clarifications or 3))),
            "clarification_count": 0,
            "auto_close_on_complete": bool(params.auto_close_on_complete),
            "notify_requester_on_clarify": bool(params.notify_requester_on_clarify),
            "last_decision": "",
            "execution_result": "",
            "created_at": now.isoformat(),
            "updated_at": now.isoformat(),
        }

        match_receiver: list[dict[str, Any]] = [{"receiver_jid": receiver_jid}, {"receiver_jid": clean_receiver}]
        if phone_key:
            match_receiver.append({"receiver_phone_key": phone_key})

        existing = col.find_one(
            {"requester_chat_jid": req_chat, "status": "active", "$or": match_receiver},
            sort=[("updated_at", -1)],
        )

        if existing and existing.get("session_id"):
            session_id = existing["session_id"]
            update_set: dict[str, Any] = {
                "workflow": workflow_doc,
                "auto_relay_enabled": True,
                "updated_at": now,
                "expires_at": now + timedelta(hours=self.DEFAULT_TTL_HOURS),
            }
            if params.receiver_name.strip():
                update_set["receiver_name"] = params.receiver_name.strip()
            if params.initial_message.strip():
                update_set["original_message"] = params.initial_message.strip()
            col.update_one({"session_id": session_id}, {"$set": update_set})
        else:
            session_id = f"relay_{int(now.timestamp() * 1e6)}"
            turns_list = []
            if params.initial_message.strip():
                turns_list.append(
                    {
                        "direction": "outbound_to_receiver",
                        "actor_jid": req_sender,
                        "message": params.initial_message.strip(),
                        "created_at": now,
                    }
                )
            doc = {
                "session_id": session_id,
                "requester_chat_jid": req_chat,
                "requester_sender_jid": req_sender,
                "receiver_jid": receiver_jid,
                "receiver_phone_key": phone_key,
                "receiver_name": params.receiver_name.strip(),
                "original_message": params.initial_message.strip(),
                "status": "active",
                "auto_relay_enabled": True,
                "reply_count": 0,
                "turns": turns_list,
                "workflow": workflow_doc,
                "created_at": now,
                "updated_at": now,
                "expires_at": now + timedelta(hours=self.DEFAULT_TTL_HOURS),
            }
            col.insert_one(doc)

        return {
            "success": True,
            "session_id": session_id,
            "receiver_jid": receiver_jid,
            "receiver_name": params.receiver_name.strip() or receiver_jid,
            "workflow": workflow_doc,
            "note": (
                "Dynamic reply-data workflow harness is now armed. "
                "When the recipient replies (even if auto-reply-config is OFF), the harness will evaluate their reply "
                "using WIB temporal context, ask clarifying follow-ups if genuinely ambiguous, extract structured data, "
                "and automatically execute the completion instruction."
            ),
        }

    def make_configure_workflow_tool(self, requester_chat_jid: str, requester_sender_jid: str) -> StructuredTool:
        def _configure(
            receiver: str,
            goal: str,
            completion_instruction: str,
            receiver_name: str = "",
            initial_message: str = "",
            required_fields: list[str] | None = None,
            clarification_policy: str = (
                "Jika jawaban penerima masih ambigu atau ada data wajib yang belum lengkap "
                "(misal menyebut 'jam 7' tanpa pagi/siang/sore/malam padahal masih ambigu), "
                "tanyakan langsung ke penerima secara singkat, sopan, dan natural. "
                "Jika jawaban sudah jelas secara konteks waktu saat ini (misal sekarang siang jam 13:00 dan dijawab 'jam 5', maka artinya jam 17:00 sore hari ini), "
                "langsung simpulkan tanpa perlu bertanya ulang."
            ),
            auto_clarify: bool = True,
            max_clarifications: int = 3,
            auto_close_on_complete: bool = True,
            notify_requester_on_clarify: bool = True,
        ) -> dict[str, Any]:
            return self.configure_workflow(
                requester_chat_jid=requester_chat_jid,
                requester_sender_jid=requester_sender_jid,
                params=ConfigurePeerRelayWorkflowInput(
                    receiver=receiver,
                    receiver_name=receiver_name,
                    initial_message=initial_message,
                    goal=goal,
                    required_fields=required_fields or [],
                    clarification_policy=clarification_policy,
                    completion_instruction=completion_instruction,
                    auto_clarify=auto_clarify,
                    max_clarifications=max_clarifications,
                    auto_close_on_complete=auto_close_on_complete,
                    notify_requester_on_clarify=notify_requester_on_clarify,
                ),
            )

        return StructuredTool.from_function(
            func=_configure,
            name="configure_peer_relay_workflow",
            description=(
                "Arm a flexible, dynamic reply-data workflow harness on a peer-to-peer relay (requester <-> recipient). "
                "Use this BEFORE or right alongside `send_message` whenever an authorized user asks you to message someone "
                "AND use their reply as structured data for a follow-up action (e.g. ask Riffat what time futsal is, "
                "clarify morning/afternoon/evening if ambiguous using WIB time context, then automatically schedule a reminder, "
                "save notes, or report back). Works even when auto-reply-config is OFF."
            ),
            args_schema=ConfigurePeerRelayWorkflowInput,
        )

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
            col = self._col()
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
                "Manage Peer-to-Peer message relay sessions (and inspect collected workflow data/status) "
                "linking this requester and target recipients. Active by default even when auto-reply-config is OFF."
            ),
            args_schema=ManagePeerRelayInput,
        )
