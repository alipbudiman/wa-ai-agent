"""Local-first Audio-to-Text (STT) and OCR / Vision service with opt-in API mode.

Reads ``Config().get_bot_behavior_config()`` (Dashboard #12):
- ``stt_mode``: ``"local"`` (default, ``faster-whisper`` / whisper CLI) or ``"api"``
  (OpenAI Whisper API / Google Gemini Audio, with automatic fallback to local if offline).
- ``ocr_vision_mode``: ``"local"`` (default, ``pytesseract``) or ``"api"``
  (Multimodal Vision LLM via active provider, with automatic fallback to local).

All target files must live inside ``playground/``.
"""

from __future__ import annotations

import base64
import logging
import mimetypes
import os
import shutil
import subprocess
from pathlib import Path
from typing import Optional

import numpy as np
import requests
from langchain_core.messages import HumanMessage
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

from backend.application.ai.ai import AI
from config.config import BASE_DIR, Config

logger = logging.getLogger("uvicorn.error")


class TranscribeAudioInput(BaseModel):
    file_path: str = Field(description="Path to audio/voice note file inside playground/. Required.")
    language: str | None = Field(default=None, description="Optional ISO language code (e.g. 'id', 'en').")


class OCRImageInput(BaseModel):
    file_path: str = Field(description="Path to image file inside playground/. Required.")
    prompt: str | None = Field(
        default=None,
        description="Optional extraction instruction when API Vision mode is enabled (default extracts all visible text and key visual details).",
    )


def _resolve_playground_file(raw_path: str) -> Path:
    playground_root = Path(BASE_DIR, "playground").resolve()
    candidate = Path(raw_path)
    if not candidate.is_absolute():
        candidate = (Path(BASE_DIR) / candidate).resolve()
    else:
        candidate = candidate.resolve()
    if not str(candidate).startswith(str(playground_root)):
        raise ValueError("File must reside inside the playground/ directory.")
    if not candidate.is_file():
        raise FileNotFoundError(f"File not found: {raw_path}")
    return candidate


class MediaProcessingService:
    _whisper_model = None

    def __init__(self):
        self.config = Config()
        self.ai = AI()

    # ------------------------------------------------------------------
    # Audio-to-Text (STT)
    # ------------------------------------------------------------------

    @staticmethod
    def _decode_audio_to_float32_pcm(audio_path: Path) -> Optional[np.ndarray]:
        """Decode any audio format (WhatsApp OGG/Opus, MP3, M4A, WAV) to 16kHz mono float32 PCM via ffmpeg.

        Passing a numpy array directly to faster-whisper bypasses PyAV's `av.open(..., metadata_errors="ignore")`,
        making transcription immune to PyAV 19.x breaking changes.
        """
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
        # 1) Try faster-whisper Python package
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
                # Retry without VAD in case a short/quiet WhatsApp voice note was filtered out.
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

        # 2) Fallback: whisper CLI if available in PATH
        try:
            cmd = ["whisper", str(audio_path), "--model", os.getenv("LOCAL_WHISPER_MODEL", "base"), "--output_format", "txt", "--output_dir", str(audio_path.parent)]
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
            "Local STT engine unavailable. Install `faster-whisper` (pip install faster-whisper) "
            "or switch STT mode to `api` via Dashboard #12 / `/stt-mode api`."
        )

    def _transcribe_api(self, audio_path: Path, language: str | None = None) -> tuple[str, str]:
        # 1) Try OpenAI Whisper API if configured
        try:
            openai_cfg = self.config.get_openai_config()
            if openai_cfg and (openai_cfg.api_key or "").strip():
                url = "https://api.openai.com/v1/audio/transcriptions"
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

        # 2) Try Google Gemini multimodal audio transcription directly via google-genai SDK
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
            audio_path = _resolve_playground_file(file_path)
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
    # OCR / Image Understanding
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
                "Local OCR requires `pytesseract` + `Pillow` and Tesseract binary installed, "
                "or switch OCR/Vision mode to `api` via Dashboard #12 / `/ocr-mode api`."
            )

    def _ocr_api(self, image_path: Path, prompt: str | None = None) -> tuple[str, str]:
        mime_type = mimetypes.guess_type(str(image_path))[0] or "image/jpeg"
        b64_data = base64.b64encode(image_path.read_bytes()).decode("ascii")
        instruction = (prompt or "").strip() or (
            "Extract all visible text from this image accurately and briefly describe any key visual content."
        )
        llm = self.ai.LLM(temperature=0.0, reasoning=False)
        msg = HumanMessage(
            content=[
                {"type": "text", "text": instruction},
                {"type": "image_url", "image_url": {"url": f"data:{mime_type};base64,{b64_data}"}},
            ]
        )
        out = llm.invoke([msg])
        text = str(getattr(out, "content", "") or "").strip()
        if not text:
            raise RuntimeError("Empty vision response from API")
        return text, "api:multimodal-vision"

    def ocr_image(self, file_path: str, prompt: str | None = None) -> dict:
        try:
            image_path = _resolve_playground_file(file_path)
        except Exception as exc:
            return {"success": False, "text": "", "engine": "", "message": str(exc)}

        cfg = self.config.get_bot_behavior_config()
        mode = (cfg.ocr_vision_mode or "local").lower()

        if mode == "api":
            try:
                text, engine = self._ocr_api(image_path, prompt=prompt)
                return {"success": True, "text": text, "engine": engine, "message": "ok"}
            except Exception as api_exc:
                logger.warning("OCR/Vision API mode failed (%s); falling back to local Tesseract", api_exc)

        try:
            text, engine = self._ocr_local(image_path)
            return {"success": True, "text": text, "engine": engine, "message": "ok"}
        except Exception as local_exc:
            return {"success": False, "text": "", "engine": mode, "message": str(local_exc)}

    # ------------------------------------------------------------------
    # LangChain Tool Factories
    # ------------------------------------------------------------------

    def make_transcribe_audio_tool(self):
        return StructuredTool.from_function(
            func=self.transcribe_audio,
            name="transcribe_audio",
            description=(
                "Transcribe a voice note or audio file inside playground/ into text using the configured STT engine "
                "(local faster-whisper by default, or API with automatic local fallback when enabled in Bot Configuration #12)."
            ),
            args_schema=TranscribeAudioInput,
        )

    def make_ocr_image_tool(self):
        return StructuredTool.from_function(
            func=self.ocr_image,
            name="ocr_image",
            description=(
                "Extract text or understand visual content from an image file inside playground/ "
                "(local Tesseract OCR by default, or Multimodal Vision API with automatic local fallback when enabled in Bot Configuration #12)."
            ),
            args_schema=OCRImageInput,
        )
