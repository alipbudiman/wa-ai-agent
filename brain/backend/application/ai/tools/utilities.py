"""Local Utility Tools ported from wanexus for wa-ai-agent:
- generate_qr_code
- convert_document_or_media (docx->pdf, images->pdf, image/video->webp sticker, image filters, background color edit)
- git_clone_zip
- group_notes_crud (keyword-triggered text/image/video/sticker snippets per group/chat)
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

from backend.infrastructure.database.database import MongoDB
from config.config import BASE_DIR

logger = logging.getLogger("uvicorn.error")


def _playground_root() -> Path:
    root = Path(BASE_DIR, "playground").resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def _resolve_in_playground(raw_path: str) -> Path:
    root = _playground_root()
    p = Path(raw_path)
    if not p.is_absolute():
        p = (Path(BASE_DIR) / p).resolve()
    else:
        p = p.resolve()
    if not str(p).startswith(str(root)):
        raise ValueError("Path must reside inside playground/")
    return p


class GenerateQRCodeInput(BaseModel):
    content: str = Field(description="URL, text, or WhatsApp group invite link to encode as a QR code. Required.")
    filename: str | None = Field(default=None, description="Optional output filename inside playground/qr/ (e.g. 'invite_qr.png').")


class ConvertDocumentOrMediaInput(BaseModel):
    operation: Literal[
        "docx_to_pdf",
        "images_to_pdf",
        "image_to_sticker",
        "filter_image",
        "edit_background",
    ] = Field(description="Conversion or image-processing operation. Required.")
    input_paths: list[str] = Field(min_length=1, description="One or more input file paths inside playground/. Required.")
    filter_name: str | None = Field(
        default=None,
        description="For operation='filter_image': grayscale, sepia, blur, sharpen, invert, contrast, edge, rotate_90, rotate_180, flip_h.",
    )
    background_color: str | None = Field(
        default="#FFFFFF",
        description="For operation='edit_background': hex color (e.g. '#FFFFFF', '#0000FF', 'transparent') or path to background image in playground/.",
    )


class GitCloneZipInput(BaseModel):
    repo_url: str = Field(description="Public HTTPS Git repository URL (e.g. https://github.com/owner/repo). Required.")
    branch: str | None = Field(default=None, description="Optional branch name.")


class GroupNotesInput(BaseModel):
    action: Literal["save", "get", "list", "delete"] = Field(description="Group notes CRUD action. Required.")
    chat_jid: str = Field(description="Target group or chat JID. Required.")
    keyword: str | None = Field(default=None, description="Trigger keyword (required for save/get/delete).")
    note_type: Literal["text", "image", "video", "sticker"] = Field(default="text", description="Note content type for save.")
    content: str | None = Field(default=None, description="Text content or playground/ file path for save.")


class UtilityTools:
    NOTES_COLLECTION = "group_notes"

    def __init__(self):
        self.db = MongoDB()

    # 1. QR Code Generator
    def generate_qr_code(self):
        def _qr(content: str, filename: str | None = None) -> dict:
            content = (content or "").strip()
            if not content:
                return {"success": False, "message": "content is required"}
            out_dir = _playground_root() / "qr"
            out_dir.mkdir(parents=True, exist_ok=True)
            safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", (filename or f"qr_{uuid.uuid4().hex[:8]}.png"))
            if not safe_name.lower().endswith((".png", ".jpg", ".jpeg")):
                safe_name += ".png"
            out_path = out_dir / safe_name

            try:
                import qrcode  # type: ignore

                img = qrcode.make(content)
                img.save(str(out_path))
                rel = str(out_path.relative_to(Path(BASE_DIR).resolve())).replace("\\", "/")
                return {"success": True, "file_path": rel, "content": content}
            except ImportError:
                return {
                    "success": False,
                    "message": "Python package `qrcode[pil]` is not installed. Run `pip install qrcode[pil]`.",
                }
            except Exception as exc:
                return {"success": False, "message": f"failed to generate QR code: {exc}"}

        return StructuredTool.from_function(
            func=_qr,
            name="generate_qr_code",
            description="Generate a QR code image from any URL, text, or group invite link and save it inside playground/qr/ ready for send_file.",
            args_schema=GenerateQRCodeInput,
        )

    # 2. Local Document & Media Converter
    def convert_document_or_media(self):
        def _convert(
            operation: str,
            input_paths: list[str],
            filter_name: str | None = None,
            background_color: str | None = "#FFFFFF",
        ) -> dict:
            try:
                resolved = [_resolve_in_playground(p) for p in input_paths]
                for p in resolved:
                    if not p.is_file():
                        return {"success": False, "message": f"Input file not found: {p}"}
            except Exception as exc:
                return {"success": False, "message": str(exc)}

            out_dir = _playground_root() / "converted"
            out_dir.mkdir(parents=True, exist_ok=True)
            uid = uuid.uuid4().hex[:8]

            if operation == "docx_to_pdf":
                src = resolved[0]
                pdf_out = out_dir / (src.stem + ".pdf")
                if shutil.which("libreoffice"):
                    proc = subprocess.run(
                        ["libreoffice", "--headless", "--convert-to", "pdf", "--outdir", str(out_dir), str(src)],
                        capture_output=True,
                        text=True,
                        timeout=90,
                    )
                    if proc.returncode == 0 and pdf_out.is_file():
                        rel = str(pdf_out.relative_to(Path(BASE_DIR).resolve())).replace("\\", "/")
                        return {"success": True, "file_path": rel, "engine": "libreoffice"}
                # Pure-Python fallback via python-docx + reportlab (works inside slim Docker images)
                try:
                    import docx  # type: ignore
                    from reportlab.lib.pagesizes import A4  # type: ignore
                    from reportlab.lib.styles import getSampleStyleSheet  # type: ignore
                    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer  # type: ignore
                    from xml.sax.saxutils import escape as xml_escape

                    document = docx.Document(str(src))
                    styles = getSampleStyleSheet()
                    story = []
                    for para in document.paragraphs:
                        txt = (para.text or "").strip()
                        if not txt:
                            story.append(Spacer(1, 8))
                            continue
                        style = styles["Heading2"] if (para.style and "Heading" in str(para.style.name)) else styles["Normal"]
                        story.append(Paragraph(xml_escape(txt), style))
                        story.append(Spacer(1, 6))
                    if not story:
                        story.append(Paragraph("(Empty document)", styles["Normal"]))
                    SimpleDocTemplate(str(pdf_out), pagesize=A4).build(story)
                    rel = str(pdf_out.relative_to(Path(BASE_DIR).resolve())).replace("\\", "/")
                    return {"success": True, "file_path": rel, "engine": "python-docx+reportlab"}
                except Exception as exc:
                    return {"success": False, "message": f"DOCX->PDF failed (LibreOffice unavailable & fallback error): {exc}"}

            if operation == "images_to_pdf":
                try:
                    from PIL import Image  # type: ignore

                    imgs = [Image.open(p).convert("RGB") for p in resolved]
                    pdf_out = out_dir / f"images_{uid}.pdf"
                    imgs[0].save(str(pdf_out), save_all=True, append_images=imgs[1:])
                    for im in imgs:
                        im.close()
                    rel = str(pdf_out.relative_to(Path(BASE_DIR).resolve())).replace("\\", "/")
                    return {"success": True, "file_path": rel, "pages": len(resolved)}
                except Exception as exc:
                    return {"success": False, "message": f"images_to_pdf failed: {exc}"}

            if operation == "image_to_sticker":
                src = resolved[0]
                out_path = out_dir / f"sticker_{uid}.webp"
                if src.suffix.lower() in {".mp4", ".gif", ".webm", ".mov"}:
                    proc = subprocess.run(
                        [
                            "ffmpeg", "-y", "-i", str(src),
                            "-vf", "scale=512:512:force_original_aspect_ratio=decrease,pad=512:512:(ow-iw)/2:(oh-ih)/2:color=0x00000000,fps=15",
                            "-vcodec", "libwebp", "-lossless", "0", "-q:v", "60", "-loop", "0", "-t", "6", "-an",
                            str(out_path),
                        ],
                        capture_output=True,
                        timeout=60,
                    )
                    if proc.returncode == 0 and out_path.is_file():
                        rel = str(out_path.relative_to(Path(BASE_DIR).resolve())).replace("\\", "/")
                        return {"success": True, "file_path": rel, "is_animated": True}
                    return {"success": False, "message": "ffmpeg animated WebP conversion failed"}
                try:
                    from PIL import Image  # type: ignore

                    with Image.open(src) as img:
                        img = img.convert("RGBA")
                        img.thumbnail((512, 512))
                        canvas = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
                        canvas.paste(img, ((512 - img.width) // 2, (512 - img.height) // 2), img)
                        canvas.save(str(out_path), format="WEBP", quality=85)
                    rel = str(out_path.relative_to(Path(BASE_DIR).resolve())).replace("\\", "/")
                    return {"success": True, "file_path": rel, "is_animated": False}
                except Exception as exc:
                    return {"success": False, "message": f"image_to_sticker failed: {exc}"}

            if operation == "filter_image":
                try:
                    from PIL import Image, ImageEnhance, ImageFilter, ImageOps  # type: ignore

                    fname = (filter_name or "grayscale").strip().lower()
                    with Image.open(resolved[0]) as src_img:
                        img = src_img.convert("RGB")
                        if fname == "grayscale":
                            img = ImageOps.grayscale(img).convert("RGB")
                        elif fname == "sepia":
                            gray = ImageOps.grayscale(img)
                            img = ImageOps.colorize(gray, "#2b1d0e", "#f5deb3")
                        elif fname == "blur":
                            img = img.filter(ImageFilter.GaussianBlur(radius=3))
                        elif fname == "sharpen":
                            img = img.filter(ImageFilter.SHARPEN)
                        elif fname == "invert":
                            img = ImageOps.invert(img)
                        elif fname == "contrast":
                            img = ImageEnhance.Contrast(img).enhance(1.6)
                        elif fname == "edge":
                            img = img.filter(ImageFilter.FIND_EDGES)
                        elif fname == "rotate_90":
                            img = img.rotate(-90, expand=True)
                        elif fname == "rotate_180":
                            img = img.rotate(180, expand=True)
                        elif fname == "flip_h":
                            img = ImageOps.mirror(img)
                        else:
                            return {"success": False, "message": f"Unknown filter '{fname}'."}
                        out_path = out_dir / f"filtered_{fname}_{uid}.jpg"
                        img.save(str(out_path), quality=92)
                    rel = str(out_path.relative_to(Path(BASE_DIR).resolve())).replace("\\", "/")
                    return {"success": True, "file_path": rel, "filter": fname}
                except Exception as exc:
                    return {"success": False, "message": f"filter_image failed: {exc}"}

            if operation == "edit_background":
                try:
                    from PIL import Image  # type: ignore

                    src_bytes = resolved[0].read_bytes()
                    fg_img = None
                    try:
                        from rembg import remove  # type: ignore

                        fg_bytes = remove(src_bytes)
                        import io

                        fg_img = Image.open(io.BytesIO(fg_bytes)).convert("RGBA")
                    except ImportError:
                        fg_img = Image.open(resolved[0]).convert("RGBA")

                    bg_spec = (background_color or "#FFFFFF").strip()
                    if bg_spec.lower() == "transparent":
                        out_path = out_dir / f"bg_{uid}.png"
                        fg_img.save(str(out_path), format="PNG")
                    else:
                        bg_path = None
                        try:
                            cand = _resolve_in_playground(bg_spec)
                            if cand.is_file():
                                bg_path = cand
                        except Exception:
                            bg_path = None
                        if bg_path is not None:
                            bg_img = Image.open(bg_path).convert("RGBA").resize(fg_img.size)
                        else:
                            bg_img = Image.new("RGBA", fg_img.size, bg_spec)
                        composed = Image.alpha_composite(bg_img, fg_img).convert("RGB")
                        out_path = out_dir / f"bg_{uid}.jpg"
                        composed.save(str(out_path), quality=92)
                    rel = str(out_path.relative_to(Path(BASE_DIR).resolve())).replace("\\", "/")
                    return {"success": True, "file_path": rel}
                except Exception as exc:
                    return {"success": False, "message": f"edit_background failed: {exc}"}

            return {"success": False, "message": f"Unsupported operation: {operation}"}

        return StructuredTool.from_function(
            func=_convert,
            name="convert_document_or_media",
            description=(
                "Convert documents or process images/videos locally inside playground/: "
                "docx_to_pdf, images_to_pdf, image_to_sticker (512x512 WebP), filter_image, or edit_background."
            ),
            args_schema=ConvertDocumentOrMediaInput,
        )

    # 3. Git Clone -> ZIP
    def git_clone_zip(self):
        def _clone(repo_url: str, branch: str | None = None) -> dict:
            url = (repo_url or "").strip()
            if not (url.startswith("https://") or url.startswith("http://")):
                return {"success": False, "message": "Only public HTTP/HTTPS repository URLs are allowed."}
            repo_dir = _playground_root() / "repos"
            repo_dir.mkdir(parents=True, exist_ok=True)
            uid = uuid.uuid4().hex[:8]
            clone_target = repo_dir / f"repo_{uid}"
            zip_target = repo_dir / f"repo_{uid}.zip"

            cmd = ["git", "clone", "--depth", "1"]
            if branch and branch.strip():
                cmd.extend(["--branch", branch.strip()])
            cmd.extend([url, str(clone_target)])
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
                if proc.returncode != 0:
                    shutil.rmtree(clone_target, ignore_errors=True)
                    return {"success": False, "message": f"git clone failed: {proc.stderr.strip()}"}

                with zipfile.ZipFile(zip_target, "w", zipfile.ZIP_DEFLATED) as zf:
                    for root, dirs, files in os.walk(clone_target):
                        if ".git" in dirs:
                            dirs.remove(".git")
                        for fn in files:
                            full = Path(root) / fn
                            zf.write(full, full.relative_to(clone_target))
                shutil.rmtree(clone_target, ignore_errors=True)
                rel = str(zip_target.relative_to(Path(BASE_DIR).resolve())).replace("\\", "/")
                return {"success": True, "file_path": rel, "repo_url": url}
            except Exception as exc:
                shutil.rmtree(clone_target, ignore_errors=True)
                return {"success": False, "message": f"git_clone_zip error: {exc}"}

        return StructuredTool.from_function(
            func=_clone,
            name="git_clone_zip",
            description="Clone a public Git repository (shallow) and package it as a ZIP archive inside playground/repos/ ready for send_file.",
            args_schema=GitCloneZipInput,
        )

    # 4. Group Notes / Quick-Reply Snippets
    def group_notes_crud(self):
        def _notes(
            action: str,
            chat_jid: str,
            keyword: str | None = None,
            note_type: str = "text",
            content: str | None = None,
        ) -> dict:
            col = self.db.get_collection(self.NOTES_COLLECTION)
            chat = (chat_jid or "").strip()
            kw = (keyword or "").strip().lower()
            try:
                if action == "list":
                    docs = list(col.find({"chat_jid": chat}, {"_id": 0}).sort("keyword", 1))
                    return {"success": True, "count": len(docs), "notes": docs}
                if not kw:
                    return {"success": False, "message": "keyword is required for save/get/delete."}
                if action == "get":
                    doc = col.find_one({"chat_jid": chat, "keyword": kw}, {"_id": 0})
                    if not doc:
                        return {"success": False, "message": f"Note '{kw}' not found."}
                    return {"success": True, "note": doc}
                if action == "delete":
                    res = col.delete_one({"chat_jid": chat, "keyword": kw})
                    return {"success": res.deleted_count > 0, "keyword": kw}
                # save
                if not (content or "").strip():
                    return {"success": False, "message": "content is required when saving a note."}
                doc = {
                    "chat_jid": chat,
                    "keyword": kw,
                    "note_type": note_type,
                    "content": content.strip(),
                    "updated_at": datetime.now(timezone.utc),
                }
                col.update_one({"chat_jid": chat, "keyword": kw}, {"$set": doc}, upsert=True)
                doc["updated_at"] = doc["updated_at"].isoformat()
                return {"success": True, "note": doc}
            except Exception as exc:
                return {"success": False, "message": f"group notes error: {exc}"}

        return StructuredTool.from_function(
            func=_notes,
            name="group_notes_crud",
            description="Save, retrieve, list, or delete keyword-triggered quick-reply notes (text, image, video, or sticker path) scoped to a chat or group.",
            args_schema=GroupNotesInput,
        )
