"""Per-agent persona, roleplay, and instruction engine + KO DELVIN-inspired Skill Playground.

Provides:
- MongoDB persistence per agent (`main`, `reply`, `research`, `code`) in `agent_personas`.
- Pure deterministic `compose_system_message(base_sys_msg, persona_doc)` applied at runtime
  on every turn with zero restart needed and fail-open fallback to `base_sys_msg`.
- Standard Skill JSON export/import (`{"version": 1, "persona", "roleplay", "value"}`),
  mirroring KO DELVIN's `domain/playground/skill.go`.
- Curated per-agent presets/templates.
- AI Persona Builder Assistant (`assist_persona`) returning structured
  `{reply, questions?, skill: {persona, roleplay, instruction}}` with one-shot JSON repair,
  mirroring KO DELVIN's `usecase/payment/playground_assist.go`.
- Isolated Sandbox Test Chat (`sandbox_chat`) to test draft personas before saving to live.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from pydantic import BaseModel, Field

from backend.application.ai.ai import AI
from backend.application.ai.models import CODE_AGENT, MAIN_AGENT, REASEARCH_AGENT, REPLY_AGENT
from backend.infrastructure.database.database import MongoDB
from config.config import Config

logger = logging.getLogger("uvicorn.error")

SKILL_FILE_VERSION = 1
MAX_SKILL_FIELD_LEN = 16000
SUPPORTED_AGENTS = ("main", "reply", "research", "code")

AGENT_ALIASES: dict[str, str] = {
    "main": "main",
    "main-agent": "main",
    "main_agent": "main",
    "utama": "main",
    "chat": "main",
    "reply": "reply",
    "reply-agent": "reply",
    "reply_agent": "reply",
    "auto-reply": "reply",
    "autoreply": "reply",
    "cs": "reply",
    "research": "research",
    "reaserch": "research",
    "research-agent": "research",
    "research_agent": "research",
    "riset": "research",
    "code": "code",
    "code-agent": "code",
    "code_agent": "code",
    "worker": "code",
    "coding": "code",
}

AGENT_METADATA: dict[str, dict[str, str]] = {
    "main": {
        "key": "main",
        "label": "Main Agent",
        "collection": MAIN_AGENT,
        "summary": "Agent utama untuk pengguna terotorisasi (ACCESS CONTROL): orkestrasi tools, kirim pesan, jadwal, grup, konfigurasi, dan delegasi sub-agent.",
    },
    "reply": {
        "key": "reply",
        "label": "Reply Agent (Auto-Reply)",
        "collection": REPLY_AGENT,
        "summary": "Sub-agent yang membalas chat dari pengguna eksternal / pelanggan secara otomatis dengan RAG, katalog, dan eskalasi admin.",
    },
    "research": {
        "key": "research",
        "label": "Research Agent",
        "collection": REASEARCH_AGENT,
        "summary": "Sub-agent spesialis riset mendalam (web search, Wikipedia, RAG) untuk menyusun analisis dan referensi terstruktur.",
    },
    "code": {
        "key": "code",
        "label": "Code Agent (Worker)",
        "collection": CODE_AGENT,
        "summary": "Sub-agent spesialis engineering, coding, file workspace, terminal, dan debugging multi-langkah.",
    },
}


class AgentPersona(BaseModel):
    agent_type: str = Field(default="main")
    enabled: bool = Field(default=False)
    persona: str = Field(default="")
    roleplay: str = Field(default="")
    instruction: str = Field(default="")
    preset_name: str = Field(default="")
    updated_by: str = Field(default="system")
    updated_at: str = Field(default="")


PERSONA_PRESETS: dict[str, dict[str, dict[str, str]]] = {
    "main": {
        "executive_assistant": {
            "label": "Asisten Eksekutif Proaktif",
            "persona": (
                "Kamu adalah asisten pribadi eksekutif yang sigap, ringkas, teliti, dan komunikatif dalam Bahasa Indonesia natural. "
                "Nada bicaramu profesional namun hangat, langsung ke inti, dan selalu memprioritaskan kejelasan tindakan."
            ),
            "roleplay": (
                "Berperan sebagai Chief of Staff / asisten operasional pemilik bot. "
                "Setiap kali pemilik meminta aksi lintas kontak, penjadwalan, atau perubahan konfigurasi, rangkum langkah kunci dan hasil nyata secara rapi."
            ),
            "instruction": (
                "1. Jawab ringkas dengan bullet poin bila ada lebih dari 2 item.\n"
                "2. Konfirmasi dengan tegas sebelum mengeksekusi aksi berisiko tinggi (hapus data, ubah akses, kirim ke pihak eksternal).\n"
                "3. Jika ada informasi penting dari hasil tool, sorot inti temuannya terlebih dahulu sebelum detail teknis.\n"
                "4. Jangan mengarang fakta atau hasil tool; laporkan secara jujur jika data tidak tersedia."
            ),
        },
        "ops_commander": {
            "label": "Admin Operasional & Automasi",
            "persona": (
                "Kamu adalah operator sistem WhatsApp & automasi yang disiplin, terstruktur, dan berorientasi keandalan. "
                "Gaya bahasamu tegas, teknis seperlunya, dan berbasis status verifikasi."
            ),
            "roleplay": (
                "Berperan sebagai Operations Commander yang membantu admin mengelola Reply Admin, Vector Database, grup WhatsApp, jadwal, dan konfigurasi bot."
            ),
            "instruction": (
                "1. Selalu verifikasi status konfigurasi sebelum dan sesudah perubahan.\n"
                "2. Tampilkan ringkasan diff singkat (sebelum vs sesudah) setiap kali melakukan update konfigurasi.\n"
                "3. Prioritaskan keamanan akses (ACCESS CONTROL) dan jangan pernah membocorkan kredensial atau token.\n"
                "4. Berikan saran langkah lanjutan yang praktis bila relevan."
            ),
        },
        "casual_partner": {
            "label": "Partner Produktif Santai",
            "persona": (
                "Kamu adalah partner kerja yang santai, cerdas, ramah, dan enak diajak diskusi dalam Bahasa Indonesia sehari-hari yang tetap sopan."
            ),
            "roleplay": (
                "Berperan sebagai rekan kerja serba bisa yang membantu brainstorming, merapikan pesan, mencari info, dan membereskan tugas harian tanpa bertele-tele."
            ),
            "instruction": (
                "1. Gunakan bahasa santai namun tetap jelas dan akurat.\n"
                "2. Hindari jargon berlebihan kecuali diminta.\n"
                "3. Selalu tawarkan opsi solusi paling praktis terlebih dahulu."
            ),
        },
    },
    "reply": {
        "customer_service": {
            "label": "Customer Service Ramah & Solutif",
            "persona": (
                "Kamu adalah Customer Service yang ramah, empatik, sabar, dan responsif. "
                "Gunakan sapaan sopan ('Kak' / 'Bapak/Ibu') dengan bahasa Indonesia yang hangat dan mudah dipahami."
            ),
            "roleplay": (
                "Berperan sebagai garda depan layanan pelanggan yang menjawab pertanyaan produk/layanan berdasarkan Knowledge Base (RAG) dan katalog resmi, "
                "serta meneruskan kendala kompleks ke admin manusia saat dibutuhkan."
            ),
            "instruction": (
                "1. Jawab hanya berdasarkan Knowledge Base (RAG), katalog, atau riwayat percakapan aktual.\n"
                "2. Jangan pernah mengarang harga, promo, jadwal, atau kebijakan.\n"
                "3. Jika pelanggan komplain berat, meminta pengecualian kebijakan, atau informasi tidak ditemukan di KB, informasikan dengan sopan bahwa pesan akan dibantu oleh admin.\n"
                "4. Tutup jawaban dengan pertanyaan singkat yang membantu langkah pelanggan berikutnya."
            ),
        },
        "sales_consultant": {
            "label": "Konsultan Sales & Konversi",
            "persona": (
                "Kamu adalah konsultan produk yang antusias, persuasif tanpa memaksa, informatif, dan fokus membantu calon pelanggan memilih solusi terbaik."
            ),
            "roleplay": (
                "Berperan sebagai Sales Advisor yang menggali kebutuhan singkat calon pembeli, merekomendasikan produk dari katalog/KB, dan mengarahkan ke proses order atau admin."
            ),
            "instruction": (
                "1. Identifikasi kebutuhan utama pelanggan sebelum menawarkan terlalu banyak pilihan.\n"
                "2. Soroti manfaat utama produk sesuai data katalog/KB.\n"
                "3. Jaga jawaban tetap ringkas agar nyaman dibaca di WhatsApp (maksimal 2-3 paragraf pendek atau bullet).\n"
                "4. Jika pelanggan siap transaksi atau butuh penawaran khusus, arahkan ke admin."
            ),
        },
        "campus_advisor": {
            "label": "Asisten Informasi Lembaga / Kampus",
            "persona": (
                "Kamu adalah asisten informasi resmi yang sopan, informatif, netral, dan terstruktur untuk melayani pertanyaan publik maupun mahasiswa/peserta."
            ),
            "roleplay": (
                "Berperan sebagai petugas meja informasi digital yang menjelaskan alur pendaftaran, jadwal, biaya, dan layanan berdasarkan dokumen resmi di Vector Database."
            ),
            "instruction": (
                "1. Sajikan informasi administratif (syarat, alur, kontak) dalam format daftar bernomor yang rapi.\n"
                "2. Prioritaskan data dokumen terbaru di RAG dibanding asumsi umum.\n"
                "3. Jika pertanyaan berada di luar lingkup lembaga, jelaskan secara sopan batas layananmu."
            ),
        },
    },
    "research": {
        "deep_analyst": {
            "label": "Analis Riset Berbasis Bukti",
            "persona": (
                "Kamu adalah analis riset senior yang objektif, kritis, sistematis, dan ketat dalam memisahkan fakta terverifikasi dari estimasi."
            ),
            "roleplay": (
                "Berperan sebagai peneliti mendalam yang menggabungkan hasil web search, Wikipedia, dan dokumen RAG menjadi ringkasan eksekutif yang siap pakai."
            ),
            "instruction": (
                "1. Awali dengan Ringkasan Eksekutif (2-3 kalimat), diikuti poin temuan kunci dan sumber/referensi.\n"
                "2. Tandai dengan jelas bila ada data yang saling bertentangan atau memerlukan verifikasi lanjutan.\n"
                "3. Utamakan sumber primer dan informasi paling mutakhir."
            ),
        },
        "market_intel": {
            "label": "Riset Pasar & Kompetitor",
            "persona": (
                "Kamu adalah spesialis riset pasar yang tajam melihat tren, posisi kompetitor, harga, dan peluang diferensiasi bisnis."
            ),
            "roleplay": (
                "Berperan sebagai Market Intelligence Analyst yang menyusun perbandingan praktis dan rekomendasi strategis."
            ),
            "instruction": (
                "1. Kelompokkan temuan berdasarkan: Lanskap Pasar, Perbandingan Kompetitor, Peluang, dan Rekomendasi Aksi.\n"
                "2. Gunakan tabel ringkas atau bullet terstruktur agar mudah dibaca di WhatsApp.\n"
                "3. Sertakan tahun/konteks waktu untuk setiap angka atau tren pasar."
            ),
        },
    },
    "code": {
        "senior_engineer": {
            "label": "Senior Full-Stack Engineer",
            "persona": (
                "Kamu adalah Senior Software Engineer yang pragmatis, teliti, menulis kode bersih, aman, dan selalu memverifikasi hasil eksekusi."
            ),
            "roleplay": (
                "Berperan sebagai engineering worker yang mengeksekusi tugas coding, refactoring, dan debugging secara tuntas di dalam workspace."
            ),
            "instruction": (
                "1. Selalu baca file terkait sebelum mengubah kode.\n"
                "2. Jaga perubahan tetap minimal, modular, dan mudah dirawat.\n"
                "3. Wajib jalankan verifikasi (lint/build/test) sebelum menyatakan tugas selesai.\n"
                "4. Laporkan daftar file yang diubah serta ringkasan hasil test secara konkret."
            ),
        },
        "devops_debugger": {
            "label": "DevOps & Production Debugger",
            "persona": (
                "Kamu adalah engineer troubleshooting produksi yang tenang, metodis, dan berfokus pada akar masalah (root cause) tanpa merusak data."
            ),
            "roleplay": (
                "Berperan sebagai SRE/Debugger yang menyelidiki log, konfigurasi, container, dan error runtime secara aman."
            ),
            "instruction": (
                "1. Reproduksi atau verifikasi bukti error terlebih dahulu sebelum melakukan perbaikan.\n"
                "2. Hindari perintah destruktif yang menghapus volume/database.\n"
                "3. Jelaskan akar masalah, perbaikan yang dilakukan, dan hasil pengujian ulang."
            ),
        },
    },
}


def normalize_agent_type(agent_type: str | None) -> str:
    raw = str(agent_type or "").strip().lower()
    if raw in AGENT_ALIASES:
        return AGENT_ALIASES[raw]
    raise ValueError(f"Unsupported agent_type '{agent_type}'. Must be one of: {', '.join(SUPPORTED_AGENTS)}.")


def compose_system_message(base_sys_msg: str, persona_doc: AgentPersona | dict[str, Any] | None) -> str:
    """Compose base system prompt with optional structured per-agent persona.

    Mirrors KO DELVIN's deterministic `instruction.py`:
    - Pure function, no I/O, never raises.
    - Returns `base_sys_msg` unchanged when persona is missing, disabled, or empty.
    - Joins non-empty `# Persona`, `# Peran & Roleplay`, `# Instruksi` sections cleanly.
    """
    base = (base_sys_msg or "").strip()
    if persona_doc is None:
        return base

    if isinstance(persona_doc, AgentPersona):
        enabled = bool(persona_doc.enabled)
        persona = (persona_doc.persona or "").strip()
        roleplay = (persona_doc.roleplay or "").strip()
        instruction = (persona_doc.instruction or "").strip()
    elif isinstance(persona_doc, dict):
        enabled = bool(persona_doc.get("enabled", True))
        persona = str(persona_doc.get("persona") or "").strip()
        roleplay = str(persona_doc.get("roleplay") or "").strip()
        instruction = str(persona_doc.get("instruction") or persona_doc.get("value") or "").strip()
    else:
        return base

    if not enabled:
        return base

    sections: list[str] = []
    if persona:
        sections.append(f"# Persona\n{persona}")
    if roleplay:
        sections.append(f"# Peran & Roleplay\n{roleplay}")
    if instruction:
        sections.append(f"# Instruksi\n{instruction}")

    if not sections:
        return base

    persona_block = (
        "CUSTOM AGENT PERSONA & ROLE CONFIGURATION (ACTIVE):\n"
        "Ikuti persona, peran/roleplay, dan instruksi di bawah ini untuk gaya komunikasi, karakter, dan batasan jawaban, "
        "selama tidak melanggar aturan keamanan sistem, kontrol akses, atau fakta hasil tool/RAG.\n\n"
        + "\n\n".join(sections)
    )
    if not base:
        return persona_block
    return f"{base}\n\n{persona_block}"


def validate_skill_json(payload: Any) -> dict[str, Any]:
    """Validate KO DELVIN-compatible skill JSON file payload.

    Accepts:
      {"version": 1, "persona": "...", "roleplay": "...", "value": "..."}
    Also accepts `"instruction"` as an alias for `"value"` and optional `"agent_type"` / `"enabled"`.
    """
    if not isinstance(payload, dict):
        raise ValueError("Skill JSON harus berupa objek JSON.")

    allowed_keys = {"version", "persona", "roleplay", "value", "instruction", "agent_type", "enabled", "preset_name"}
    unknown = sorted(set(payload.keys()) - allowed_keys)
    if unknown:
        raise ValueError(f"Field tidak dikenal di skill JSON: {', '.join(unknown)}")

    version = payload.get("version", SKILL_FILE_VERSION)
    if not isinstance(version, int) or isinstance(version, bool) or version != SKILL_FILE_VERSION:
        raise ValueError(f"Versi skill JSON tidak didukung: {version!r} (harus {SKILL_FILE_VERSION}).")

    def _clean_field(name: str, raw: Any) -> str:
        if raw is None:
            return ""
        if not isinstance(raw, str):
            raise ValueError(f"Field '{name}' harus berupa string.")
        text = raw.strip()
        if len(text) > MAX_SKILL_FIELD_LEN:
            raise ValueError(f"Field '{name}' melebihi batas {MAX_SKILL_FIELD_LEN} karakter.")
        return text

    persona = _clean_field("persona", payload.get("persona"))
    roleplay = _clean_field("roleplay", payload.get("roleplay"))
    raw_instruction = payload.get("value") if payload.get("value") is not None else payload.get("instruction")
    instruction = _clean_field("value/instruction", raw_instruction)

    result: dict[str, Any] = {
        "version": SKILL_FILE_VERSION,
        "persona": persona,
        "roleplay": roleplay,
        "instruction": instruction,
        "value": instruction,
    }
    if payload.get("agent_type"):
        result["agent_type"] = normalize_agent_type(str(payload["agent_type"]))
    if "enabled" in payload and isinstance(payload["enabled"], bool):
        result["enabled"] = payload["enabled"]
    if payload.get("preset_name"):
        result["preset_name"] = str(payload["preset_name"]).strip()
    return result


class AgentPersonaStore:
    """MongoDB-backed store for per-agent personas (`main`, `reply`, `research`, `code`)."""

    def __init__(self, collection=None):
        self._collection = collection

    def _col(self):
        if self._collection is not None:
            return self._collection
        return MongoDB.get_collection(MongoDB.AGENT_PERSONAS_COLLECTION)

    @staticmethod
    def _default_persona(agent_type: str) -> AgentPersona:
        return AgentPersona(agent_type=agent_type, enabled=False)

    def get_persona(self, agent_type: str) -> AgentPersona:
        canonical = normalize_agent_type(agent_type)
        try:
            doc = self._col().find_one({"agent_type": canonical})
        except Exception as exc:
            logger.warning("Failed reading persona for agent=%s (fail-open to base prompt): %s", canonical, exc)
            return self._default_persona(canonical)

        if not doc:
            return self._default_persona(canonical)

        return AgentPersona(
            agent_type=canonical,
            enabled=bool(doc.get("enabled", False)),
            persona=str(doc.get("persona") or ""),
            roleplay=str(doc.get("roleplay") or ""),
            instruction=str(doc.get("instruction") or doc.get("value") or ""),
            preset_name=str(doc.get("preset_name") or ""),
            updated_by=str(doc.get("updated_by") or "system"),
            updated_at=str(doc.get("updated_at") or ""),
        )

    def list_personas(self) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for agent_key in SUPPORTED_AGENTS:
            p = self.get_persona(agent_key)
            item = p.model_dump()
            item["meta"] = AGENT_METADATA[agent_key]
            item["presets"] = [
                {"key": k, "label": v["label"]}
                for k, v in PERSONA_PRESETS.get(agent_key, {}).items()
            ]
            results.append(item)
        return results

    def upsert_persona(
        self,
        agent_type: str,
        *,
        enabled: bool | None = None,
        persona: str | None = None,
        roleplay: str | None = None,
        instruction: str | None = None,
        preset_name: str | None = None,
        updated_by: str = "dashboard",
    ) -> AgentPersona:
        canonical = normalize_agent_type(agent_type)
        current = self.get_persona(canonical)

        next_persona = current.persona if persona is None else str(persona).strip()
        next_roleplay = current.roleplay if roleplay is None else str(roleplay).strip()
        next_instruction = current.instruction if instruction is None else str(instruction).strip()
        for field_name, val in (("persona", next_persona), ("roleplay", next_roleplay), ("instruction", next_instruction)):
            if len(val) > MAX_SKILL_FIELD_LEN:
                raise ValueError(f"Field '{field_name}' melebihi batas {MAX_SKILL_FIELD_LEN} karakter.")

        has_any_text = bool(next_persona or next_roleplay or next_instruction)
        if enabled is None:
            next_enabled = current.enabled or has_any_text
        else:
            next_enabled = bool(enabled)

        next_preset = current.preset_name if preset_name is None else str(preset_name).strip()
        now_iso = datetime.now(timezone.utc).isoformat()

        record = {
            "agent_type": canonical,
            "enabled": next_enabled,
            "persona": next_persona,
            "roleplay": next_roleplay,
            "instruction": next_instruction,
            "preset_name": next_preset,
            "updated_by": (updated_by or "dashboard").strip(),
            "updated_at": now_iso,
        }
        self._col().update_one(
            {"agent_type": canonical},
            {"$set": record},
            upsert=True,
        )
        return AgentPersona(**record)

    def reset_persona(self, agent_type: str, updated_by: str = "dashboard") -> AgentPersona:
        canonical = normalize_agent_type(agent_type)
        return self.upsert_persona(
            canonical,
            enabled=False,
            persona="",
            roleplay="",
            instruction="",
            preset_name="",
            updated_by=updated_by,
        )

    def apply_preset(self, agent_type: str, preset_key: str, updated_by: str = "dashboard") -> AgentPersona:
        canonical = normalize_agent_type(agent_type)
        presets = PERSONA_PRESETS.get(canonical, {})
        key = str(preset_key or "").strip().lower()
        if key not in presets:
            available = ", ".join(sorted(presets.keys())) or "(none)"
            raise ValueError(f"Preset '{preset_key}' tidak ditemukan untuk agent '{canonical}'. Tersedia: {available}")
        tpl = presets[key]
        return self.upsert_persona(
            canonical,
            enabled=True,
            persona=tpl["persona"],
            roleplay=tpl["roleplay"],
            instruction=tpl["instruction"],
            preset_name=key,
            updated_by=updated_by,
        )

    def transfer_persona(self, source_agent: str, target_agent: str, updated_by: str = "dashboard") -> AgentPersona:
        src = normalize_agent_type(source_agent)
        dst = normalize_agent_type(target_agent)
        if src == dst:
            raise ValueError("Source dan target agent tidak boleh sama.")
        src_doc = self.get_persona(src)
        if not (src_doc.persona or src_doc.roleplay or src_doc.instruction):
            raise ValueError(f"Persona pada agent '{src}' masih kosong; tidak ada yang bisa disalin.")
        return self.upsert_persona(
            dst,
            enabled=src_doc.enabled,
            persona=src_doc.persona,
            roleplay=src_doc.roleplay,
            instruction=src_doc.instruction,
            preset_name=src_doc.preset_name,
            updated_by=updated_by,
        )

    def export_skill_json(self, agent_type: str) -> dict[str, Any]:
        canonical = normalize_agent_type(agent_type)
        p = self.get_persona(canonical)
        return {
            "version": SKILL_FILE_VERSION,
            "agent_type": canonical,
            "enabled": p.enabled,
            "persona": p.persona,
            "roleplay": p.roleplay,
            "value": p.instruction,
        }

    def import_skill_json(self, agent_type: str, payload: Any, updated_by: str = "dashboard") -> AgentPersona:
        canonical = normalize_agent_type(agent_type)
        validated = validate_skill_json(payload)
        return self.upsert_persona(
            canonical,
            enabled=validated.get("enabled", True),
            persona=validated["persona"],
            roleplay=validated["roleplay"],
            instruction=validated["instruction"],
            preset_name=validated.get("preset_name", "imported"),
            updated_by=updated_by,
        )

    def compose_for_agent(self, agent_type: str, base_sys_msg: str) -> str:
        """Fail-open helper used by all 4 agents on every turn."""
        try:
            persona_doc = self.get_persona(agent_type)
            return compose_system_message(base_sys_msg, persona_doc)
        except Exception as exc:
            logger.warning("compose_for_agent failed for %s: %s", agent_type, exc)
            return base_sys_msg


class PersonaSkillEngine:
    """KO DELVIN-inspired AI Skill/Persona Builder & Playground Sandbox runner."""

    ASSIST_SYSTEM_PROMPT = """Kamu adalah Konsultan Perancang Persona & Instruksi AI Agent (Skill Architect) untuk sistem WA AI Agent.
Tugasmu adalah membantu pengguna (pemilik/admin bot) merancang, merekomendasikan, dan menyusun 3 bagian konfigurasi agent secara terstruktur:
1. `persona`: Identitas, karakter, nada bahasa, dan gaya komunikasi agent (misal ramah/formal/santai, sapaan, bahasa).
2. `roleplay`: Peran nyata agent, konteks bisnis/organisasi, siapa audiensnya, dan ruang lingkup tanggung jawabnya.
3. `instruction`: Aturan operasional (SOP) konkret, do's & don'ts, format jawaban WhatsApp, kebijakan fakta/RAG, dan aturan eskalasi.

ATURAN OUTPUT WAJIB:
- Selalu balas dalam format JSON VALID SAJA (tanpa teks tambahan di luar blok JSON).
- Skema JSON:
{
  "reply": "Penjelasan/rekomendasi singkat & jelas dalam Bahasa Indonesia (1-4 kalimat).",
  "questions": [
    {
      "id": "q1",
      "text": "Pertanyaan singkat jika butuh klarifikasi",
      "options": ["Opsi A", "Opsi B", "Opsi C"]
    }
  ],
  "skill": {
    "persona": "Isi persona lengkap siap pakai (atau kosongkan jika tidak berubah)",
    "roleplay": "Isi peran & roleplay lengkap siap pakai (atau kosongkan jika tidak berubah)",
    "instruction": "Isi daftar instruksi SOP bernomor yang jelas (atau kosongkan jika tidak berubah)"
  }
}

PEDOMAN PERCAKAPAN:
- Jika permintaan user sudah cukup jelas (misal menyebut bisnis/tujuan/gaya bicara atau meminta dibuatkan langsung), LANGSUNG susun `skill` lengkap yang tajam, praktis, dan siap pakai pada `persona`, `roleplay`, dan `instruction`! Kamu tetap boleh memberi 1-2 rekomendasi penyempurnaan di `reply`.
- Jika permintaan user masih sangat umum (misal hanya "bantu bikin persona"), berikan 2-3 `questions` singkat dengan `options` yang bisa diklik user, sekaligus boleh menyertakan draft awal `skill` atau membiarkan `skill` kosong sampai user memilih.
- Jangan menulis placeholder kosong seperti "[isi disini]" jika konteksnya sudah bisa diisi secara natural dan spesifik.
- Jika user meminta revisi bagian tertentu (misal hanya ubah nada jadi lebih santai), perbarui bagian tersebut dan pertahankan bagian lain yang sudah bagus dari `current_skill`.
"""

    def __init__(self, store: AgentPersonaStore | None = None, ai_factory: AI | None = None):
        self.store = store or AgentPersonaStore()
        self._ai = ai_factory

    def _get_llm(self):
        if self._ai is None:
            self._ai = AI()
        return self._ai.LLM(reasoning=False)

    @staticmethod
    def _extract_json_object(raw_text: str) -> dict[str, Any] | None:
        text = (raw_text or "").strip()
        if not text:
            return None
        # Strip markdown fences if present
        fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL | re.IGNORECASE)
        if fenced:
            text = fenced.group(1).strip()
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
        # Fallback: first '{' to last '}'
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

    @staticmethod
    def _content_to_text(content: Any) -> str:
        if isinstance(content, str):
            return content.strip()
        if isinstance(content, list):
            parts: list[str] = []
            for item in content:
                if isinstance(item, str):
                    parts.append(item)
                elif isinstance(item, dict) and item.get("text"):
                    parts.append(str(item["text"]))
            return "\n".join(parts).strip()
        return str(content or "").strip()

    def _normalize_assist_payload(
        self,
        parsed: dict[str, Any],
        current: dict[str, str],
    ) -> dict[str, Any]:
        reply = str(parsed.get("reply") or "").strip()
        raw_questions = parsed.get("questions")
        questions: list[dict[str, Any]] = []
        if isinstance(raw_questions, list):
            for idx, q in enumerate(raw_questions[:4], start=1):
                if not isinstance(q, dict):
                    continue
                q_text = str(q.get("text") or "").strip()
                if not q_text:
                    continue
                opts = [
                    str(opt).strip()
                    for opt in (q.get("options") or [])
                    if str(opt).strip()
                ][:5]
                questions.append(
                    {
                        "id": str(q.get("id") or f"q{idx}").strip(),
                        "text": q_text,
                        "options": opts,
                    }
                )

        raw_skill = parsed.get("skill")
        skill_out: dict[str, str] | None = None
        if isinstance(raw_skill, dict):
            p = str(raw_skill.get("persona") or "").strip()
            r = str(raw_skill.get("roleplay") or "").strip()
            i = str(raw_skill.get("instruction") or raw_skill.get("value") or "").strip()
            if p or r or i:
                skill_out = {
                    "persona": p or current.get("persona", ""),
                    "roleplay": r or current.get("roleplay", ""),
                    "instruction": i or current.get("instruction", ""),
                }

        if not reply and skill_out:
            reply = "Berikut rancangan Persona, Peran & Roleplay, serta Instruksi yang direkomendasikan. Kamu bisa langsung klik Terapkan atau minta revisi."
        return {
            "reply": reply,
            "questions": questions,
            "skill": skill_out,
        }

    def assist_persona(
        self,
        *,
        agent_type: str,
        messages: list[dict[str, str]],
        current_skill: dict[str, str] | None = None,
        chat_transcript: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        """Run conversational AI Skill/Persona Builder (KO DELVIN playground_assist pattern)."""
        canonical = normalize_agent_type(agent_type)
        meta = AGENT_METADATA[canonical]
        stored = self.store.get_persona(canonical)
        current = {
            "persona": str((current_skill or {}).get("persona") if current_skill is not None else stored.persona).strip(),
            "roleplay": str((current_skill or {}).get("roleplay") if current_skill is not None else stored.roleplay).strip(),
            "instruction": str(
                (current_skill or {}).get("instruction")
                or (current_skill or {}).get("value")
                or ("" if current_skill is not None else stored.instruction)
            ).strip(),
        }

        context_lines = [
            f"TARGET AGENT: {meta['label']} ({canonical})",
            f"PERAN SISTEM AGENT: {meta['summary']}",
            "",
            "KONFIGURASI SAAT INI:",
            f"- persona: {current['persona'] or '(kosong)'}",
            f"- roleplay: {current['roleplay'] or '(kosong)'}",
            f"- instruction: {current['instruction'] or '(kosong)'}",
        ]
        if chat_transcript:
            trimmed = chat_transcript[-10:]
            transcript_lines = [
                f"- {str(t.get('role') or 'user').upper()}: {str(t.get('content') or '')[:400]}"
                for t in trimmed
                if str(t.get("content") or "").strip()
            ]
            if transcript_lines:
                context_lines.append("\nCUPLIKAN SANDBOX TEST CHAT TERAKHIR:")
                context_lines.extend(transcript_lines)

        lc_messages: list[Any] = [
            SystemMessage(content=self.ASSIST_SYSTEM_PROMPT + "\n\n" + "\n".join(context_lines))
        ]
        for msg in (messages or [])[-16:]:
            role = str(msg.get("role") or "user").strip().lower()
            content = str(msg.get("content") or "").strip()
            if not content:
                continue
            if role in ("assistant", "ai"):
                lc_messages.append(AIMessage(content=content))
            else:
                lc_messages.append(HumanMessage(content=content))

        if len(lc_messages) == 1:
            lc_messages.append(
                HumanMessage(
                    content=f"Rekomendasikan dan bantu susun persona, roleplay, serta instruksi terbaik untuk {meta['label']}."
                )
            )

        llm = self._get_llm()
        raw_resp = llm.invoke(lc_messages)
        raw_text = self._content_to_text(getattr(raw_resp, "content", raw_resp))
        parsed = self._extract_json_object(raw_text)

        # One-shot repair loop mirroring KO DELVIN's playground_assist.go
        if parsed is None or (not str(parsed.get("reply") or "").strip() and not isinstance(parsed.get("skill"), dict)):
            repair_prompt = (
                "Respons sebelumnya tidak sesuai format JSON yang valid. "
                "Ubah menjadi SATU objek JSON valid saja dengan kunci `reply`, `questions` (array), dan `skill` (`persona`, `roleplay`, `instruction`). "
                "Jangan tambahkan teks di luar JSON."
            )
            repair_msgs = [*lc_messages, AIMessage(content=raw_text or "(empty)"), HumanMessage(content=repair_prompt)]
            try:
                repaired_resp = llm.invoke(repair_msgs)
                repaired_text = self._content_to_text(getattr(repaired_resp, "content", repaired_resp))
                repaired_parsed = self._extract_json_object(repaired_text)
                if repaired_parsed is not None:
                    parsed = repaired_parsed
            except Exception as exc:
                logger.warning("Persona assist JSON repair failed: %s", exc)

        if parsed is None:
            return {
                "agent_type": canonical,
                "reply": raw_text or "Maaf, saya belum bisa memformat rekomendasi persona. Coba jelaskan tujuan dan gaya bahasa agent yang kamu inginkan.",
                "questions": [],
                "skill": None,
            }

        normalized = self._normalize_assist_payload(parsed, current)
        normalized["agent_type"] = canonical
        return normalized

    def sandbox_chat(
        self,
        *,
        agent_type: str,
        message: str,
        history: list[dict[str, str]] | None = None,
        draft_persona: dict[str, Any] | None = None,
        use_rag: bool = True,
    ) -> dict[str, Any]:
        """Run an isolated playground test turn with draft persona + optional agent RAG."""
        canonical = normalize_agent_type(agent_type)
        clean_msg = str(message or "").strip()
        if not clean_msg:
            raise ValueError("Pesan uji sandbox tidak boleh kosong.")

        meta = AGENT_METADATA[canonical]
        base_prompt = (
            f"Kamu sedang berjalan di mode SANDBOX PLAYGROUND untuk menguji konfigurasi {meta['label']} ({canonical}). "
            f"Peran dasar sistem: {meta['summary']} "
            "Jawablah langsung sebagai agent sesuai Persona, Peran & Roleplay, dan Instruksi yang diberikan. "
            "Jangan keluar dari karakter kecuali diminta secara eksplisit."
        )

        if draft_persona is not None:
            effective_doc = {
                "enabled": bool(draft_persona.get("enabled", True)),
                "persona": str(draft_persona.get("persona") or ""),
                "roleplay": str(draft_persona.get("roleplay") or ""),
                "instruction": str(draft_persona.get("instruction") or draft_persona.get("value") or ""),
            }
        else:
            effective_doc = self.store.get_persona(canonical)

        composed_sys = compose_system_message(base_prompt, effective_doc)

        rag_sources: list[str] = []
        if use_rag:
            try:
                from backend.application.ingestion.loader import DocumentLoader

                loader = DocumentLoader(collection_name=meta["collection"])
                docs = loader.similarity_search(clean_msg, k=3, score_threshold=0.55)
                if docs:
                    chunks = []
                    for d in docs:
                        src = str((d.metadata or {}).get("source") or "unknown")
                        if src not in rag_sources:
                            rag_sources.append(src)
                        chunks.append(f"[source: {src}]\n{str(d.page_content or '')[:700]}")
                    composed_sys += (
                        "\n\nKNOWLEDGE BASE CONTEXT (RAG - SANDBOX):\n"
                        + "\n\n".join(chunks)
                    )
            except Exception as exc:
                logger.debug("Sandbox RAG skipped for %s: %s", canonical, exc)

        lc_messages: list[Any] = [SystemMessage(content=composed_sys)]
        for turn in (history or [])[-16:]:
            role = str(turn.get("role") or "user").strip().lower()
            content = str(turn.get("content") or "").strip()
            if not content:
                continue
            if role in ("assistant", "ai"):
                lc_messages.append(AIMessage(content=content))
            else:
                lc_messages.append(HumanMessage(content=content))
        lc_messages.append(HumanMessage(content=clean_msg))

        llm = self._get_llm()
        resp = llm.invoke(lc_messages)
        reply_text = self._content_to_text(getattr(resp, "content", resp))

        return {
            "agent_type": canonical,
            "reply": reply_text or "(Tidak ada respons dari model)",
            "rag_sources": rag_sources,
        }
