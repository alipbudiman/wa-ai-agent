"""Multimodal Media Processing Service: Audio STT, LLM Vision + OCR, and Document Reader.

Reads ``Config().get_bot_behavior_config()`` (Dashboard #12):
- ``stt_mode``: ``"local"`` (default, ``faster-whisper`` / whisper CLI) or ``"api"``
  (OpenAI Whisper API / Google Gemini Audio, with automatic fallback to local).
- ``ocr_vision_mode``:
  * ``"auto"`` / ``"local"`` / ``"api"``: tries **Active LLM Vision FIRST**
    (including local Ollama vision models such as ``deepseek-v4.1-flash``,
    ``gemma3``, ``qwen2.5vl``, ``llama3.2-vision``, as well as OpenAI, Gemini,
    Anthropic, OpenRouter, NVIDIA), with automatic fallback to local Tesseract OCR
    when the active model is text-only or unreachable.
  * ``"tesseract"``: local Tesseract OCR text-only without invoking LLM Vision.

Also supports unified document reading (PDF, DOCX, XLSX, PPTX, TXT, MD, CSV, JSON,
code files) with automatic Vision/OCR fallback for scanned image-only PDFs.
"""

from __future__ import annotations

import base64
import logging
import mimetypes
import os
import re
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any, Optional

import numpy as np
import requests
from langchain_core.messages import HumanMessage
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

from backend.application.ai.ai import AI
from config.config import BASE_DIR, Config

logger = logging.getLogger("uvicorn.error")

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tiff", ".tif"}
TEXT_EXTENSIONS = {
    ".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".jsonl", ".xml",
    ".yaml", ".yml", ".ini", ".cfg", ".conf", ".log", ".html", ".htm",
    ".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".java", ".c", ".cpp",
    ".h", ".rs", ".rb", ".php", ".sh", ".sql", ".css", ".env",
}
MAX_DOCUMENT_CHARS = 12000


class TranscribeAudioInput(BaseModel):
    file_path: str = Field(description="Path to audio/voice note file inside playground/. Required.")
    language: str | None = Field(default=None, description="Optional ISO language code (e.g. 'id', 'en').")


class OCRImageInput(BaseModel):
    file_path: str = Field(description="Path to image file inside playground/ or uploads/. Required.")
    prompt: str | None = Field(
        default=None,
        description="Optional visual question or extraction instruction for Vision LLM (default describes key visual content and extracts all visible text).",
    )


class ReadDocumentInput(BaseModel):
    file_path: str = Field(description="Path to document/text/image file inside playground/ or uploads/. Required.")
    prompt: str | None = Field(
        default=None,
        description="Optional focus question/instruction (used for images or scanned PDFs via Vision LLM).",
    )


def _resolve_media_file(raw_path: str) -> Path:
    allowed_roots = [
        Path(BASE_DIR, "playground").resolve(),
        Path(BASE_DIR, "uploads").resolve(),
    ]
    candidate = Path(raw_path)
    if not candidate.is_absolute():
        candidate = (Path(BASE_DIR) / candidate).resolve()
    else:
        candidate = candidate.resolve()

    in_allowed = False
    for root in allowed_roots:
        try:
            candidate.relative_to(root)
            in_allowed = True
            break
        except ValueError:
            continue
    if not in_allowed:
        raise ValueError("File must reside inside playground/ or uploads/ directory.")
    if not candidate.is_file():
        raise FileNotFoundError(f"File not found: {raw_path}")
    return candidate


def _strip_think_tags(text: str) -> str:
    cleaned = re.sub(r"<think>.*?</think>", "", str(text or ""), flags=re.DOTALL | re.IGNORECASE)
    return cleaned.strip()


def _content_to_text(content: Any) -> str:
    if isinstance(content, str):
        return _strip_think_tags(content)
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("text"):
                parts.append(str(item["text"]))
        return _strip_think_tags("\n".join(parts))
    return _strip_think_tags(str(content or ""))


class MediaProcessingService:
    _whisper_model = None

    def __init__(self, *, config: Config | None = None, ai: AI | None = None):
        self._config = config
        self._ai = ai

    @property
    def config(self) -> Config:
        if self._config is None:
            self._config = Config()
        return self._config

    @property
    def ai(self) -> AI:
        if self._ai is None:
            self._ai = AI()
        return self._ai

    # ------------------------------------------------------------------
    # Audio-to-Text (STT)
    # ------------------------------------------------------------------

    @staticmethod
    def _decode_audio_to_float32_pcm(audio_path: Path) -> Optional[np.ndarray]:
        """Decode any audio format (WhatsApp OGG/Opus, MP3, M4A, WAV) to 16kHz mono float32 PCM via ffmpeg."""
        ffmpeg_bin = shutil.which("ffmpeg")
        if not ffmpeg_bin:
            return None
        proc = subprocess.run(
            [
                ffmpeg_bin,
                "-nostdin",
                "-threads", "0",
                "-i", str(audio_path),
                "-f", "f32le",
                "-ac", "1",
                "-acodec", "pcm_f32le",
                "-ar", "16000",
                "pipe:1",
            ],
            capture_output=True,
            timeout=60,
        )
        if proc.returncode != 0 or not proc.stdout:
            err_tail = (proc.stderr or b"").decode("utf-8", errors="ignore")[-300:]
            logger.warning("ffmpeg audio decode failed for %s: %s", audio_path, err_tail)
            return None
        return np.frombuffer(proc.stdout, dtype=np.float32)

    def _transcribe_local(self, audio_path: Path, language: str | None = None) -> tuple[str, str]:
        fw_installed = False
        fw_error: Exception | None = None
        try:
            from faster_whisper import WhisperModel  # type: ignore

            fw_installed = True
            if MediaProcessingService._whisper_model is None:
                model_size = os.getenv("LOCAL_WHISPER_MODEL", "base")
                MediaProcessingService._whisper_model = WhisperModel(
                    model_size,
                    device=os.getenv("LOCAL_WHISPER_DEVICE", "cpu"),
                    compute_type=os.getenv("LOCAL_WHISPER_COMPUTE", "int8"),
                )
            audio_input = self._decode_audio_to_float32_pcm(audio_path)
            if audio_input is None:
                audio_input = str(audio_path)

            segments, _ = MediaProcessingService._whisper_model.transcribe(
                audio_input,
                language=language or None,
                vad_filter=True,
            )
            text = " ".join(seg.text.strip() for seg in segments if seg.text).strip()
            if not text:
                segments, _ = MediaProcessingService._whisper_model.transcribe(
                    audio_input,
                    language=language or None,
                    vad_filter=False,
                )
                text = " ".join(seg.text.strip() for seg in segments if seg.text).strip()
            if text:
                return text, "local:faster-whisper"
            return "[No speech detected in audio]", "local:faster-whisper"
        except ImportError:
            logger.debug("faster-whisper not installed; checking local whisper CLI fallback")
        except Exception as exc:
            fw_error = exc
            logger.warning("faster-whisper transcription failed: %s", exc)

        try:
            cmd = [
                "whisper",
                str(audio_path),
                "--model", os.getenv("LOCAL_WHISPER_MODEL", "base"),
                "--output_format", "txt",
                "--output_dir", str(audio_path.parent),
            ]
            if language:
                cmd.extend(["--language", language])
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            txt_file = audio_path.with_suffix(".txt")
            if proc.returncode == 0 and txt_file.is_file():
                text = txt_file.read_text(encoding="utf-8", errors="ignore").strip()
                txt_file.unlink(missing_ok=True)
                if text:
                    return text, "local:whisper-cli"
        except Exception as exc:
            logger.debug("whisper CLI fallback unavailable: %s", exc)

        if fw_installed and fw_error is not None:
            raise RuntimeError(f"Local faster-whisper transcription error: {fw_error}")

        raise RuntimeError(
            "Local STT engine unavailable. Install `faster-whisper` or switch STT mode to `api` via Dashboard #12."
        )

    def _transcribe_api(self, audio_path: Path, language: str | None = None) -> tuple[str, str]:
        try:
            openai_cfg = self.config.get_openai_config()
            if openai_cfg and (openai_cfg.api_key or "").strip():
                openai_base = (getattr(openai_cfg, "base_url", "") or "https://api.openai.com/v1").strip().rstrip("/")
                url = f"{openai_base}/audio/transcriptions"
                headers = {"Authorization": f"Bearer {openai_cfg.api_key.strip()}"}
                data = {"model": os.getenv("OPENAI_STT_MODEL", "whisper-1")}
                if language:
                    data["language"] = language
                with open(audio_path, "rb") as fh:
                    resp = requests.post(
                        url,
                        headers=headers,
                        data=data,
                        files={"file": (audio_path.name, fh)},
                        timeout=90,
                    )
                resp.raise_for_status()
                text = str(resp.json().get("text") or "").strip()
                if text:
                    return text, "api:openai-whisper"
        except Exception as exc:
            logger.warning("OpenAI Whisper API failed: %s", exc)

        try:
            google_cfg = self.config.get_google_config()
            if google_cfg and (google_cfg.api_key or "").strip():
                from google import genai  # type: ignore
                from google.genai import types as genai_types  # type: ignore

                mime_type = mimetypes.guess_type(str(audio_path))[0] or "audio/ogg"
                client = genai.Client(api_key=google_cfg.api_key.strip())
                model_name = (google_cfg.model or "").strip() or os.getenv("GEMINI_STT_MODEL", "gemini-2.5-flash")
                prompt = "Transcribe this audio verbatim. Return only the spoken text without commentary."
                if language:
                    prompt += f" Primary language hint: {language}."
                resp = client.models.generate_content(
                    model=model_name,
                    contents=[
                        prompt,
                        genai_types.Part.from_bytes(data=audio_path.read_bytes(), mime_type=mime_type),
                    ],
                )
                text = str(getattr(resp, "text", "") or "").strip()
                if text:
                    return text, f"api:gemini-audio({model_name})"
        except Exception as exc:
            logger.warning("Gemini Audio API failed: %s", exc)

        raise RuntimeError("API STT providers unavailable")

    def transcribe_audio(self, file_path: str, language: str | None = None) -> dict:
        try:
            audio_path = _resolve_media_file(file_path)
        except Exception as exc:
            return {"success": False, "text": "", "engine": "", "message": str(exc)}

        cfg = self.config.get_bot_behavior_config()
        mode = (cfg.stt_mode or "local").lower()

        if mode == "api":
            try:
                text, engine = self._transcribe_api(audio_path, language=language)
                return {"success": True, "text": text, "engine": engine, "message": "ok"}
            except Exception as api_exc:
                logger.warning("STT API mode failed (%s); falling back to local engine", api_exc)

        try:
            text, engine = self._transcribe_local(audio_path, language=language)
            return {"success": True, "text": text, "engine": engine, "message": "ok"}
        except Exception as local_exc:
            return {"success": False, "text": "", "engine": mode, "message": str(local_exc)}

    # ------------------------------------------------------------------
    # LLM Vision + Local OCR (Image Understanding)
    # ------------------------------------------------------------------

    def _ocr_local(self, image_path: Path) -> tuple[str, str]:
        try:
            import pytesseract  # type: ignore
            from PIL import Image  # type: ignore

            with Image.open(image_path) as img:
                text = pytesseract.image_to_string(img).strip()
            return text or "[No readable text detected in image]", "local:tesseract"
        except ImportError:
            raise RuntimeError(
                "Local OCR requires `pytesseract` + `Pillow` and Tesseract binary installed."
            )

    def _resolve_active_vision_target(self) -> tuple[str, str | None, Any]:
        """Resolve (provider, model_override, agent_provider_obj) respecting per-agent model overrides."""
        agent_override = None
        provider = ""
        model_override: str | None = None
        try:
            ai_cfg = self.config.get_agent_model_config()
            am = getattr(ai_cfg, "agent_model", None)
            if am is not None and str(getattr(am, "agent_provider", "default") or "default").strip().lower() != "default":
                agent_override = am
                provider = str(am.agent_provider).strip().lower()
                raw_m = str(getattr(am, "agent_model", "") or "").strip()
                if raw_m and raw_m.lower() != "default":
                    model_override = raw_m
        except Exception:
            pass
        if not provider:
            try:
                provider = str(self.config.get_provider_config().providers or "").strip().lower()
            except Exception:
                provider = ""
        return provider, model_override, agent_override

    def _vision_via_ollama_native(
        self,
        image_path: Path,
        instruction: str,
        model_override: str | None = None,
    ) -> tuple[str, str]:
        """Call Ollama native /api/chat with `images: [base64]` directly.

        Works reliably across Ollama vision models including deepseek-v4.1-flash,
        gemma3, qwen2.5vl, llama3.2-vision, llava, etc.
        """
        ollama_cfg = self.config.get_ollama_config()
        base_url = (ollama_cfg.base_url or os.getenv("OLLAMA_BASE_URL") or "http://localhost:11434").strip().rstrip("/")
        model = (model_override or ollama_cfg.model or "").strip()
        if not model:
            raise RuntimeError("Ollama model is not configured.")

        b64_data = base64.b64encode(image_path.read_bytes()).decode("ascii")
        payload = {
            "model": model,
            "stream": False,
            "messages": [
                {
                    "role": "user",
                    "content": instruction,
                    "images": [b64_data],
                }
            ],
            "options": {"temperature": 0.1},
        }
        resp = requests.post(f"{base_url}/api/chat", json=payload, timeout=120)
        if not resp.ok:
            err_body = (resp.text or "")[:300]
            raise RuntimeError(f"Ollama vision HTTP {resp.status_code}: {err_body}")

        data = resp.json()
        msg = data.get("message") if isinstance(data, dict) else None
        raw_content = (msg.get("content") if isinstance(msg, dict) else "") or ""
        text = _strip_think_tags(raw_content)
        if not text:
            raise RuntimeError(f"Empty vision response from Ollama model '{model}'")
        return text, f"vision:ollama({model})"

    def _vision_via_langchain(
        self,
        image_path: Path,
        instruction: str,
        provider_label: str,
        providers_override: Any = None,
    ) -> tuple[str, str]:
        mime_type = mimetypes.guess_type(str(image_path))[0] or "image/jpeg"
        b64_data = base64.b64encode(image_path.read_bytes()).decode("ascii")
        llm = self.ai.LLM(temperature=0.1, reasoning=False, providers=providers_override)
        msg = HumanMessage(
            content=[
                {"type": "text", "text": instruction},
                {"type": "image_url", "image_url": {"url": f"data:{mime_type};base64,{b64_data}"}},
            ]
        )
        out = llm.invoke([msg])
        text = _content_to_text(getattr(out, "content", out))
        if not text:
            raise RuntimeError(f"Empty vision response from provider '{provider_label}'")
        return text, f"vision:{provider_label}"

    def _ocr_vision_llm(self, image_path: Path, prompt: str | None = None) -> tuple[str, str]:
        instruction = (prompt or "").strip() or (
            "Jelaskan isi visual gambar ini secara akurat dan ringkas (objek, suasana, konteks utama), "
            "dan jika ada teks yang terlihat di dalam gambar, transkripsikan teks tersebut dengan akurat."
        )
        provider, model_override, agent_override = self._resolve_active_vision_target()

        if provider == "ollama":
            try:
                return self._vision_via_ollama_native(image_path, instruction, model_override=model_override)
            except Exception as native_exc:
                logger.warning("Ollama native vision failed (%s); trying LangChain ChatOllama multimodal", native_exc)
                return self._vision_via_langchain(image_path, instruction, "ollama", providers_override=agent_override)

        return self._vision_via_langchain(image_path, instruction, provider or "active-llm", providers_override=agent_override)

    def ocr_image(self, file_path: str, prompt: str | None = None) -> dict:
        try:
            image_path = _resolve_media_file(file_path)
        except Exception as exc:
            return {"success": False, "text": "", "engine": "", "message": str(exc)}

        cfg = self.config.get_bot_behavior_config()
        mode = (cfg.ocr_vision_mode or "local").strip().lower()

        # Always try Active LLM Vision first (supports local Ollama vision models like
        # deepseek-v4.1-flash as well as cloud vision APIs), unless explicitly locked
        # to `tesseract` text-only OCR.
        if mode != "tesseract":
            try:
                text, engine = self._ocr_vision_llm(image_path, prompt=prompt)
                return {"success": True, "text": text, "engine": engine, "message": "ok"}
            except Exception as vision_exc:
                logger.warning("LLM Vision failed (%s); falling back to local Tesseract OCR", vision_exc)

        try:
            text, engine = self._ocr_local(image_path)
            return {"success": True, "text": text, "engine": engine, "message": "ok"}
        except Exception as local_exc:
            return {"success": False, "text": "", "engine": mode, "message": str(local_exc)}

    # ------------------------------------------------------------------
    # Unified Document & Text Reader (PDF, DOCX, XLSX, PPTX, TXT, Images)
    # ------------------------------------------------------------------

    def _extract_pdf_text(self, file_path: Path, prompt: str | None = None) -> tuple[str, str]:
        from pypdf import PdfReader  # type: ignore

        reader = PdfReader(str(file_path))
        page_texts: list[str] = []
        for idx, page in enumerate(reader.pages[:30], start=1):
            extracted = (page.extract_text() or "").strip()
            if extracted:
                page_texts.append(f"--- Page {idx} ---\n{extracted}")
        combined = "\n\n".join(page_texts).strip()
        if combined:
            return combined, f"document:pypdf({len(reader.pages)}p)"

        # Scanned/image-only PDF fallback: extract embedded page images and run Vision/OCR
        vision_parts: list[str] = []
        with tempfile.TemporaryDirectory() as tmpdir:
            img_count = 0
            for idx, page in enumerate(reader.pages[:3], start=1):
                for image_obj in getattr(page, "images", []) or []:
                    if img_count >= 3:
                        break
                    img_name = getattr(image_obj, "name", f"page_{idx}_{img_count}.png") or f"page_{idx}_{img_count}.png"
                    ext = Path(img_name).suffix.lower() or ".png"
                    out_img = Path(tmpdir) / f"page_{idx}_{img_count}{ext}"
                    out_img.write_bytes(image_obj.data)
                    try:
                        v_text, _ = self._ocr_vision_llm(
                            out_img,
                            prompt=prompt or "Baca dan transkripsikan seluruh isi teks serta elemen penting pada halaman dokumen ini.",
                        )
                        vision_parts.append(f"--- Page {idx} (Vision) ---\n{v_text}")
                    except Exception:
                        try:
                            o_text, _ = self._ocr_local(out_img)
                            vision_parts.append(f"--- Page {idx} (OCR) ---\n{o_text}")
                        except Exception:
                            pass
                    img_count += 1
        if vision_parts:
            return "\n\n".join(vision_parts), "document:pdf-vision-fallback"
        return "[PDF tidak berisi teks yang bisa diekstrak]", "document:pypdf-empty"

    @staticmethod
    def _extract_docx_text(file_path: Path) -> tuple[str, str]:
        from docx import Document as DocxDocument  # type: ignore

        doc = DocxDocument(str(file_path))
        parts: list[str] = []
        for para in doc.paragraphs:
            txt = (para.text or "").strip()
            if txt:
                parts.append(txt)
        for table in doc.tables:
            for row in table.rows:
                cells = [cell.text.strip().replace("\n", " ") for cell in row.cells]
                if any(cells):
                    parts.append(" | ".join(cells))
        return ("\n".join(parts).strip() or "[DOCX kosong]"), "document:python-docx"

    @staticmethod
    def _extract_xlsx_text(file_path: Path) -> tuple[str, str]:
        try:
            import openpyxl  # type: ignore

            wb = openpyxl.load_workbook(str(file_path), data_only=True, read_only=True)
            sheets_out: list[str] = []
            for sheet_name in wb.sheetnames[:10]:
                ws = wb[sheet_name]
                rows_out: list[str] = [f"### Sheet: {sheet_name}"]
                for r_idx, row in enumerate(ws.iter_rows(values_only=True)):
                    if r_idx >= 120:
                        rows_out.append("... (truncated)")
                        break
                    vals = [str(v).strip() if v is not None else "" for v in row]
                    if any(vals):
                        rows_out.append(" | ".join(vals))
                sheets_out.append("\n".join(rows_out))
            wb.close()
            return ("\n\n".join(sheets_out).strip() or "[XLSX kosong]"), "document:openpyxl"
        except ImportError:
            # Lightweight stdlib XML fallback for .xlsx (sharedStrings + sheet cells)
            with zipfile.ZipFile(file_path, "r") as zf:
                shared: list[str] = []
                if "xl/sharedStrings.xml" in zf.namelist():
                    root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
                    for si in root.iter():
                        if si.tag.endswith("}si") or si.tag == "si":
                            shared.append("".join(t.text or "" for t in si.iter() if t.tag.endswith("}t") or t.tag == "t"))
                sheet_files = sorted(n for n in zf.namelist() if n.startswith("xl/worksheets/sheet") and n.endswith(".xml"))
                lines: list[str] = []
                for sf in sheet_files[:6]:
                    sroot = ET.fromstring(zf.read(sf))
                    lines.append(f"### {Path(sf).stem}")
                    for row in sroot.iter():
                        if not (row.tag.endswith("}row") or row.tag == "row"):
                            continue
                        row_vals: list[str] = []
                        for c in row:
                            ctype = c.attrib.get("t", "")
                            v_el = next((ch for ch in c if ch.tag.endswith("}v") or ch.tag == "v"), None)
                            if v_el is None or v_el.text is None:
                                continue
                            raw_v = v_el.text.strip()
                            if ctype == "s" and raw_v.isdigit() and int(raw_v) < len(shared):
                                row_vals.append(shared[int(raw_v)])
                            else:
                                row_vals.append(raw_v)
                        if row_vals:
                            lines.append(" | ".join(row_vals))
                return ("\n".join(lines).strip() or "[XLSX kosong]"), "document:xlsx-xml"

    @staticmethod
    def _extract_pptx_text(file_path: Path) -> tuple[str, str]:
        with zipfile.ZipFile(file_path, "r") as zf:
            slide_files = sorted(
                (n for n in zf.namelist() if n.startswith("ppt/slides/slide") and n.endswith(".xml")),
                key=lambda s: int(re.search(r"slide(\d+)\.xml", s).group(1)) if re.search(r"slide(\d+)\.xml", s) else 0,
            )
            slides_out: list[str] = []
            for idx, sf in enumerate(slide_files[:40], start=1):
                root = ET.fromstring(zf.read(sf))
                texts = [el.text.strip() for el in root.iter() if (el.tag.endswith("}t") or el.tag == "t") and el.text and el.text.strip()]
                if texts:
                    slides_out.append(f"--- Slide {idx} ---\n" + "\n".join(texts))
            return ("\n\n".join(slides_out).strip() or "[PPTX kosong]"), "document:pptx-xml"

    def read_document(self, file_path: str, prompt: str | None = None) -> dict:
        try:
            doc_path = _resolve_media_file(file_path)
        except Exception as exc:
            return {"success": False, "text": "", "engine": "", "message": str(exc)}

        ext = doc_path.suffix.lower()
        if ext in IMAGE_EXTENSIONS:
            return self.ocr_image(str(doc_path), prompt=prompt)

        try:
            if ext == ".pdf":
                text, engine = self._extract_pdf_text(doc_path, prompt=prompt)
            elif ext == ".docx":
                text, engine = self._extract_docx_text(doc_path)
            elif ext == ".xlsx":
                text, engine = self._extract_xlsx_text(doc_path)
            elif ext == ".pptx":
                text, engine = self._extract_pptx_text(doc_path)
            elif ext in TEXT_EXTENSIONS:
                text = doc_path.read_text(encoding="utf-8", errors="replace").strip() or "[File teks kosong]"
                engine = f"document:text({ext or 'plain'})"
            else:
                # Best-effort UTF-8 text decode for unknown text-like documents
                raw_bytes = doc_path.read_bytes()[:65536]
                if b"\x00" in raw_bytes:
                    return {
                        "success": False,
                        "text": "",
                        "engine": "document:unsupported",
                        "message": f"Format file '{ext or doc_path.name}' adalah biner yang belum didukung untuk pembacaan langsung.",
                    }
                text = raw_bytes.decode("utf-8", errors="replace").strip() or "[File kosong]"
                engine = f"document:utf8({ext or 'raw'})"

            truncated = False
            if len(text) > MAX_DOCUMENT_CHARS:
                text = text[:MAX_DOCUMENT_CHARS].rstrip() + f"\n\n... [dipotong; total {len(text)} karakter]"
                truncated = True
            return {
                "success": True,
                "text": text,
                "engine": engine,
                "truncated": truncated,
                "message": "ok",
            }
        except Exception as exc:
            logger.warning("read_document failed for %s: %s", doc_path, exc)
            return {"success": False, "text": "", "engine": "document:error", "message": str(exc)}

    def analyze_media(self, file_path: str, kind: str = "", prompt: str | None = None) -> dict:
        """Unified dispatcher for incoming WhatsApp media (image, sticker, document, audio)."""
        clean_kind = str(kind or "").strip().lower()
        ext = Path(file_path).suffix.lower()
        if clean_kind == "audio" or ext in {".ogg", ".opus", ".mp3", ".wav", ".m4a", ".aac"}:
            return self.transcribe_audio(file_path)
        if clean_kind in {"image", "sticker"} or ext in IMAGE_EXTENSIONS:
            return self.ocr_image(file_path, prompt=prompt)
        return self.read_document(file_path, prompt=prompt)

    # ------------------------------------------------------------------
    # LangChain Tool Factories
    # ------------------------------------------------------------------

    def make_transcribe_audio_tool(self):
        return StructuredTool.from_function(
            func=self.transcribe_audio,
            name="transcribe_audio",
            description=(
                "Transcribe a voice note or audio file inside playground/ into text using the configured STT engine "
                "(local faster-whisper by default, or API with automatic local fallback)."
            ),
            args_schema=TranscribeAudioInput,
        )

    def make_ocr_image_tool(self):
        return StructuredTool.from_function(
            func=self.ocr_image,
            name="ocr_image",
            description=(
                "Inspect and understand visual content AND extract text from an image file inside playground/ or uploads/. "
                "Uses active Vision LLM first (e.g. Ollama deepseek-v4.1-flash, Gemini, OpenAI, Claude) with automatic Tesseract OCR fallback."
            ),
            args_schema=OCRImageInput,
        )

    def make_read_document_tool(self):
        return StructuredTool.from_function(
            func=self.read_document,
            name="read_document",
            description=(
                "Read and extract text/content from documents (PDF, DOCX, XLSX, PPTX, TXT, MD, CSV, JSON, code files) "
                "or images inside playground/ or uploads/. Automatically uses Vision LLM fallback for scanned image-only PDFs and images."
            ),
            args_schema=ReadDocumentInput,
        )
