"""Context Memory & CRUD Manager for WhatsApp Stickers, GIFs, and View-Once assets.

Storage:
- Local files under ``playground/media_library/{stickers,gifs,view_once}/``
- Metadata & searchable descriptions/tags in MongoDB collection ``media_library``
- Feature-gated by ``Config().get_bot_behavior_config()`` (Dashboard #12, default OFF).
"""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

from backend.application.ai.memory.conversation_memory import extract_search_tokens
from backend.infrastructure.database.database import MongoDB
from config.config import BASE_DIR, Config

logger = logging.getLogger("uvicorn.error")


class MediaLibrarySaveInput(BaseModel):
    kind: Literal["sticker", "gif", "view_once"] = Field(description="Asset category: 'sticker', 'gif', or 'view_once'. Required.")
    source_file_path: str = Field(description="Path to source image/video/webp inside playground/. Required.")
    name: str = Field(description="Short memorable name for this asset (e.g. 'cat_thumbs_up'). Required.")
    description: str = Field(description="Context/mood description so the AI knows when to pick this asset. Required.")
    tags: list[str] = Field(default_factory=list, description="Optional keywords/tags (e.g. ['happy', 'thanks', 'funny']).")
    is_animated: bool = Field(default=False, description="True if animated sticker or GIF.")


class MediaLibrarySearchInput(BaseModel):
    query: str = Field(default="", description="Mood, keyword, or name to search for (leave empty to list recent assets).")
    kind: Literal["all", "sticker", "gif", "view_once"] = Field(default="all", description="Filter by asset category.")
    limit: int = Field(default=10, ge=1, le=30, description="Max results to return.")


class MediaLibraryDeleteInput(BaseModel):
    asset_id: str = Field(description="Asset ID from media_library_search to delete. Required.")


class SendMediaLibraryAssetInput(BaseModel):
    number: str = Field(description="Recipient phone number or WhatsApp JID. Required.")
    asset_id: str = Field(description="Asset ID returned by media_library_search or media_library_save. Required.")
    caption: str | None = Field(default=None, description="Optional caption (used for gif / view_once).")


class MediaLibraryStore:
    COLLECTION = "media_library"
    SUBDIRS = {
        "sticker": "stickers",
        "gif": "gifs",
        "view_once": "view_once",
    }

    def __init__(self, wa_integration=None):
        self.config = Config()
        self.db = MongoDB()
        self.wa_integration = wa_integration
        self.root_dir = Path(BASE_DIR, "playground", "media_library").resolve()
        for sub in self.SUBDIRS.values():
            (self.root_dir / sub).mkdir(parents=True, exist_ok=True)

    def _check_enabled(self, kind: str) -> str | None:
        cfg = self.config.get_bot_behavior_config()
        if kind == "sticker" and not cfg.sticker_feature_enabled:
            return "Sticker CRUD & Context Memory is disabled (default OFF). Enable via Dashboard #12 or `/sticker-mode on`."
        if kind == "gif" and not cfg.gif_feature_enabled:
            return "GIF Playback & Context Memory is disabled (default OFF). Enable via Dashboard #12 or `/gif-mode on`."
        if kind == "view_once" and not cfg.view_once_feature_enabled:
            return "View-Once Media is disabled (default OFF). Enable via Dashboard #12 or `/viewonce-mode on`."
        return None

    def _resolve_playground_source(self, raw_path: str) -> Path:
        playground_root = Path(BASE_DIR, "playground").resolve()
        p = Path(raw_path)
        if not p.is_absolute():
            p = (Path(BASE_DIR) / p).resolve()
        else:
            p = p.resolve()
        if not str(p).startswith(str(playground_root)):
            raise ValueError("source_file_path must reside inside playground/")
        if not p.is_file():
            raise FileNotFoundError(f"Source file not found: {raw_path}")
        return p

    def _convert_to_webp_sticker(self, src: Path, dst: Path, animated: bool) -> bool:
        if src.suffix.lower() == ".webp":
            shutil.copy2(src, dst)
            return True
        if animated or src.suffix.lower() in {".mp4", ".gif", ".mov", ".webm"}:
            cmd = [
                "ffmpeg", "-y", "-i", str(src),
                "-vf", "scale=512:512:force_original_aspect_ratio=decrease,pad=512:512:(ow-iw)/2:(oh-ih)/2:color=0x00000000,fps=15",
                "-vcodec", "libwebp", "-lossless", "0", "-q:v", "60", "-loop", "0", "-t", "6", "-an",
                str(dst),
            ]
            proc = subprocess.run(cmd, capture_output=True, timeout=60)
            if proc.returncode == 0 and dst.is_file():
                return True
        try:
            from PIL import Image  # type: ignore

            with Image.open(src) as img:
                img = img.convert("RGBA")
                img.thumbnail((512, 512))
                canvas = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
                offset = ((512 - img.width) // 2, (512 - img.height) // 2)
                canvas.paste(img, offset, img)
                canvas.save(dst, format="WEBP", quality=85)
                return True
        except Exception as exc:
            logger.warning("Pillow WebP sticker conversion failed: %s", exc)
            return False

    def save_asset(
        self,
        kind: str,
        source_file_path: str,
        name: str,
        description: str,
        tags: list[str] | None = None,
        is_animated: bool = False,
        created_by: str = "",
    ) -> dict:
        if err := self._check_enabled(kind):
            return {"success": False, "message": err}
        try:
            src = self._resolve_playground_source(source_file_path)
        except Exception as exc:
            return {"success": False, "message": str(exc)}

        asset_id = f"{kind[:3]}_{uuid.uuid4().hex[:10]}"
        sub_dir = self.root_dir / self.SUBDIRS[kind]
        sub_dir.mkdir(parents=True, exist_ok=True)

        if kind == "sticker":
            dst = sub_dir / f"{asset_id}.webp"
            if not self._convert_to_webp_sticker(src, dst, animated=is_animated):
                return {"success": False, "message": "Failed to convert source media to WebP sticker."}
            mime_type = "image/webp"
        else:
            ext = src.suffix.lower() or (".mp4" if kind == "gif" else ".jpg")
            dst = sub_dir / f"{asset_id}{ext}"
            shutil.copy2(src, dst)
            mime_type = "video/mp4" if ext == ".mp4" else "image/jpeg"

        rel_path = str(dst.relative_to(Path(BASE_DIR).resolve())).replace("\\", "/")
        doc = {
            "asset_id": asset_id,
            "kind": kind,
            "name": name.strip(),
            "description": description.strip(),
            "tags": [t.strip().lower() for t in (tags or []) if t.strip()],
            "file_path": rel_path,
            "mime_type": mime_type,
            "is_animated": bool(is_animated or kind == "gif"),
            "created_by": created_by,
            "created_at": datetime.now(timezone.utc),
        }
        try:
            self.db.get_collection(self.COLLECTION).insert_one(doc)
        except Exception as exc:
            return {"success": False, "message": f"failed to store asset metadata: {exc}"}
        doc.pop("_id", None)
        doc["created_at"] = doc["created_at"].isoformat()
        return {"success": True, "asset": doc}

    def search_assets(self, query: str = "", kind: str = "all", limit: int = 10) -> dict:
        if kind != "all":
            if err := self._check_enabled(kind):
                return {"success": False, "message": err, "assets": []}
        filt: dict = {}
        if kind != "all":
            filt["kind"] = kind
        tokens = extract_search_tokens(query, max_tokens=6)
        if not tokens and (query or "").strip():
            tokens = [query.strip()]
        if tokens:
            regex_or = "|".join(re.escape(t) for t in tokens)
            filt["$or"] = [
                {"name": {"$regex": regex_or, "$options": "i"}},
                {"description": {"$regex": regex_or, "$options": "i"}},
                {"tags": {"$regex": regex_or, "$options": "i"}},
            ]
        try:
            docs = list(
                self.db.get_collection(self.COLLECTION)
                .find(filt, {"_id": 0})
                .sort("created_at", -1)
                .limit(max(1, min(limit, 30)))
            )
            for d in docs:
                if isinstance(d.get("created_at"), datetime):
                    d["created_at"] = d["created_at"].isoformat()
            return {"success": True, "count": len(docs), "assets": docs}
        except Exception as exc:
            return {"success": False, "message": f"media library search failed: {exc}", "assets": []}

    def delete_asset(self, asset_id: str) -> dict:
        try:
            col = self.db.get_collection(self.COLLECTION)
            doc = col.find_one({"asset_id": asset_id.strip()})
            if not doc:
                return {"success": False, "message": f"Asset '{asset_id}' not found."}
            if err := self._check_enabled(doc.get("kind", "sticker")):
                return {"success": False, "message": err}
            fp = Path(BASE_DIR) / str(doc.get("file_path") or "")
            if fp.is_file():
                fp.unlink(missing_ok=True)
            col.delete_one({"asset_id": asset_id.strip()})
            return {"success": True, "deleted_asset_id": asset_id}
        except Exception as exc:
            return {"success": False, "message": f"failed to delete asset: {exc}"}

    def send_asset(self, number: str, asset_id: str, caption: str | None = None, sender: str | None = None, hitl: bool = True) -> dict:
        if self.wa_integration is None:
            return {"success": False, "message": "WhatsApp integration not attached."}
        doc = self.db.get_collection(self.COLLECTION).find_one({"asset_id": asset_id.strip()})
        if not doc:
            return {"success": False, "message": f"Asset '{asset_id}' not found."}
        kind = doc.get("kind", "sticker")
        if err := self._check_enabled(kind):
            return {"success": False, "message": err}
        mode = "sticker" if kind == "sticker" else ("gif" if kind == "gif" else "auto")
        view_once = kind == "view_once"
        res = self.wa_integration.request_send_file(
            number=number,
            file_path=str(doc.get("file_path") or ""),
            caption=caption,
            sender=sender,
            hitl=hitl,
            mode=mode,
            view_once=view_once,
            is_animated=bool(doc.get("is_animated")),
        )
        return res.model_dump()

    # --- Tool Factories ---

    def make_save_tool(self, creator: str):
        def _save(
            kind: str,
            source_file_path: str,
            name: str,
            description: str,
            tags: list[str] | None = None,
            is_animated: bool = False,
        ) -> dict:
            return self.save_asset(kind, source_file_path, name, description, tags, is_animated, created_by=creator)

        return StructuredTool.from_function(
            func=_save,
            name="media_library_save",
            description="Save or create a Sticker (auto WebP 512x512), GIF, or View-Once asset in the agent's local Media Library Context Memory. Gated by Bot Configuration #12 (default OFF).",
            args_schema=MediaLibrarySaveInput,
        )

    def make_search_tool(self):
        return StructuredTool.from_function(
            func=self.search_assets,
            name="media_library_search",
            description="Search saved Stickers, GIFs, or View-Once assets by mood, description, tags, or name so the agent can select an appropriate asset.",
            args_schema=MediaLibrarySearchInput,
        )

    def make_delete_tool(self):
        return StructuredTool.from_function(
            func=self.delete_asset,
            name="media_library_delete",
            description="Delete a saved Sticker, GIF, or View-Once asset from the Media Library.",
            args_schema=MediaLibraryDeleteInput,
        )

    def make_send_tool(self, sender: str, hitl: bool = True):
        def _send(number: str, asset_id: str, caption: str | None = None) -> dict:
            return self.send_asset(number, asset_id, caption=caption, sender=sender, hitl=hitl)

        return StructuredTool.from_function(
            func=_send,
            name="send_media_library_asset",
            description="Send a saved Sticker, GIF, or View-Once asset from the Media Library to a WhatsApp chat.",
            args_schema=SendMediaLibraryAssetInput,
        )
