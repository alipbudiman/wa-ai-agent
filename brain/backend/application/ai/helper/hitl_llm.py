"""LLM-powered Human-in-the-Loop (HITL) risk detection, contextual prompting, and decision routing.

Replaces the legacy deterministic HITL boilerplate with:
1. Word-boundary & shell-operator risk detection (eliminates false positives like
   `'dd'` matching hex filenames such as `ADD6B694...jpg` or `'rm'` inside `format`).
2. Context-aware LLM confirmation message generation in the user's language,
   explaining what the action does, why it matters, its impact/risk, and offering
   4 clear options: Approve (1), Cancel (2), Modify/Alternative (3), Explain Details (4).
3. 4-way LLM natural-language decision classification (`approve`, `cancel`, `modify`, `explain`)
   plus contextual detail explanation without losing the queued action.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Callable, Literal

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field

logger = logging.getLogger("uvicorn.error")

# Word-boundary risky shell commands (avoids matching 'dd' in 'ADD6B' or 'rm' in 'format')
RISKY_COMMAND_WORD_RE = re.compile(
    r"(?:^|[\s/;&|`(])("
    r"rm|rmdir|unlink|shred|dd|mkfs(?:\.[a-z0-9]+)?|fdisk|parted|wipefs|"
    r"shutdown|reboot|poweroff|halt|init|kill|killall|pkill|"
    r"chmod|chown|iptables|ufw|userdel|passwd|mount|umount"
    r")(?=$|[\s;&|)`])",
    flags=re.IGNORECASE,
)

# Dangerous shell metacharacters / redirection / chaining / subshell execution
RISKY_SHELL_OPERATOR_RE = re.compile(r"(&&|\|\||;|>>|(?<![0-9])>|`|\$\(|\|)")

# High-risk multi-word patterns (Docker/Git/DB destructive ops)
RISKY_PHRASE_RE = re.compile(
    r"\b("
    r"docker\s+compose\s+down\s+.*-v|"
    r"docker\s+(?:rm|rmi|system\s+prune|volume\s+rm)|"
    r"git\s+(?:reset\s+--hard|clean\s+-[a-z]*f|push\s+.*--force)|"
    r"drop\s+(?:database|table|collection)|"
    r"truncate\s+table"
    r")\b",
    flags=re.IGNORECASE,
)


class HITLDecisionOutput(BaseModel):
    decision: Literal["approve", "cancel", "modify", "explain", "unclear"] = Field(
        description=(
            "User's intent regarding the pending confirmation: "
            "'approve' (execute as proposed), 'cancel' (abort/skip), "
            "'modify' (change parameters, edit command, or try another approach), "
            "'explain' (ask for more details/risks before deciding), or 'unclear'."
        )
    )
    modification_note: str = Field(
        default="",
        description="When decision='modify', concise summary of what the user wants changed.",
    )


def detect_risky_command(command: str) -> tuple[bool, str]:
    """Detect genuinely risky shell commands/operators without substring false positives."""
    cmd = str(command or "").strip()
    if not cmd:
        return False, ""

    phrase_match = RISKY_PHRASE_RE.search(cmd)
    if phrase_match:
        return True, f"perintah destruktif terdeteksi (`{phrase_match.group(0).strip()}`)"

    word_match = RISKY_COMMAND_WORD_RE.search(cmd)
    if word_match:
        token = word_match.group(1).strip()
        return True, f"perintah sistem/file sensitif terdeteksi (`{token}`)"

    op_match = RISKY_SHELL_OPERATOR_RE.search(cmd)
    if op_match:
        op = op_match.group(1)
        return True, f"operator chaining/redireksi shell terdeteksi (`{op}`)"

    return False, ""


def _content_to_text(content: Any) -> str:
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("text"):
                parts.append(str(item["text"]))
        text = "\n".join(parts)
    else:
        text = str(content or "")
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE)
    return text.strip()


def _extract_json(text: str) -> dict[str, Any] | None:
    raw = (text or "").strip()
    if not raw:
        return None
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", raw, flags=re.DOTALL | re.IGNORECASE)
    if fenced:
        raw = fenced.group(1).strip()
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    start, end = raw.find("{"), raw.rfind("}")
    if start >= 0 and end > start:
        try:
            obj = json.loads(raw[start : end + 1])
            if isinstance(obj, dict):
                return obj
        except Exception:
            return None
    return None


class LLMHITLManager:
    """Contextual LLM-driven HITL prompt builder, explainer, and multi-option decision router."""

    def __init__(self, llm_factory: Callable[..., Any]):
        self._llm_factory = llm_factory

    @staticmethod
    def _summarize_actions(flagged_calls: list[tuple[dict, str]]) -> list[dict[str, Any]]:
        summary: list[dict[str, Any]] = []
        for call, reason in flagged_calls:
            name = str(call.get("name") or "").strip()
            args = call.get("args") if isinstance(call.get("args"), dict) else {}
            summary.append(
                {
                    "tool": name,
                    "args": args,
                    "risk_reason": reason,
                }
            )
        return summary

    def build_confirmation_message(
        self,
        *,
        flagged_calls: list[tuple[dict, str]],
        user_request: str,
        recent_context: str = "",
        persona_hint: str = "",
    ) -> str:
        """Generate a contextual, easy-to-understand WhatsApp confirmation prompt with rich options."""
        actions = self._summarize_actions(flagged_calls)
        actions_json = json.dumps(actions, ensure_ascii=False, indent=2)

        system_prompt = (
            "Kamu adalah asisten WhatsApp yang sedang meminta konfirmasi Human-in-the-Loop (HITL) "
            "sebelum menjalankan aksi sensitif/berisiko.\n"
            "Tugasmu menyusun pesan konfirmasi yang SANGAT jelas, ringkas, kontekstual, dan mudah dipahami "
            "dalam bahasa yang SAMA dengan pesan terakhir pengguna (jika pengguna pakai Bahasa Indonesia, wajib Bahasa Indonesia natural).\n\n"
            "STRUKTUR PESAN (format WhatsApp ringan, pakai *bold* & `code` seperlunya):\n"
            "1. Kalimat pembuka singkat sesuai konteks permintaan pengguna (jelaskan tujuan aksinya dalam bahasa sehari-hari, bukan jargon mentah).\n"
            "2. Rincian aksi yang akan dijalankan (tampilkan target file / command konkret dalam backticks `...`) + penjelasan singkat *kenapa* perlu konfirmasi & dampaknya.\n"
            "3. Berikan *4 pilihan balasan yang jelas*:\n"
            "   - *1* / *ok* / *ya* / *lanjut* → Setujui & jalankan sekarang\n"
            "   - *2* / *batal* / *tidak* → Batalkan aksi ini\n"
            "   - *3* / ketik revisi langsung → Ubah perintah/target atau pakai cara lain\n"
            "   - *4* / *detail* / *jelaskan* → Lihat penjelasan dampak & risiko lebih lengkap\n\n"
            "ATURAN:\n"
            "- Jangan sebutkan nama tool internal mentah seperti `simple_exec` atau `delete_file_dir` secara kaku; jelaskan aksinya secara manusiawi.\n"
            "- Jangan bertele-tele; maksimal ~10-14 baris yang rapi dibaca di layar HP.\n"
            "- Output HANYA pesan siap kirim ke pengguna."
        )
        if persona_hint:
            system_prompt += f"\n\nGAYA PERSONA AKTIF:\n{persona_hint[:600]}"

        user_payload = (
            f"Permintaan terakhir pengguna:\n{user_request or '(tidak tersedia)'}\n\n"
            f"Konteks singkat percakapan:\n{recent_context[:800] or '(tidak tersedia)'}\n\n"
            f"Daftar aksi yang menunggu konfirmasi:\n{actions_json}"
        )

        try:
            llm = self._llm_factory(reasoning=False)
            resp = llm.invoke([SystemMessage(content=system_prompt), HumanMessage(content=user_payload)])
            generated = _content_to_text(getattr(resp, "content", resp))
            if generated:
                return generated
        except Exception as exc:
            logger.warning("LLM HITL confirmation generation failed; using clean fallback: %s", exc)

        return self._fallback_confirmation_message(actions)

    @staticmethod
    def _fallback_confirmation_message(actions: list[dict[str, Any]]) -> str:
        lines = ["⚠️ *Konfirmasi Diperlukan Sebelum Eksekusi*", ""]
        for idx, item in enumerate(actions, start=1):
            tool = item.get("tool", "aksi")
            args = item.get("args") or {}
            reason = item.get("risk_reason") or "aksi ini berdampak pada file/sistem"
            if "command" in args:
                lines.append(f"{idx}. Jalankan perintah: `{args['command']}`")
            elif "file_path" in args:
                lines.append(f"{idx}. Hapus file/folder: `{args['file_path']}`")
            else:
                lines.append(f"{idx}. Jalankan aksi `{tool}`")
            lines.append(f"   • Alasan konfirmasi: {reason}")
        lines.extend(
            [
                "",
                "Pilih tindakan yang kamu inginkan:",
                "• *1* / *ok* / *lanjut* → Setujui & jalankan",
                "• *2* / *batal* / *tidak* → Batalkan",
                "• *3* / ketik revisi → Ubah cara/target (contoh: _ubah jadi ..._)",
                "• *4* / *detail* → Jelaskan dampak & risikonya dulu",
            ]
        )
        return "\n".join(lines)

    def build_detail_explanation(
        self,
        *,
        flagged_calls: list[tuple[dict, str]],
        user_question: str,
        user_request: str,
    ) -> str:
        """Answer a user's clarifying question about the pending HITL action without dropping it."""
        actions_json = json.dumps(self._summarize_actions(flagged_calls), ensure_ascii=False, indent=2)
        system_prompt = (
            "Pengguna sedang melihat permintaan konfirmasi HITL dan meminta penjelasan/detail lebih lanjut "
            "sebelum memutuskan. Jawab pertanyaan pengguna secara jujur, jelas, dan ringkas dalam bahasa pengguna:\n"
            "- Jelaskan apa tepatnya yang dilakukan aksi tersebut, file/data apa yang terpengaruh, dan apakah bisa di-undo.\n"
            "- Di akhir, ingatkan secara singkat bahwa aksi masih menunggu keputusan: *1/ok* (jalankan), *2/batal* (batalkan), atau *ketik revisi*."
        )
        user_payload = (
            f"Permintaan awal: {user_request}\n"
            f"Pertanyaan pengguna sekarang: {user_question}\n"
            f"Aksi pending:\n{actions_json}"
        )
        try:
            llm = self._llm_factory(reasoning=False)
            resp = llm.invoke([SystemMessage(content=system_prompt), HumanMessage(content=user_payload)])
            text = _content_to_text(getattr(resp, "content", resp))
            if text:
                return text
        except Exception as exc:
            logger.warning("LLM HITL detail explanation failed: %s", exc)

        return (
            "Aksi di atas masih menunggu persetujuan kamu karena dapat mengubah atau menghapus data/menjalankan perintah sistem.\n"
            "Balas *1* / *ok* untuk lanjut, *2* / *batal* untuk membatalkan, atau ketik langsung revisi yang kamu mau."
        )

    def build_cancel_message(self, *, flagged_calls: list[tuple[dict, str]], user_reply: str) -> str:
        """Generate a natural, contextual cancellation acknowledgment."""
        actions_json = json.dumps(self._summarize_actions(flagged_calls), ensure_ascii=False)
        try:
            llm = self._llm_factory(reasoning=False)
            resp = llm.invoke(
                [
                    SystemMessage(
                        content=(
                            "Buat balasan konfirmasi pembatalan aksi HITL yang sangat singkat (1-2 kalimat), "
                            "ramah, dalam bahasa yang sama dengan balasan pengguna, dan tawarkan bantuan cara lain jika perlu."
                        )
                    ),
                    HumanMessage(content=f"Balasan pengguna: {user_reply}\nAksi dibatalkan: {actions_json}"),
                ]
            )
            text = _content_to_text(getattr(resp, "content", resp))
            if text:
                return text
        except Exception:
            pass
        return "Siap, aksi tersebut sudah dibatalkan dan tidak dijalankan. Kabari saja kalau mau pakai cara lain ya."

    @staticmethod
    def _fast_classify(text: str) -> tuple[str, str] | None:
        """Deterministic fast-path for unambiguous short replies (numbers & standard keywords)."""
        clean = str(text or "").strip().lower()
        if not clean:
            return None

        # Exact numeric shortcuts
        if clean in {"1", "opsi 1", "pilihan 1", "nomor 1"}:
            return "approve", ""
        if clean in {"2", "opsi 2", "pilihan 2", "nomor 2"}:
            return "cancel", ""
        if clean in {"4", "opsi 4", "pilihan 4", "nomor 4", "detail", "jelaskan", "jelasin", "info", "explain"}:
            return "explain", ""

        # Explicit modify prefix ("3 ...", "ubah ...", "revisi ...", "edit ...", "ganti ...")
        if re.match(r"^(?:3\b|opsi\s+3\b|ubah\b|revisi\b|edit\b|ganti\b|pakai\s+cara\s+lain\b|modify\b)", clean):
            return "modify", text.strip()

        tokens = re.findall(r"[a-z0-9]+", clean)
        if not tokens:
            return None

        approve_exact = {
            "ok", "oke", "okay", "okey", "ya", "iya", "yup", "yes", "y",
            "lanjut", "lanjutkan", "gas", "gaskeun", "setuju", "acc", "approve",
            "approved", "continue", "jalanin", "jalankan", "eksekusi", "boleh", "siap", "go",
        }
        cancel_exact = {
            "no", "n", "tidak", "tdk", "gak", "ga", "nggak", "ngga", "enggak",
            "batal", "batalkan", "cancel", "jangan", "stop", "skip", "tolak", "abort", "gausah", "gakusah",
        }
        explain_words = {"kenapa", "mengapa", "why", "risiko", "resiko", "dampak", "maksudnya", "aman"}

        if len(tokens) <= 3:
            if all(t in approve_exact or t in {"aja", "dong", "bro", "kak", "deh", "saja", "now", "pls", "please"} for t in tokens) and any(t in approve_exact for t in tokens):
                return "approve", ""
            if any(t in cancel_exact for t in tokens) and not any(t in {"ubah", "ganti", "revisi"} for t in tokens):
                return "cancel", ""
            if any(t in explain_words for t in tokens):
                return "explain", ""

        return None

    def classify_decision(
        self,
        *,
        user_reply: str,
        flagged_calls: list[tuple[dict, str]],
        last_prompt: str = "",
    ) -> tuple[str, str]:
        """Classify user's natural-language HITL reply into (decision, modification_note).

        Returns one of: 'approve', 'cancel', 'modify', 'explain', 'unclear'.
        """
        fast = self._fast_classify(user_reply)
        if fast is not None:
            return fast

        actions_json = json.dumps(self._summarize_actions(flagged_calls), ensure_ascii=False)
        prompt = (
            "Klasifikasikan respons pengguna terhadap permintaan konfirmasi HITL menjadi SATU objek JSON valid:\n"
            '{"decision": "approve" | "cancel" | "modify" | "explain" | "unclear", "modification_note": ""}\n\n'
            "Aturan:\n"
            "- 'approve': pengguna menyetujui aksi dijalankan apa adanya.\n"
            "- 'cancel': pengguna menolak, membatalkan, atau tidak jadi menjalankan aksi.\n"
            "- 'modify': pengguna ingin mengubah perintah/target/parameter, memberikan instruksi tambahan, atau meminta cara alternatif (isi modification_note dengan ringkasan perubahannya).\n"
            "- 'explain': pengguna bertanya soal detail, keamanan, alasan, atau risiko aksi sebelum memutuskan.\n"
            "- 'unclear': tidak terkait atau benar-benar ambigu.\n\n"
            f"Pesan konfirmasi sebelumnya:\n{last_prompt[:600]}\n\n"
            f"Aksi pending:\n{actions_json}\n\n"
            f"Respons pengguna:\n{user_reply}"
        )

        try:
            llm = self._llm_factory(reasoning=False)
            resp = llm.invoke([SystemMessage(content="Return ONLY valid JSON."), HumanMessage(content=prompt)])
            parsed = _extract_json(_content_to_text(getattr(resp, "content", resp)))
            if parsed:
                dec = str(parsed.get("decision") or "").strip().lower()
                if dec in {"approve", "cancel", "modify", "explain", "unclear"}:
                    return dec, str(parsed.get("modification_note") or "").strip()
        except Exception as exc:
            logger.warning("LLM HITL decision classification failed: %s", exc)

        return "unclear", ""
