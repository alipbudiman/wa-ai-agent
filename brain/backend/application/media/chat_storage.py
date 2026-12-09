"""Isolated Per-Chat File & Media Storage with Security Validation, Vision/Document Inspection & Send-Back.

Implements nodes `n24["store image / file send to chat_storage"]` and
`n25["send file from chat_storage"]` of the Reply Agent v2 workflow:
- Per-chat isolated directory: `playground/chat_storage/<sha256(norm_chat_id)[:16]>/`
- Strict validation before storage:
  * Size cap (default 20MB, env `CHAT_STORAGE_MAX_BYTES`)
  * Executable/script blocklist + magic-bytes rejection (blocks renamed PE/ELF binaries!)
  * Extension & MIME allowlist (images, office/text documents, audio/video)
  * SHA-256 deduplication per chat
- Automatic Vision LLM analysis (`MediaProcessingService.ocr_image`) for images
  and document text extraction (`read_document`) for PDF/DOCX/TXT/CSV.
- Strictly chat-scoped `send_file_from_chat_storage` so a guest can ONLY retrieve
  or receive back files belonging to their own chat.
"""

from __future__ import annotations

import hashlib
import logging
import mimetypes
import os
import re
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

from backend.application.ai.memory.conversation_memory import normalize_identifier
from backend.application.media.stt_ocr import MediaProcessingService
from backend.infrastructure.database.database import MongoDB
from config.config import BASE_DIR

logger = logging.getLogger("uvicorn.error")

DEFAULT_MAX_FILE_BYTES = int(os.getenv("CHAT_STORAGE_MAX_BYTES", str(20 * 1024 * 1024)))  # 20 MB

ALLOWED_EXTENSIONS: dict[str, str] = {
    # Images
    ".jpg": "image",
    ".jpeg": "image",
    ".png": "image",
    ".webp": "image",
    ".gif": "image",
    ".bmp": "image",
    # Documents
    ".pdf": "document",
    ".docx": "document",
    ".xlsx": "document",
    ".pptx": "document",
    ".txt": "document",
    ".md": "document",
    ".csv": "document",
    ".json": "document",
    # Audio / Video
    ".ogg": "audio",
    ".mp3": "audio",
    ".m4a": "audio",
    ".wav": "audio",
    ".mp4": "video",
}

BLOCKED_EXTENSIONS: set[str] = {
    ".exe", ".msi", ".bat", ".cmd", ".ps1", ".sh", ".bash", ".zsh",
    ".dll", ".so", ".dylib", ".vbs", ".js", ".jse", ".scr", ".com",
    ".pif", ".hta", ".jar", ".apk", ".reg", ".php", ".py",
}

INCOMING_MEDIA_PATTERN = re.compile(r"\[incoming_media:\s*([^\]]+)\]", flags=re.IGNORECASE)


class SendFileFromChatStorageInput(BaseModel):
    file_id: str = Field(
        description="ID file dari chat_storage (misal 'cs_abc12345') yang ingin dikirim kembali ke user."
    )
    caption: str = Field(
        default="",
        description="Caption opsional yang menyertai file/gambar saat dikirim ke WhatsApp user.",
    )


def parse_incoming_media_markers(text: str) -> list[dict[str, str]]:
    """Extract `[incoming_media: kind=... | path=... | mime=...]` descriptors from Go media prompts."""
    found: list[dict[str, str]] = []
    for match in INCOMING_MEDIA_PATTERN.finditer(str(text or "")):
        body = match.group(1)
        entry: dict[str, str] = {}
        for part in body.split("|"):
            if "=" not in part:
                continue
            k, v = part.split("=", 1)
            entry[k.strip().lower()] = v.strip()
        if entry.get("path"):
            found.append(entry)
    return found


def strip_incoming_media_markers(text: str) -> str:
    """Remove raw `[incoming_media: ...]` technical tag for clean user-facing message text."""
    return re.sub(r"\s*\[incoming_media:[^\]]+\]\s*", " ", str(text or ""), flags=re.IGNORECASE).strip()


def _sanitize_filename(name: str, fallback_ext: str = ".bin") -> str:
    base = Path(str(name or "file")).name
    stem = re.sub(r"[^a-zA-Z0-9._-]+", "_", Path(base).stem).strip("._-") or "file"
    ext = Path(base).suffix.lower() or fallback_ext.lower()
    return f"{stem[:64]}{ext}"


def _inspect_magic_bytes(header: bytes, ext: str) -> tuple[bool, str]:
    """Verify file header does not contain executable binaries and matches expected magic bytes."""
    if not header:
        return False, "File kosong (0 bytes)."
    # Block PE (Windows EXE/DLL), ELF (Linux binary), Mach-O, and shell shebangs
    if header.startswith(b"MZ"):
        return False, "File terdeteksi sebagai executable Windows (MZ/PE) dan ditolak."
    if header.startswith(b"\x7fELF"):
        return False, "File terdeteksi sebagai executable Linux (ELF) dan ditolak."
    if header[:4] in (b"\xfe\xed\xfa\xce", b"\xfe\xed\xfa\xcf", b"\xca\xfe\xba\xbe"):
        return False, "File terdeteksi sebagai binary Mach-O/Java class dan ditolak."
    if header.startswith(b"#!") and ext not in {".txt", ".md"}:
        return False, "File terdeteksi sebagai script executable (#!) dan ditolak."

    # Validate strict signatures for binary image/PDF formats
    if ext in {".jpg", ".jpeg"} and not header.startswith(b"\xff\xd8\xff"):
        return False, "Header file tidak cocok dengan format JPEG."
    if ext == ".png" and not header.startswith(b"\x89PNG\r\n\x1a\n"):
        return False, "Header file tidak cocok dengan format PNG."
    if ext == ".gif" and not (header.startswith(b"GIF87a") or header.startswith(b"GIF89a")):
        return False, "Header file tidak cocok dengan format GIF."
    if ext == ".webp" and not (header.startswith(b"RIFF") and b"WEBP" in header[:16]):
        return False, "Header file tidak cocok dengan format WEBP."
    if ext == ".pdf" and not header.lstrip().startswith(b"%PDF-"):
        return False, "Header file tidak cocok dengan format PDF."
    if ext in {".docx", ".xlsx", ".pptx"} and not header.startswith(b"PK\x03\x04"):
        return False, f"Header file tidak cocok dengan format Office ({ext})."
    return True, "ok"


class IsolatedChatStorage:
    """Secure, per-chat isolated file storage + Vision/Document inspection."""

    COLLECTION_NAME = MongoDB.REPLY_CHAT_STORAGE_COLLECTION

    def __init__(
        self,
        *,
        db_getter: Optional[Callable[[str], Any]] = None,
        storage_root: Optional[Path] = None,
        allowed_source_roots: Optional[list[Path]] = None,
        media_service: Optional[MediaProcessingService] = None,
        max_bytes: int = DEFAULT_MAX_FILE_BYTES,
    ):
        self._db_getter = db_getter or MongoDB.get_collection
        self._storage_root = (storage_root or Path(BASE_DIR, "playground", "chat_storage")).resolve()
        self._storage_root.mkdir(parents=True, exist_ok=True)
        self._allowed_source_roots = [
            p.resolve()
            for p in (
                allowed_source_roots
                or [
                    Path(BASE_DIR, "playground"),
                    Path(BASE_DIR, "uploads"),
                ]
            )
        ]
        self._media_service = media_service
        self._max_bytes = max_bytes

    def _col(self):
        return self._db_getter(self.COLLECTION_NAME)

    @staticmethod
    def _norm_chat(chat_id: str) -> str:
        return normalize_identifier(chat_id) or str(chat_id or "unknown").strip()

    def _chat_dir(self, chat_id: str) -> Path:
        norm = self._norm_chat(chat_id)
        digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]
        target = (self._storage_root / digest).resolve()
        # Confinement check
        target.relative_to(self._storage_root)
        target.mkdir(parents=True, exist_ok=True)
        return target

    def _resolve_source_path(self, raw_path: str) -> Path:
        candidate = Path(str(raw_path or "").strip())
        if not candidate.is_absolute():
            candidate = (Path(BASE_DIR) / candidate).resolve()
        else:
            candidate = candidate.resolve()

        if candidate.is_symlink():
            raise ValueError("Symlink tidak diizinkan demi keamanan.")

        for root in self._allowed_source_roots:
            try:
                candidate.relative_to(root)
                if not candidate.is_file():
                    raise FileNotFoundError(f"File sumber tidak ditemukan: {raw_path}")
                return candidate
            except ValueError:
                continue
        raise ValueError(f"Path sumber '{raw_path}' berada di luar direktori yang diizinkan.")

    def _inspect_media_content(self, stored_path: Path, kind: str) -> str:
        svc = self._media_service
        if svc is None:
            try:
                svc = MediaProcessingService()
                self._media_service = svc
            except Exception:
                return ""
        try:
            if kind == "image":
                res = svc.ocr_image(str(stored_path))
                if isinstance(res, dict) and res.get("success") and res.get("text"):
                    engine = res.get("engine") or "vision"
                    return f"[{engine}] {str(res['text']).strip()[:1800]}"
            elif kind == "document":
                res = svc.read_document(str(stored_path))
                if isinstance(res, dict) and res.get("success") and res.get("text"):
                    return str(res["text"]).strip()[:2000]
        except Exception as exc:
            logger.debug("IsolatedChatStorage media inspection skipped for %s: %s", stored_path, exc)
        return ""

    def store_incoming_file(
        self,
        *,
        chat_id: str,
        source_path: str,
        kind_hint: str = "",
        mime_type: str = "",
        original_name: str = "",
        caption: str = "",
        run_inspection: bool = True,
    ) -> dict[str, Any]:
        """Validate, isolate, deduplicate, store, and optionally inspect (Vision/OCR/Doc) an incoming file."""
        src = self._resolve_source_path(source_path)
        size_bytes = src.stat().st_size
        if size_bytes <= 0:
            raise ValueError("File kosong tidak dapat disimpan.")
        if size_bytes > self._max_bytes:
            raise ValueError(
                f"Ukuran file ({size_bytes} bytes) melebihi batas maksimal ({self._max_bytes} bytes)."
            )

        ext = src.suffix.lower()
        if not ext and original_name:
            ext = Path(original_name).suffix.lower()
        if ext in BLOCKED_EXTENSIONS:
            raise ValueError(f"Ekstensi file '{ext}' diblokir demi keamanan.")
        if ext not in ALLOWED_EXTENSIONS:
            raise ValueError(f"Ekstensi file '{ext or '(tanpa ekstensi)'}' tidak didukung oleh chat_storage.")

        with open(src, "rb") as fh:
            header = fh.read(64)
        ok_magic, reason = _inspect_magic_bytes(header, ext)
        if not ok_magic:
            raise ValueError(reason)

        sha256 = hashlib.sha256(src.read_bytes()).hexdigest()
        norm_chat = self._norm_chat(chat_id)

        # Deduplicate per chat
        try:
            existing = self._col().find_one(
                {"normalized_chat_id": norm_chat, "sha256": sha256},
                {"_id": 0},
            )
            if isinstance(existing, dict) and existing.get("stored_path") and Path(existing["stored_path"]).is_file():
                return existing
        except Exception as exc:
            logger.debug("IsolatedChatStorage dedup lookup skipped: %s", exc)

        file_id = f"cs_{uuid.uuid4().hex[:10]}"
        safe_name = _sanitize_filename(original_name or src.name, fallback_ext=ext)
        dest_dir = self._chat_dir(chat_id)
        dest_path = (dest_dir / f"{file_id}_{safe_name}").resolve()
        dest_path.relative_to(dest_dir)  # double confinement check
        shutil.copy2(src, dest_path)

        kind = (kind_hint or "").strip().lower() or ALLOWED_EXTENSIONS.get(ext, "document")
        resolved_mime = (mime_type or "").strip() or mimetypes.guess_type(str(dest_path))[0] or "application/octet-stream"
        vision_summary = self._inspect_media_content(dest_path, kind) if run_inspection else ""

        # Store relative-to-repo path when inside BASE_DIR so Go /v1/message/send-file finds it cleanly in Docker too
        try:
            rel_path = dest_path.relative_to(Path(BASE_DIR).resolve()).as_posix()
        except ValueError:
            rel_path = str(dest_path)

        record = {
            "file_id": file_id,
            "chat_id": str(chat_id).strip(),
            "normalized_chat_id": norm_chat,
            "original_name": safe_name,
            "stored_path": str(dest_path),
            "relative_path": rel_path,
            "kind": kind,
            "mime_type": resolved_mime,
            "size_bytes": size_bytes,
            "sha256": sha256,
            "caption": str(caption or "").strip()[:500],
            "vision_summary": vision_summary,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        try:
            self._col().insert_one(dict(record))
        except Exception as exc:
            logger.warning("IsolatedChatStorage DB insert failed for %s: %s", file_id, exc)
        return record

    def list_chat_files(self, chat_id: str, *, limit: int = 20) -> list[dict[str, Any]]:
        norm_chat = self._norm_chat(chat_id)
        try:
            cursor = self._col().find({"normalized_chat_id": norm_chat}, {"_id": 0})
            if isinstance(cursor, list):
                return sorted(cursor, key=lambda d: str(d.get("created_at") or ""), reverse=True)[:limit]
            if hasattr(cursor, "sort"):
                cursor = cursor.sort("created_at", -1)
            if hasattr(cursor, "limit"):
                cursor = cursor.limit(limit)
            return list(cursor)
        except Exception as exc:
            logger.debug("IsolatedChatStorage.list_chat_files failed for %s: %s", norm_chat, exc)
            return []

    def get_chat_file(self, chat_id: str, file_id: str) -> dict[str, Any] | None:
        """Strictly chat-scoped lookup: prevents cross-chat file access."""
        norm_chat = self._norm_chat(chat_id)
        clean_id = str(file_id or "").strip()
        if not clean_id:
            return None
        try:
            doc = self._col().find_one(
                {"normalized_chat_id": norm_chat, "file_id": clean_id},
                {"_id": 0},
            )
            if isinstance(doc, dict):
                return doc
        except Exception as exc:
            logger.debug("IsolatedChatStorage.get_chat_file failed: %s", exc)
        return None

    def resolve_file_paths_for_chat(self, chat_id: str, file_ids: list[str]) -> list[str]:
        paths: list[str] = []
        for fid in file_ids or []:
            doc = self.get_chat_file(chat_id, fid)
            if not doc:
                continue
            path_str = doc.get("relative_path") or doc.get("stored_path")
            if path_str and (Path(doc.get("stored_path", "")).is_file() or Path(BASE_DIR, path_str).is_file()):
                paths.append(path_str)
        return paths

    def make_list_files_tool(self, chat_id: str) -> StructuredTool:
        def _list() -> str:
            files = self.list_chat_files(chat_id, limit=15)
            if not files:
                return "Belum ada file atau gambar yang tersimpan di chat_storage untuk percakapan ini."
            lines = []
            for f in files:
                summary_snip = (f.get("vision_summary") or "")[:140]
                lines.append(
                    f"- file_id={f['file_id']} | kind={f.get('kind')} | name={f.get('original_name')} | "
                    f"size={f.get('size_bytes')}B | ringkasan={summary_snip or '-'}"
                )
            return "\n".join(lines)

        return StructuredTool.from_function(
            func=_list,
            name="list_chat_storage_files",
            description=(
                "Lihat daftar file, foto, atau dokumen yang pernah dikirim oleh user ini dan tersimpan "
                "di isolated chat_storage percakapan ini (beserta file_id dan ringkasan Vision/isinya)."
            ),
        )

    def make_send_file_tool(self, chat_id: str, wa_integration: Any) -> StructuredTool:
        def _send(file_id: str, caption: str = "") -> dict[str, Any]:
            doc = self.get_chat_file(chat_id, file_id)
            if not doc:
                return {
                    "success": False,
                    "message": f"File '{file_id}' tidak ditemukan di chat_storage percakapan ini.",
                }
            file_path = doc.get("relative_path") or doc.get("stored_path")
            if wa_integration is None:
                return {"success": False, "message": "WhatsApp integration tidak tersedia."}
            res = wa_integration.request_send_file(
                chat_id,
                file_path,
                caption=caption or "",
                sender=chat_id,
                hitl=False,
            )
            ok = bool(getattr(res, "success", False))
            return {
                "success": ok,
                "file_id": file_id,
                "file_name": doc.get("original_name"),
                "message": getattr(res, "message", "sent" if ok else "failed"),
            }

        return StructuredTool.from_function(
            func=_send,
            name="send_file_from_chat_storage",
            description=(
                "Kirim kembali file, gambar, atau dokumen yang sudah pernah diterima & disimpan di chat_storage "
                "milik percakapan ini ke user (misal saat user minta kirim ulang fotonya atau dokumennya)."
            ),
            args_schema=SendFileFromChatStorageInput,
        )
