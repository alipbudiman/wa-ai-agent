"""Self-Contained Group Games & Gimmicks Engine for wa-ai-agent.

Zero dependency on external dead servers (wa-nexus.web.app / api.imjustgood.com).
All visual cards are rendered locally via Pillow into ``playground/games/`` and
game states/inventories/leaderboards are stored in MongoDB.

Games included:
1. Matchmaker (``jodoh``) — pairs two group members with avatar/monogram composite card.
2. Animal Lookalike (``saya mirip`` / ``dia mirip``) — matches user to curated animal catalog.
3. Tebak Gambar (``tebak gambar``) — local rebus/clue card puzzles + MongoDB leaderboard.
4. Gacha Card (``gacha card``) — rarity-tiered collectible cards + MongoDB inventory.
5. Minesweeper (``minesweeper``) — interactive emoji-grid Minesweeper with flood-fill.
"""

from __future__ import annotations

import hashlib
import logging
import os
import random
import re
import uuid
from collections import deque
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from typing import Any, Literal

import requests
from langchain_core.tools import StructuredTool
from PIL import Image, ImageDraw, ImageFont
from pydantic import BaseModel, Field

from backend.infrastructure.database.database import MongoDB
from config.config import BASE_DIR, Config

logger = logging.getLogger("uvicorn.error")


def _games_output_dir() -> Path:
    d = Path(BASE_DIR, "playground", "games").resolve()
    d.mkdir(parents=True, exist_ok=True)
    return d


def _rel_path(p: Path) -> str:
    return str(p.resolve().relative_to(Path(BASE_DIR).resolve())).replace("\\", "/")


def _load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        "C:/Windows/Fonts/segoeuib.ttf" if bold else "C:/Windows/Fonts/segoeui.ttf",
        "C:/Windows/Fonts/arialbd.ttf" if bold else "C:/Windows/Fonts/arial.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    ]
    for path in candidates:
        if os.path.isfile(path):
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def _wrap_text(text: str, max_chars: int = 34) -> list[str]:
    words = (text or "").split()
    lines: list[str] = []
    cur = ""
    for w in words:
        if not cur:
            cur = w
        elif len(cur) + 1 + len(w) <= max_chars:
            cur += " " + w
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines or [""]


def _jid_user_label(jid: str) -> str:
    clean = (jid or "").strip()
    if "@" in clean:
        clean = clean.split("@", 1)[0]
    if ":" in clean:
        clean = clean.split(":", 1)[0]
    return clean or "User"


# ---------------------------------------------------------------------------
# Curated Local Datasets
# ---------------------------------------------------------------------------

ANIMAL_CATALOG: list[dict[str, Any]] = [
    {"slug": "panthera-leo", "name": "Singa (Lion)", "trait": "Karismatik, berani, dan natural leader di tongkrongan.", "color": (217, 119, 6), "badge": "KING"},
    {"slug": "felis-catus", "name": "Kucing Oren (Domestic Cat)", "trait": "Santai tapi penuh kejutan, kadang kalem kadang barbar.", "color": (234, 88, 12), "badge": "BARBAR"},
    {"slug": "ailuropoda-melanoleuca", "name": "Panda Raksasa (Giant Panda)", "trait": "Hobi rebahan & makan, tapi bikin semua orang gemes.", "color": (55, 65, 81), "badge": "CHILL"},
    {"slug": "ailurus-fulgens", "name": "Red Panda", "trait": "Ramah, enerjik, dan selalu jadi mood booster grup.", "color": (185, 28, 28), "badge": "CUTE"},
    {"slug": "canis-lupus", "name": "Serigala (Wolf)", "trait": "Setia kawan, tajam instingnya, dan jago kerja tim.", "color": (71, 85, 105), "badge": "ALPHA"},
    {"slug": "haliaeetus-leucocephalus", "name": "Elang (Bald Eagle)", "trait": "Visioner, fokus tinggi, dan peka baca situasi.", "color": (30, 64, 175), "badge": "VISION"},
    {"slug": "tursiops-truncatus", "name": "Lumba-Lumba (Dolphin)", "trait": "Cerdas, supel, dan gampang akrab sama siapa saja.", "color": (2, 132, 199), "badge": "SMART"},
    {"slug": "varanus-komodoensis", "name": "Komodo Dragon", "trait": "Kalem di luar, tapi sekali gerak langsung bikin heboh!", "color": (21, 128, 61), "badge": "LEGEND"},
    {"slug": "bradypus-variegatus", "name": "Kungkang (Sloth)", "trait": "Slow living enthusiast — yang penting selamat sampai tujuan.", "color": (101, 163, 13), "badge": "SLOW"},
    {"slug": "acinonyx-jubatus", "name": "Cheetah", "trait": "Gerak cepat (sat-set), anti ribet, langsung eksekusi.", "color": (202, 138, 4), "badge": "FAST"},
    {"slug": "aptenodytes-forsteri", "name": "Penguin Kaisar (Emperor Penguin)", "trait": "Keren, tahan banting di segala drama, tetap elegan.", "color": (15, 23, 42), "badge": "COOL"},
    {"slug": "procyon-lotor", "name": "Rakun (Raccoon)", "trait": "Kreatif, penasaran tinggi, dan sering begadang.", "color": (75, 85, 99), "badge": "NOCTURNAL"},
    {"slug": "phascolarctos-cinereus", "name": "Koala", "trait": "Cinta damai, hobi tidur siang, dan anti konflik.", "color": (100, 116, 139), "badge": "PEACE"},
    {"slug": "panthera-tigris", "name": "Harimau (Tiger)", "trait": "Tegas, penuh semangat, dan selalu tampil totalitas.", "color": (194, 65, 12), "badge": "FIERCE"},
    {"slug": "enteroctopus-dofleini", "name": "Gurita (Octopus)", "trait": "Multitasking dewa — bisa pegang banyak urusan sekaligus.", "color": (126, 34, 206), "badge": "GENIUS"},
    {"slug": "enhydra-lutris", "name": "Berang-Berang Laut (Sea Otter)", "trait": "Playful, penuh akal, dan suka bikin suasana cair.", "color": (14, 116, 144), "badge": "PLAYFUL"},
    {"slug": "lemur-catta", "name": "Lemur", "trait": "Heboh, ekspresif, dan selalu punya cerita seru.", "color": (79, 70, 229), "badge": "HYPE"},
    {"slug": "ornithorhynchus-anatinus", "name": "Platipus (Platypus)", "trait": "Unik tiada dua — pemikirannya sering out of the box!", "color": (13, 148, 136), "badge": "UNIQUE"},
    {"slug": "pavo-cristatus", "name": "Burung Merak (Peafowl)", "trait": "Stylish, percaya diri, dan selalu mencuri perhatian.", "color": (8, 145, 178), "badge": "STYLE"},
    {"slug": "loxodonta-africana", "name": "Gajah (Elephant)", "trait": "Ingatan tajam, bijaksana, dan jadi sandaran teman-teman.", "color": (82, 82, 91), "badge": "WISE"},
    {"slug": "tyrannosaurus-rex", "name": "T-Rex", "trait": "Dominan, ikonik, dan selalu meninggalkan kesan mendalam.", "color": (153, 27, 27), "badge": "BOSS"},
    {"slug": "delphinapterus-leucas", "name": "Paus Beluga", "trait": "Ceria, ekspresif, dan suka senyum di segala keadaan.", "color": (56, 189, 248), "badge": "HAPPY"},
]

TEBAK_GAMBAR_PUZZLES: list[dict[str, Any]] = [
    {"clue_left": "RAJA", "clue_right": "SINGA", "visual": "CROWN + LION", "answer": "raja singa", "hint": "R _ J _  S _ N G _", "category": "Ungkapan"},
    {"clue_left": "KAMBING", "clue_right": "HITAM", "visual": "GOAT + BLACK", "answer": "kambing hitam", "hint": "Orang yang disalahkan", "category": "Idiom"},
    {"clue_left": "BUAH", "clue_right": "TANGAN", "visual": "APPLE + HAND", "answer": "buah tangan", "hint": "Oleh-oleh dari perjalanan", "category": "Idiom"},
    {"clue_left": "NAIK", "clue_right": "DAUN", "visual": "UP ARROW + LEAF", "answer": "naik daun", "hint": "Sedang populer / terkenal", "category": "Idiom"},
    {"clue_left": "MEJA", "clue_right": "HIJAU", "visual": "TABLE + GREEN", "answer": "meja hijau", "hint": "Pengadilan", "category": "Idiom"},
    {"clue_left": "MATA", "clue_right": "HARI", "visual": "EYE + CALENDAR", "answer": "matahari", "hint": "Terbit di timur", "category": "Kata Majemuk"},
    {"clue_left": "KAKI", "clue_right": "LIMA", "visual": "FOOT + NUMBER 5", "answer": "kaki lima", "hint": "Pedagang pinggir jalan", "category": "Kata Majemuk"},
    {"clue_left": "BANTING", "clue_right": "TULANG", "visual": "SLAM + BONE", "answer": "banting tulang", "hint": "Bekerja sangat keras", "category": "Idiom"},
    {"clue_left": "GULUNG", "clue_right": "TIKAR", "visual": "ROLL + MAT", "answer": "gulung tikar", "hint": "Bangkrut / tutup usaha", "category": "Idiom"},
    {"clue_left": "KUTU", "clue_right": "BUKU", "visual": "BUG + BOOK", "answer": "kutu buku", "hint": "Orang yang hobi membaca", "category": "Idiom"},
    {"clue_left": "TANGAN", "clue_right": "KANAN", "visual": "HAND + RIGHT ARROW", "answer": "tangan kanan", "hint": "Orang kepercayaan", "category": "Idiom"},
    {"clue_left": "KEPALA", "clue_right": "BATU", "visual": "HEAD + ROCK", "answer": "kepala batu", "hint": "Susah dinasihati / keras kepala", "category": "Idiom"},
    {"clue_left": "ANAK", "clue_right": "EMAS", "visual": "CHILD + GOLD BAR", "answer": "anak emas", "hint": "Anak kesayangan", "category": "Idiom"},
    {"clue_left": "BUAH", "clue_right": "BIBIR", "visual": "FRUIT + LIPS", "answer": "buah bibir", "hint": "Jadi bahan pembicaraan", "category": "Idiom"},
    {"clue_left": "BINTANG", "clue_right": "TAMU", "visual": "STAR + GUEST", "answer": "bintang tamu", "hint": "Pengisi acara spesial", "category": "Umum"},
    {"clue_left": "LAPANG", "clue_right": "DADA", "visual": "WIDE FIELD + CHEST", "answer": "lapang dada", "hint": "Ikhlas / sabar menerima", "category": "Idiom"},
    {"clue_left": "ANGKAT", "clue_right": "KAKI", "visual": "LIFT + FOOT", "answer": "angkat kaki", "hint": "Pergi meninggalkan tempat", "category": "Idiom"},
    {"clue_left": "CARI", "clue_right": "MUKA", "visual": "MAGNIFIER + FACE", "answer": "cari muka", "hint": "Berusaha mendapat pujian atasan", "category": "Idiom"},
    {"clue_left": "DARAH", "clue_right": "DINGIN", "visual": "DROPLET + ICE CUBE", "answer": "darah dingin", "hint": "Tenang tanpa rasa takut/iba", "category": "Idiom"},
    {"clue_left": "RINGAN", "clue_right": "TANGAN", "visual": "FEATHER + HAND", "answer": "ringan tangan", "hint": "Suka menolong (atau suka memukul)", "category": "Idiom"},
    {"clue_left": "TULANG", "clue_right": "PUNGGUNG", "visual": "BONE + BACK", "answer": "tulang punggung", "hint": "Penopang utama keluarga", "category": "Idiom"},
    {"clue_left": "BESAR", "clue_right": "KEPALA", "visual": "GIANT + HEAD", "answer": "besar kepala", "hint": "Sombong", "category": "Idiom"},
    {"clue_left": "TURUN", "clue_right": "TANGAN", "visual": "DOWN ARROW + HAND", "answer": "turun tangan", "hint": "Ikut membantu menyelesaikan", "category": "Idiom"},
    {"clue_left": "PANJANG", "clue_right": "TANGAN", "visual": "RULER + HAND", "answer": "panjang tangan", "hint": "Suka mencuri", "category": "Idiom"},
]

GACHA_POOL: list[dict[str, Any]] = [
    # Common (50%)
    {"id": "c01", "name": "Kopi Sachet Warrior", "rarity": "Common", "atk": 45, "def": 40, "luck": 55, "lore": "Bertahan hidup dengan kafein jam 2 pagi."},
    {"id": "c02", "name": "Intern Debugger", "rarity": "Common", "atk": 50, "def": 45, "luck": 50, "lore": "Mengandalkan print('test') di setiap baris."},
    {"id": "c03", "name": "Warga Grup Silent Reader", "rarity": "Common", "atk": 30, "def": 75, "luck": 60, "lore": "Selalu baca chat, jarang banget muncul."},
    {"id": "c04", "name": "Tukang Stiker Receh", "rarity": "Common", "atk": 55, "def": 35, "luck": 65, "lore": "Koleksi stikernya lebih banyak dari fotonya."},
    {"id": "c05", "name": "Pejuang WiFi Gratisan", "rarity": "Common", "atk": 48, "def": 48, "luck": 52, "lore": "Signal 1 bar pun tetap gas push commit."},
    {"id": "c06", "name": "Kucing Warung", "rarity": "Common", "atk": 52, "def": 42, "luck": 70, "lore": "Duduk manis sambil menunggu gorengan jatuh."},
    # Rare (28%)
    {"id": "r01", "name": "Docker Captain", "rarity": "Rare", "atk": 72, "def": 68, "luck": 60, "lore": "'Di laptopku jalan kok!' — lalu dibungkus container."},
    {"id": "r02", "name": "Midnight Coder", "rarity": "Rare", "atk": 78, "def": 55, "luck": 64, "lore": "Produktivitas naik 300% setelah lewat tengah malam."},
    {"id": "r03", "name": "Admin Grup Galak", "rarity": "Rare", "atk": 75, "def": 74, "luck": 58, "lore": "Anti-link aktif 24/7, sekali spam langsung timeout."},
    {"id": "r04", "name": "Cyber Garong", "rarity": "Rare", "atk": 70, "def": 62, "luck": 77, "lore": "Ahli mencari promo flash sale dalam 0.2 detik."},
    {"id": "r05", "name": "MongoDB Sage", "rarity": "Rare", "atk": 69, "def": 76, "luck": 66, "lore": "Penjaga index TTL dan aggregation pipeline."},
    # Epic (14%)
    {"id": "e01", "name": "Fullstack Alchemist", "rarity": "Epic", "atk": 86, "def": 82, "luck": 78, "lore": "Menyatukan Go, Python, dan UI tanpa bug di hari Jumat."},
    {"id": "e02", "name": "Garuda Cyber Knight", "rarity": "Epic", "atk": 90, "def": 84, "luck": 80, "lore": "Pelindung server produksi dari serangan DDOS."},
    {"id": "e03", "name": "Gatotkaca Mech-09", "rarity": "Epic", "atk": 92, "def": 88, "luck": 72, "lore": "Otot kawat tulang titanium, terbang menembus cloud."},
    {"id": "e04", "name": "Prompt Architect", "rarity": "Epic", "atk": 84, "def": 79, "luck": 89, "lore": "Satu kalimatnya mengubah chaos menjadi sistem rapi."},
    # Legendary (6%)
    {"id": "l01", "name": "Naga Nusantara Prime", "rarity": "Legendary", "atk": 96, "def": 94, "luck": 91, "lore": "Penjaga pusaka digital yang muncul setiap gerhana deploy."},
    {"id": "l02", "name": "Zero-Bug Architect", "rarity": "Legendary", "atk": 95, "def": 97, "luck": 93, "lore": "Semua unit test hijau pada percobaan pertama."},
    {"id": "l03", "name": "Quantum Barista", "rarity": "Legendary", "atk": 94, "def": 90, "luck": 96, "lore": "Meracik kopi superposisi yang bikin bug hilang sendiri."},
    # Mythic (2%)
    {"id": "m01", "name": "Celestial AI Sovereign", "rarity": "Mythic", "atk": 99, "def": 99, "luck": 99, "lore": "Entitas langka tingkat dewa yang menguasai semua dimensi chat."},
    {"id": "m02", "name": "Golden Komodo Emperor", "rarity": "Mythic", "atk": 100, "def": 98, "luck": 98, "lore": "Kartu terlangka di seluruh arsip — aura keberuntungan +999%."},
]

RARITY_STYLES: dict[str, dict[str, Any]] = {
    "Common": {"bg": (30, 41, 59), "border": (148, 163, 184), "accent": (203, 213, 225), "stars": "★"},
    "Rare": {"bg": (23, 37, 84), "border": (59, 130, 246), "accent": (147, 197, 253), "stars": "★★"},
    "Epic": {"bg": (59, 7, 100), "border": (168, 85, 247), "accent": (216, 180, 254), "stars": "★★★"},
    "Legendary": {"bg": (69, 26, 3), "border": (245, 158, 11), "accent": (253, 230, 138), "stars": "★★★★"},
    "Mythic": {"bg": (76, 5, 25), "border": (244, 63, 94), "accent": (254, 205, 211), "stars": "★★★★★"},
}


# ---------------------------------------------------------------------------
# Tool Input Schemas
# ---------------------------------------------------------------------------

class MatchmakerInput(BaseModel):
    chat_jid: str = Field(description="Group or chat JID where the game is played.")
    member1: str | None = Field(default=None, description="Optional first participant JID or name (random from group if omitted).")
    member2: str | None = Field(default=None, description="Optional second participant JID or name (random from group if omitted).")
    send_to_chat: bool = Field(default=True, description="Whether to immediately send the generated matchmaker card to WhatsApp.")


class AnimalLookalikeInput(BaseModel):
    chat_jid: str = Field(description="Target chat or group JID.")
    target_user: str = Field(description="Target user JID or display name (e.g. sender for 'saya mirip' or mentioned user for 'dia mirip').")
    target_name: str | None = Field(default=None, description="Optional friendly display name of the target user.")
    send_to_chat: bool = Field(default=True, description="Whether to send the generated card directly to WhatsApp.")


class TebakGambarInput(BaseModel):
    chat_jid: str = Field(description="Target chat or group JID.")
    action: Literal["start", "answer", "hint", "stop", "leaderboard"] = Field(
        default="start",
        description="Game action: start a new puzzle, submit an answer, get a hint, stop active game, or view leaderboard.",
    )
    guess: str | None = Field(default=None, description="User's answer text when action='answer'.")
    player_jid: str | None = Field(default=None, description="Player's WhatsApp JID for scoring.")
    player_name: str | None = Field(default=None, description="Optional player display name.")
    send_to_chat: bool = Field(default=True, description="Whether to send the generated puzzle image to WhatsApp when starting.")


class GachaCardInput(BaseModel):
    chat_jid: str = Field(description="Target chat or group JID.")
    player_jid: str = Field(description="Player's WhatsApp JID.")
    action: Literal["draw", "inventory"] = Field(default="draw", description="'draw' a new card or view 'inventory'.")
    player_name: str | None = Field(default=None, description="Optional player display name.")
    send_to_chat: bool = Field(default=True, description="Whether to send the drawn card image to WhatsApp.")


class MinesweeperInput(BaseModel):
    chat_jid: str = Field(description="Target chat or group JID.")
    action: Literal["start", "reveal", "flag", "status", "stop"] = Field(
        default="start",
        description="Minesweeper action: start new board, reveal (row,col), flag (row,col), status, or stop.",
    )
    row: int | None = Field(default=None, ge=1, le=8, description="1-based row number for reveal/flag.")
    col: int | None = Field(default=None, ge=1, le=8, description="1-based column number for reveal/flag.")
    size: int = Field(default=5, ge=4, le=8, description="Grid size N (NxN) for start (default 5).")
    mines: int = Field(default=5, ge=2, le=20, description="Number of mines for start (default 5).")


# ---------------------------------------------------------------------------
# Game Engine Implementation
# ---------------------------------------------------------------------------

class GroupGamesEngine:
    SESSIONS_COL = "game_sessions"
    SCORES_COL = "game_scores"
    GACHA_COL = "gacha_inventory"
    MINESWEEPER_COL = "minesweeper_sessions"

    def __init__(self, wa_integration=None):
        self.config = Config()
        self.db = MongoDB()
        self.wa_integration = wa_integration
        self.go_base_url = self._resolve_go_base_url()

    def _resolve_go_base_url(self) -> str:
        explicit = (os.getenv("GO_API_BASE_URL") or "").strip().rstrip("/")
        if explicit:
            return explicit
        env_host = (os.getenv("GIN_SERVER_HOST") or "").strip()
        env_port = (os.getenv("GIN_SERVER_PORT") or "").strip()
        if env_host:
            port = env_port or "8001"
            return f"http://{env_host}:{port}"
        try:
            gin_cfg = self.config.get_gin_server_config()
            host = (gin_cfg.host or "").strip() or "127.0.0.1"
            port = str(gin_cfg.port or "8001").strip()
            return f"http://{host}:{port}"
        except Exception:
            return "http://127.0.0.1:8001"

    # --- Helpers ---

    def _fetch_group_participants(self, group_jid: str) -> list[str]:
        if not group_jid.endswith("@g.us"):
            return []
        try:
            from urllib.parse import quote

            resp = requests.get(f"{self.go_base_url}/v1/group/info/{quote(group_jid, safe='')}", timeout=10)
            if resp.status_code != 200:
                return []
            payload = resp.json()
            data_obj = payload.get("data") if isinstance(payload, dict) else None
            detail = (data_obj.get("detail") if isinstance(data_obj, dict) else None) or payload.get("group") or payload
            participants = detail.get("participants") or []
            jids = []
            for p in participants:
                j = p.get("jid") if isinstance(p, dict) else str(p)
                if j:
                    jids.append(j)
            return jids
        except Exception as exc:
            logger.debug("fetch_group_participants failed: %s", exc)
            return []

    def _fetch_avatar_image(self, target_jid: str, size: int = 240, label: str = "U") -> Image.Image:
        """Try fetching WhatsApp profile photo via Go API; fallback to crisp local monogram tile."""
        if target_jid:
            try:
                from urllib.parse import quote

                resp = requests.get(f"{self.go_base_url}/v1/contact/picture/{quote(target_jid, safe='')}", timeout=6)
                if resp.status_code == 200:
                    payload = resp.json()
                    data_obj = payload.get("data") if isinstance(payload, dict) else None
                    url = (
                        (data_obj.get("url") if isinstance(data_obj, dict) else None)
                        or payload.get("url")
                        or (payload.get("picture") or {}).get("url")
                    )
                    if url:
                        img_resp = requests.get(url, timeout=8)
                        if img_resp.status_code == 200 and img_resp.content:
                            img = Image.open(BytesIO(img_resp.content)).convert("RGB")
                            return img.resize((size, size))
            except Exception:
                pass
        # Deterministic pastel/vibrant monogram avatar fallback
        digest = hashlib.sha256((target_jid or label).encode("utf-8")).digest()
        bg = (40 + digest[0] % 150, 40 + digest[1] % 150, 60 + digest[2] % 150)
        tile = Image.new("RGB", (size, size), bg)
        draw = ImageDraw.Draw(tile)
        draw.ellipse((14, 14, size - 14, size - 14), outline=(255, 255, 255), width=5)
        initials = (re.sub(r"[^A-Za-z0-9]", "", label)[:2] or "WA").upper()
        font = _load_font(size // 3, bold=True)
        bbox = draw.textbbox((0, 0), initials, font=font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        draw.text(((size - tw) // 2, (size - th) // 2 - 6), initials, fill=(255, 255, 255), font=font)
        return tile

    def _send_image_result(self, chat_jid: str, rel_file_path: str, caption: str, mentions: list[str] | None = None) -> None:
        if self.wa_integration is not None:
            try:
                self.wa_integration.request_send_file(
                    number=chat_jid,
                    file_path=rel_file_path,
                    caption=caption,
                    sender=chat_jid,
                    hitl=False,
                    mode="image",
                    mentions=mentions or [],
                )
                return
            except Exception as exc:
                logger.warning("games send via wa_integration failed: %s", exc)
        try:
            requests.post(
                f"{self.go_base_url}/v1/message/send-file",
                json={
                    "number": chat_jid,
                    "file_path": rel_file_path,
                    "caption": caption,
                    "mode": "image",
                    "mentions": mentions or [],
                },
                timeout=15,
            )
        except Exception as exc:
            logger.debug("games fallback HTTP send-file failed: %s", exc)

    # ------------------------------------------------------------------
    # 1. JODOH / MATCHMAKER
    # ------------------------------------------------------------------

    def run_matchmaker(
        self,
        chat_jid: str,
        member1: str | None = None,
        member2: str | None = None,
        send_to_chat: bool = True,
    ) -> dict[str, Any]:
        p1 = (member1 or "").strip()
        p2 = (member2 or "").strip()
        if not p1 or not p2:
            participants = self._fetch_group_participants(chat_jid)
            pool = [p for p in participants if p not in {p1, p2}]
            random.shuffle(pool)
            if not p1 and pool:
                p1 = pool.pop()
            if not p2 and pool:
                p2 = pool.pop()
        if not p1:
            p1 = "Member A"
        if not p2:
            p2 = "Member B"

        label1 = _jid_user_label(p1)
        label2 = _jid_user_label(p2)
        day_seed = f"{min(label1, label2)}:{max(label1, label2)}:{datetime.now(timezone.utc).strftime('%Y-%m-%d')}"
        score = int(hashlib.sha256(day_seed.encode("utf-8")).hexdigest()[:6], 16) % 101

        if score >= 90:
            tier, note = "SOULMATE ABADI", "Langsung sebar undangan nih!"
        elif score >= 75:
            tier, note = "COCOK BANGET", "Chemistry-nya tembus awan!"
        elif score >= 55:
            tier, note = "BERPOTENSI JADIAN", "Tinggal sering-sering ngopi bareng."
        elif score >= 35:
            tier, note = "FRIENDZONE TIPIS", "Butuh usaha ekstra biar naik level."
        else:
            tier, note = "TOM & JERRY", "Sering ribut tapi diam-diam kangen!"

        # Render composite card
        w, h = 900, 460
        card = Image.new("RGB", (w, h), (24, 24, 37))
        draw = ImageDraw.Draw(card)
        draw.rounded_rectangle((16, 16, w - 16, h - 16), radius=24, fill=(35, 32, 56), outline=(244, 114, 182), width=4)

        av1 = self._fetch_avatar_image(p1 if "@" in p1 else "", 220, label1)
        av2 = self._fetch_avatar_image(p2 if "@" in p2 else "", 220, label2)
        card.paste(av1, (65, 110))
        card.paste(av2, (w - 65 - 220, 110))
        draw.rectangle((63, 108, 287, 332), outline=(251, 207, 232), width=4)
        draw.rectangle((w - 287, 108, w - 63, 332), outline=(251, 207, 232), width=4)

        f_title = _load_font(34, bold=True)
        f_score = _load_font(56, bold=True)
        f_tier = _load_font(24, bold=True)
        f_name = _load_font(22, bold=True)
        f_sub = _load_font(20, bold=False)

        title = "MATCHMAKER JODOH"
        tb = draw.textbbox((0, 0), title, font=f_title)
        draw.text(((w - (tb[2] - tb[0])) // 2, 34), title, fill=(249, 168, 212), font=f_title)

        pct = f"{score}%"
        pb = draw.textbbox((0, 0), pct, font=f_score)
        draw.text(((w - (pb[2] - pb[0])) // 2, 160), pct, fill=(255, 255, 255), font=f_score)

        trb = draw.textbbox((0, 0), tier, font=f_tier)
        draw.text(((w - (trb[2] - trb[0])) // 2, 235), tier, fill=(253, 224, 71), font=f_tier)

        # Names under avatars
        n1 = f"@{label1[:16]}"
        n2 = f"@{label2[:16]}"
        b1 = draw.textbbox((0, 0), n1, font=f_name)
        b2 = draw.textbbox((0, 0), n2, font=f_name)
        draw.text((65 + (220 - (b1[2] - b1[0])) // 2, 346), n1, fill=(241, 245, 249), font=f_name)
        draw.text((w - 285 + (220 - (b2[2] - b2[0])) // 2, 346), n2, fill=(241, 245, 249), font=f_name)

        nb = draw.textbbox((0, 0), note, font=f_sub)
        draw.text(((w - (nb[2] - nb[0])) // 2, 396), note, fill=(203, 213, 225), font=f_sub)

        out_path = _games_output_dir() / f"jodoh_{uuid.uuid4().hex[:8]}.png"
        card.save(out_path, format="PNG")
        rel = _rel_path(out_path)

        mentions = [x for x in (p1, p2) if "@" in x]
        caption = (
            f"💘 *Matchmaker Jodoh*\n"
            f"@{label1} ❤️ @{label2}\n"
            f"Kecocokan: *{score}%* ({tier})\n"
            f"_{note}_"
        )
        if send_to_chat and chat_jid:
            self._send_image_result(chat_jid, rel, caption, mentions=mentions)
        return {
            "success": True,
            "game": "jodoh",
            "member1": p1,
            "member2": p2,
            "score": score,
            "tier": tier,
            "caption": caption,
            "mentions": mentions,
            "file_path": rel,
        }

    # ------------------------------------------------------------------
    # 2. SAYA MIRIP / DIA MIRIP (ANIMAL LOOKALIKE)
    # ------------------------------------------------------------------

    def run_animal_lookalike(
        self,
        chat_jid: str,
        target_user: str,
        target_name: str | None = None,
        send_to_chat: bool = True,
    ) -> dict[str, Any]:
        label = (target_name or "").strip() or _jid_user_label(target_user)
        seed_str = f"mirip:{target_user}:{datetime.now(timezone.utc).strftime('%Y-%m-%d')}"
        idx = int(hashlib.sha256(seed_str.encode("utf-8")).hexdigest()[:8], 16) % len(ANIMAL_CATALOG)
        animal = ANIMAL_CATALOG[idx]
        similarity = 68 + (int(hashlib.sha256((seed_str + ':sim').encode("utf-8")).hexdigest()[:4], 16) % 32)

        w, h = 760, 440
        bg_r, bg_g, bg_b = animal["color"]
        card = Image.new("RGB", (w, h), (17, 24, 39))
        draw = ImageDraw.Draw(card)
        draw.rounded_rectangle((16, 16, w - 16, h - 16), radius=22, fill=(28, 35, 51), outline=(bg_r, bg_g, bg_b), width=5)

        av = self._fetch_avatar_image(target_user if "@" in target_user else "", 210, label)
        card.paste(av, (50, 115))
        draw.rectangle((48, 113, 262, 327), outline=(bg_r, bg_g, bg_b), width=4)

        f_hdr = _load_font(28, bold=True)
        f_ani = _load_font(32, bold=True)
        f_badge = _load_font(20, bold=True)
        f_body = _load_font(21, bold=False)

        draw.text((48, 36), f"ANIMAL LOOKALIKE SCANNER", fill=(148, 163, 184), font=f_hdr)
        draw.rounded_rectangle((w - 190, 34, w - 42, 76), radius=12, fill=(bg_r, bg_g, bg_b))
        bb = draw.textbbox((0, 0), animal["badge"], font=f_badge)
        draw.text((w - 190 + (148 - (bb[2] - bb[0])) // 2, 43), animal["badge"], fill=(255, 255, 255), font=f_badge)

        draw.text((295, 115), f"@{label[:20]}", fill=(226, 232, 240), font=f_badge)
        draw.text((295, 152), animal["name"], fill=(255, 255, 255), font=f_ani)
        draw.text((295, 202), f"Kemiripan: {similarity}%", fill=(250, 204, 21), font=f_badge)

        y = 248
        for line in _wrap_text(animal["trait"], 32):
            draw.text((295, y), line, fill=(203, 213, 225), font=f_body)
            y += 30

        out_path = _games_output_dir() / f"mirip_{uuid.uuid4().hex[:8]}.png"
        card.save(out_path, format="PNG")
        rel = _rel_path(out_path)

        mentions = [target_user] if "@" in target_user else []
        caption = (
            f"🐾 *Hasil Scanner Mirip Hewan*\n"
            f"Target: @{_jid_user_label(target_user)}\n"
            f"Mirip: *{animal['name']}* ({similarity}%)\n"
            f"Sifat: _{animal['trait']}_"
        )
        if send_to_chat and chat_jid:
            self._send_image_result(chat_jid, rel, caption, mentions=mentions)
        return {
            "success": True,
            "game": "animal_lookalike",
            "animal": animal["name"],
            "similarity": similarity,
            "caption": caption,
            "mentions": mentions,
            "file_path": rel,
        }

    # ------------------------------------------------------------------
    # 3. TEBAK GAMBAR (LOCAL REBUS PUZZLE + LEADERBOARD)
    # ------------------------------------------------------------------

    def _render_tebak_gambar_card(self, puzzle: dict[str, Any]) -> str:
        w, h = 820, 440
        card = Image.new("RGB", (w, h), (15, 23, 42))
        draw = ImageDraw.Draw(card)
        draw.rounded_rectangle((14, 14, w - 14, h - 14), radius=24, fill=(30, 41, 59), outline=(56, 189, 248), width=4)

        f_title = _load_font(32, bold=True)
        f_clue = _load_font(42, bold=True)
        f_plus = _load_font(54, bold=True)
        f_sub = _load_font(22, bold=False)

        hdr = f"TEBAK GAMBAR  |  {puzzle['category'].upper()}"
        hb = draw.textbbox((0, 0), hdr, font=f_title)
        draw.text(((w - (hb[2] - hb[0])) // 2, 32), hdr, fill=(56, 189, 248), font=f_title)

        # Left visual box
        draw.rounded_rectangle((46, 115, 366, 305), radius=18, fill=(51, 65, 85), outline=(148, 163, 184), width=3)
        # Right visual box
        draw.rounded_rectangle((454, 115, 774, 305), radius=18, fill=(51, 65, 85), outline=(148, 163, 184), width=3)

        # Plus sign in middle
        pb = draw.textbbox((0, 0), "+", font=f_plus)
        draw.text(((w - (pb[2] - pb[0])) // 2, 178), "+", fill=(250, 204, 21), font=f_plus)

        # Masked/pictorial prompt inside boxes (scrambled letters + visual clue so it's genuinely a puzzle!)
        left_visual, right_visual = (puzzle["visual"].split("+", 1) + ["?"])[:2]
        lv = left_visual.strip()
        rv = right_visual.strip()
        lb = draw.textbbox((0, 0), lv, font=f_clue if len(lv) <= 8 else _load_font(30, bold=True))
        rb = draw.textbbox((0, 0), rv, font=f_clue if len(rv) <= 8 else _load_font(30, bold=True))
        fl = f_clue if len(lv) <= 8 else _load_font(30, bold=True)
        fr = f_clue if len(rv) <= 8 else _load_font(30, bold=True)
        draw.text((46 + (320 - (lb[2] - lb[0])) // 2, 182), lv, fill=(255, 255, 255), font=fl)
        draw.text((454 + (320 - (rb[2] - rb[0])) // 2, 182), rv, fill=(255, 255, 255), font=fr)

        # Answer length boxes
        words = puzzle["answer"].split()
        mask = "   ".join(" ".join("_" for _ in word) for word in words)
        mb = draw.textbbox((0, 0), mask, font=f_title)
        draw.text(((w - (mb[2] - mb[0])) // 2, 336), mask, fill=(253, 224, 71), font=f_title)

        footer = "Jawab dengan: /tebak-gambar jawab <jawaban>  |  /tebak-gambar hint"
        fb = draw.textbbox((0, 0), footer, font=f_sub)
        draw.text(((w - (fb[2] - fb[0])) // 2, 390), footer, fill=(148, 163, 184), font=f_sub)

        out_path = _games_output_dir() / f"tebak_{uuid.uuid4().hex[:8]}.png"
        card.save(out_path, format="PNG")
        return _rel_path(out_path)

    def run_tebak_gambar(
        self,
        chat_jid: str,
        action: str = "start",
        guess: str | None = None,
        player_jid: str | None = None,
        player_name: str | None = None,
        send_to_chat: bool = True,
    ) -> dict[str, Any]:
        sess_col = self.db.get_collection(self.SESSIONS_COL)
        score_col = self.db.get_collection(self.SCORES_COL)
        key = {"chat_jid": chat_jid, "game": "tebak_gambar"}

        if action == "leaderboard":
            rows = list(score_col.find({"chat_jid": chat_jid, "game": "tebak_gambar"}, {"_id": 0}).sort("points", -1).limit(10))
            if not rows:
                return {"success": True, "message": "🏆 Leaderboard Tebak Gambar masih kosong di chat ini. Mulai dengan `/tebak-gambar start`!"}
            lines = ["🏆 *Leaderboard Tebak Gambar*"]
            for i, r in enumerate(rows, 1):
                lines.append(f"{i}. {r.get('player_name') or _jid_user_label(r.get('player_jid',''))} — *{r.get('points', 0)} pts* ({r.get('wins', 0)} menang)")
            return {"success": True, "leaderboard": rows, "message": "\n".join(lines)}

        if action == "stop":
            existing = sess_col.find_one(key)
            if not existing:
                return {"success": False, "message": "Tidak ada sesi Tebak Gambar aktif di chat ini."}
            ans = existing.get("answer", "")
            sess_col.delete_one(key)
            return {"success": True, "message": f"🛑 Sesi Tebak Gambar dihentikan. Jawabannya adalah: *{ans.upper()}*."}

        if action == "hint":
            existing = sess_col.find_one(key)
            if not existing:
                return {"success": False, "message": "Belum ada soal aktif. Mulai dengan `/tebak-gambar start`."}
            return {"success": True, "message": f"💡 *Hint:* {existing.get('hint', 'Coba gabungkan kedua petunjuk di gambar!')}"}

        if action == "answer":
            existing = sess_col.find_one(key)
            if not existing:
                return {"success": False, "message": "Belum ada soal Tebak Gambar aktif. Ketik `/tebak-gambar start` dulu!"}
            clean_guess = re.sub(r"\s+", " ", (guess or "").strip().lower())
            expected = re.sub(r"\s+", " ", str(existing.get("answer") or "").strip().lower())
            if not clean_guess:
                return {"success": False, "message": "Masukkan tebakanmu, contoh: `/tebak-gambar jawab kambing hitam`."}
            if clean_guess == expected or clean_guess.replace(" ", "") == expected.replace(" ", ""):
                sess_col.delete_one(key)
                pjid = (player_jid or chat_jid).strip()
                pname = (player_name or "").strip() or _jid_user_label(pjid)
                score_col.update_one(
                    {"chat_jid": chat_jid, "game": "tebak_gambar", "player_jid": pjid},
                    {
                        "$inc": {"points": 10, "wins": 1},
                        "$set": {"player_name": pname, "updated_at": datetime.now(timezone.utc)},
                    },
                    upsert=True,
                )
                return {
                    "success": True,
                    "correct": True,
                    "answer": expected,
                    "message": f"🎉 *BENAR!* Selamat @{_jid_user_label(pjid)} (+10 poin)!\nJawaban: *{expected.upper()}*\nMain lagi dengan `/tebak-gambar start`.",
                    "mentions": [pjid] if "@" in pjid else [],
                }
            return {
                "success": True,
                "correct": False,
                "message": f"❌ Belum tepat (`{guess}`). Coba lagi atau ketik `/tebak-gambar hint`!",
            }

        # start
        puzzle = random.choice(TEBAK_GAMBAR_PUZZLES)
        rel_path = self._render_tebak_gambar_card(puzzle)
        sess_col.update_one(
            key,
            {
                "$set": {
                    "chat_jid": chat_jid,
                    "game": "tebak_gambar",
                    "answer": puzzle["answer"],
                    "hint": puzzle["hint"],
                    "category": puzzle["category"],
                    "file_path": rel_path,
                    "started_at": datetime.now(timezone.utc),
                }
            },
            upsert=True,
        )
        caption = (
            f"🖼️ *Tebak Gambar Dimulai!*\n"
            f"Kategori: *{puzzle['category']}*\n"
            f"Petunjuk visual: `{puzzle['visual']}`\n"
            f"Jawab: `/tebak-gambar jawab <tebakan>` | Hint: `/tebak-gambar hint`"
        )
        if send_to_chat and chat_jid:
            self._send_image_result(chat_jid, rel_path, caption)
        return {
            "success": True,
            "game": "tebak_gambar",
            "action": "start",
            "category": puzzle["category"],
            "file_path": rel_path,
            "caption": caption,
            "message": caption,
        }

    # ------------------------------------------------------------------
    # 4. GACHA CARD (COLLECTIBLE CARDS + INVENTORY)
    # ------------------------------------------------------------------

    def _roll_gacha_card(self) -> dict[str, Any]:
        roll = random.random() * 100.0
        if roll < 2.0:
            rarity = "Mythic"
        elif roll < 8.0:
            rarity = "Legendary"
        elif roll < 22.0:
            rarity = "Epic"
        elif roll < 50.0:
            rarity = "Rare"
        else:
            rarity = "Common"
        candidates = [c for c in GACHA_POOL if c["rarity"] == rarity]
        return random.choice(candidates or GACHA_POOL)

    def _render_gacha_card(self, card_data: dict[str, Any], owner_label: str) -> str:
        style = RARITY_STYLES[card_data["rarity"]]
        w, h = 600, 820
        img = Image.new("RGB", (w, h), style["bg"])
        draw = ImageDraw.Draw(img)
        draw.rounded_rectangle((18, 18, w - 18, h - 18), radius=28, fill=style["bg"], outline=style["border"], width=8)
        draw.rounded_rectangle((36, 36, w - 36, h - 36), radius=20, outline=style["accent"], width=2)

        f_rar = _load_font(26, bold=True)
        f_name = _load_font(34, bold=True)
        f_emblem = _load_font(68, bold=True)
        f_stat = _load_font(24, bold=True)
        f_lore = _load_font(21, bold=False)

        header = f"{card_data['rarity'].upper()}  {style['stars']}"
        hb = draw.textbbox((0, 0), header, font=f_rar)
        draw.text(((w - (hb[2] - hb[0])) // 2, 54), header, fill=style["accent"], font=f_rar)

        # Emblem artwork box
        draw.rounded_rectangle((70, 110, w - 70, 410), radius=20, fill=(15, 23, 42), outline=style["border"], width=4)
        initials = "".join(word[0] for word in card_data["name"].split()[:2]).upper()
        eb = draw.textbbox((0, 0), initials, font=f_emblem)
        draw.text(((w - (eb[2] - eb[0])) // 2, 200), initials, fill=style["border"], font=f_emblem)
        id_tag = f"#{card_data['id'].upper()}"
        ib = draw.textbbox((0, 0), id_tag, font=f_stat)
        draw.text(((w - (ib[2] - ib[0])) // 2, 340), id_tag, fill=style["accent"], font=f_stat)

        # Card Name
        y_name = 438
        for line in _wrap_text(card_data["name"], 22):
            nb = draw.textbbox((0, 0), line, font=f_name)
            draw.text(((w - (nb[2] - nb[0])) // 2, y_name), line, fill=(255, 255, 255), font=f_name)
            y_name += 42

        # Stats bar
        stats_text = f"ATK {card_data['atk']}   |   DEF {card_data['def']}   |   LUCK {card_data['luck']}"
        sb = draw.textbbox((0, 0), stats_text, font=f_stat)
        draw.rounded_rectangle((62, 535, w - 62, 590), radius=12, fill=(15, 23, 42), outline=style["border"], width=2)
        draw.text(((w - (sb[2] - sb[0])) // 2, 548), stats_text, fill=(250, 204, 21), font=f_stat)

        # Lore
        y_lore = 620
        for line in _wrap_text(card_data["lore"], 36):
            lb = draw.textbbox((0, 0), line, font=f_lore)
            draw.text(((w - (lb[2] - lb[0])) // 2, y_lore), line, fill=(226, 232, 240), font=f_lore)
            y_lore += 30

        footer = f"Pulled by @{owner_label[:20]}"
        fb = draw.textbbox((0, 0), footer, font=f_lore)
        draw.text(((w - (fb[2] - fb[0])) // 2, 748), footer, fill=style["accent"], font=f_lore)

        out_path = _games_output_dir() / f"gacha_{uuid.uuid4().hex[:8]}.png"
        img.save(out_path, format="PNG")
        return _rel_path(out_path)

    def run_gacha_card(
        self,
        chat_jid: str,
        player_jid: str,
        action: str = "draw",
        player_name: str | None = None,
        send_to_chat: bool = True,
    ) -> dict[str, Any]:
        col = self.db.get_collection(self.GACHA_COL)
        pjid = (player_jid or chat_jid).strip()
        label = (player_name or "").strip() or _jid_user_label(pjid)

        if action == "inventory":
            docs = list(col.find({"player_jid": pjid}, {"_id": 0}).sort("count", -1))
            if not docs:
                return {"success": True, "cards": [], "message": f"🎒 Koleksi gacha @{label} masih kosong! Tarik kartu pertama dengan `/gacha-card`."}
            total = sum(int(d.get("count", 1)) for d in docs)
            lines = [f"🎒 *Koleksi Gacha @{label}* ({len(docs)} unik / {total} total):"]
            for d in docs[:15]:
                lines.append(f"• [{d.get('rarity')}] *{d.get('name')}* x{d.get('count', 1)}")
            return {"success": True, "cards": docs, "message": "\n".join(lines), "mentions": [pjid] if "@" in pjid else []}

        card = self._roll_gacha_card()
        rel_path = self._render_gacha_card(card, label)
        col.update_one(
            {"player_jid": pjid, "card_id": card["id"]},
            {
                "$inc": {"count": 1},
                "$set": {
                    "player_name": label,
                    "name": card["name"],
                    "rarity": card["rarity"],
                    "atk": card["atk"],
                    "def": card["def"],
                    "luck": card["luck"],
                    "last_pulled_at": datetime.now(timezone.utc),
                },
            },
            upsert=True,
        )
        stars = RARITY_STYLES[card["rarity"]]["stars"]
        caption = (
            f"🎴 *GACHA CARD PULL!*\n"
            f"Player: @{_jid_user_label(pjid)}\n"
            f"Kartu: *{card['name']}*\n"
            f"Rarity: *{card['rarity']}* {stars}\n"
            f"ATK {card['atk']} | DEF {card['def']} | LUCK {card['luck']}\n"
            f"_{card['lore']}_"
        )
        mentions = [pjid] if "@" in pjid else []
        if send_to_chat and chat_jid:
            self._send_image_result(chat_jid, rel_path, caption, mentions=mentions)
        return {
            "success": True,
            "game": "gacha_card",
            "card": card,
            "file_path": rel_path,
            "caption": caption,
            "message": caption,
            "mentions": mentions,
        }

    # ------------------------------------------------------------------
    # 5. MINESWEEPER (INTERACTIVE EMOJI GRID)
    # ------------------------------------------------------------------

    _NUM_EMOJI = {0: "▫️", 1: "1️⃣", 2: "2️⃣", 3: "3️⃣", 4: "4️⃣", 5: "5️⃣", 6: "6️⃣", 7: "7️⃣", 8: "8️⃣"}

    @classmethod
    def _render_minesweeper_board(cls, state: dict[str, Any], reveal_all: bool = False) -> str:
        size = int(state["size"])
        mines = {tuple(m) for m in state["mines"]}
        revealed = {tuple(r) for r in state["revealed"]}
        flagged = {tuple(f) for f in state["flagged"]}
        exploded = tuple(state["exploded"]) if state.get("exploded") else None

        header = "⬛" + "".join(cls._NUM_EMOJI[c + 1] for c in range(size))
        rows = [header]
        for r in range(size):
            line = [cls._NUM_EMOJI[r + 1]]
            for c in range(size):
                pos = (r, c)
                if exploded == pos:
                    line.append("💥")
                elif reveal_all and pos in mines:
                    line.append("💣")
                elif pos in revealed:
                    adj = sum(
                        1
                        for dr in (-1, 0, 1)
                        for dc in (-1, 0, 1)
                        if (dr or dc) and (r + dr, c + dc) in mines
                    )
                    line.append(cls._NUM_EMOJI[adj])
                elif pos in flagged:
                    line.append("🚩")
                else:
                    line.append("⬜")
            rows.append("".join(line))
        return "\n".join(rows)

    def run_minesweeper(
        self,
        chat_jid: str,
        action: str = "start",
        row: int | None = None,
        col: int | None = None,
        size: int = 5,
        mines: int = 5,
    ) -> dict[str, Any]:
        col_db = self.db.get_collection(self.MINESWEEPER_COL)
        key = {"chat_jid": chat_jid}

        if action == "stop":
            col_db.delete_one(key)
            return {"success": True, "message": "🛑 Sesi Minesweeper dihentikan."}

        if action == "start":
            n = max(4, min(int(size), 8))
            m_count = max(2, min(int(mines), n * n - 4))
            all_cells = [(r, c) for r in range(n) for c in range(n)]
            mine_cells = [list(pos) for pos in random.sample(all_cells, m_count)]
            doc = {
                "chat_jid": chat_jid,
                "size": n,
                "mines": mine_cells,
                "revealed": [],
                "flagged": [],
                "status": "active",
                "exploded": None,
                "updated_at": datetime.now(timezone.utc),
            }
            col_db.update_one(key, {"$set": doc}, upsert=True)
            board = self._render_minesweeper_board(doc)
            msg = (
                f"💣 *Minesweeper {n}x{n}* ({m_count} ranjau)\n\n"
                f"{board}\n\n"
                f"Buka sel: `/minesweeper open <baris> <kolom>`\n"
                f"Tandai bendera: `/minesweeper flag <baris> <kolom>`"
            )
            return {"success": True, "status": "active", "board": board, "message": msg}

        state = col_db.find_one(key)
        if not state:
            return {"success": False, "message": "Belum ada papan Minesweeper aktif. Mulai dengan `/minesweeper start`!"}

        if action == "status":
            board = self._render_minesweeper_board(state, reveal_all=(state.get("status") != "active"))
            return {"success": True, "status": state.get("status"), "board": board, "message": f"💣 *Minesweeper*\n\n{board}"}

        if state.get("status") != "active":
            return {"success": False, "message": "Game sebelumnya sudah selesai. Mulai baru dengan `/minesweeper start`."}

        n = int(state["size"])
        if row is None or col is None or not (1 <= row <= n) or not (1 <= col <= n):
            return {"success": False, "message": f"Koordinat harus antara 1 sampai {n} (contoh: `/minesweeper open 2 3`)."}

        r0, c0 = row - 1, col - 1
        mines_set = {tuple(m) for m in state["mines"]}
        revealed_set = {tuple(x) for x in state["revealed"]}
        flagged_set = {tuple(x) for x in state["flagged"]}

        if action == "flag":
            if (r0, c0) in revealed_set:
                return {"success": False, "message": f"Sel ({row},{col}) sudah terbuka."}
            if (r0, c0) in flagged_set:
                flagged_set.remove((r0, c0))
            else:
                flagged_set.add((r0, c0))
            state["flagged"] = [list(x) for x in flagged_set]
            col_db.update_one(key, {"$set": {"flagged": state["flagged"], "updated_at": datetime.now(timezone.utc)}})
            board = self._render_minesweeper_board(state)
            return {"success": True, "status": "active", "board": board, "message": f"🚩 Bendera diperbarui di ({row},{col})\n\n{board}"}

        # action == "reveal"
        if (r0, c0) in mines_set:
            state["status"] = "lost"
            state["exploded"] = [r0, c0]
            col_db.update_one(key, {"$set": {"status": "lost", "exploded": [r0, c0], "updated_at": datetime.now(timezone.utc)}})
            board = self._render_minesweeper_board(state, reveal_all=True)
            return {
                "success": True,
                "status": "lost",
                "board": board,
                "message": f"💥 *BOOM! Kamu menginjak ranjau di ({row},{col})!*\n\n{board}\n\nMain lagi: `/minesweeper start`",
            }

        # Flood-fill reveal for 0-adjacent cells
        queue: deque[tuple[int, int]] = deque([(r0, c0)])
        while queue:
            cr, cc = queue.popleft()
            if (cr, cc) in revealed_set or (cr, cc) in mines_set:
                continue
            revealed_set.add((cr, cc))
            flagged_set.discard((cr, cc))
            adj = sum(
                1
                for dr in (-1, 0, 1)
                for dc in (-1, 0, 1)
                if (dr or dc) and 0 <= cr + dr < n and 0 <= cc + dc < n and (cr + dr, cc + dc) in mines_set
            )
            if adj == 0:
                for dr in (-1, 0, 1):
                    for dc in (-1, 0, 1):
                        nr, nc = cr + dr, cc + dc
                        if 0 <= nr < n and 0 <= nc < n and (nr, nc) not in revealed_set:
                            queue.append((nr, nc))

        state["revealed"] = [list(x) for x in revealed_set]
        state["flagged"] = [list(x) for x in flagged_set]

        safe_total = n * n - len(mines_set)
        if len(revealed_set) >= safe_total:
            state["status"] = "won"
            col_db.update_one(
                key,
                {"$set": {"revealed": state["revealed"], "flagged": state["flagged"], "status": "won", "updated_at": datetime.now(timezone.utc)}},
            )
            board = self._render_minesweeper_board(state, reveal_all=True)
            return {
                "success": True,
                "status": "won",
                "board": board,
                "message": f"🏆 *MENANG!* Semua sel aman berhasil dibuka!\n\n{board}\n\nMain lagi: `/minesweeper start`",
            }

        col_db.update_one(
            key,
            {"$set": {"revealed": state["revealed"], "flagged": state["flagged"], "updated_at": datetime.now(timezone.utc)}},
        )
        board = self._render_minesweeper_board(state)
        remaining = safe_total - len(revealed_set)
        return {
            "success": True,
            "status": "active",
            "remaining_safe": remaining,
            "board": board,
            "message": f"💣 *Minesweeper* (sisa {remaining} sel aman)\n\n{board}",
        }

    # ------------------------------------------------------------------
    # Unified Dispatcher (used by Brain HTTP API for Go direct commands)
    # ------------------------------------------------------------------

    def execute_command(self, game: str, payload: dict[str, Any]) -> dict[str, Any]:
        g = (game or "").strip().lower()
        chat_jid = str(payload.get("chat_jid") or "").strip()
        if g == "jodoh":
            return self.run_matchmaker(
                chat_jid=chat_jid,
                member1=payload.get("member1"),
                member2=payload.get("member2"),
                send_to_chat=bool(payload.get("send_to_chat", False)),
            )
        if g in {"mirip", "saya_mirip", "dia_mirip", "animal_lookalike"}:
            return self.run_animal_lookalike(
                chat_jid=chat_jid,
                target_user=str(payload.get("target_user") or payload.get("player_jid") or chat_jid),
                target_name=payload.get("target_name"),
                send_to_chat=bool(payload.get("send_to_chat", False)),
            )
        if g == "tebak_gambar":
            return self.run_tebak_gambar(
                chat_jid=chat_jid,
                action=str(payload.get("action") or "start"),
                guess=payload.get("guess"),
                player_jid=payload.get("player_jid"),
                player_name=payload.get("player_name"),
                send_to_chat=bool(payload.get("send_to_chat", False)),
            )
        if g == "gacha_card":
            return self.run_gacha_card(
                chat_jid=chat_jid,
                player_jid=str(payload.get("player_jid") or chat_jid),
                action=str(payload.get("action") or "draw"),
                player_name=payload.get("player_name"),
                send_to_chat=bool(payload.get("send_to_chat", False)),
            )
        if g == "minesweeper":
            return self.run_minesweeper(
                chat_jid=chat_jid,
                action=str(payload.get("action") or "start"),
                row=payload.get("row"),
                col=payload.get("col"),
                size=int(payload.get("size") or 5),
                mines=int(payload.get("mines") or 5),
            )
        return {"success": False, "message": f"Unknown game: {game}"}

    # ------------------------------------------------------------------
    # LangChain Tool Factories
    # ------------------------------------------------------------------

    def make_matchmaker_tool(self):
        return StructuredTool.from_function(
            func=self.run_matchmaker,
            name="play_matchmaker",
            description="Play the 'jodoh' group matchmaker game: pairs two members (random or specified), renders a local side-by-side compatibility card, and sends it with mentions.",
            args_schema=MatchmakerInput,
        )

    def make_animal_lookalike_tool(self):
        return StructuredTool.from_function(
            func=self.run_animal_lookalike,
            name="play_animal_lookalike",
            description="Play 'saya mirip' / 'dia mirip': matches a user to a curated animal from the local catalog and sends a custom lookalike scanner card.",
            args_schema=AnimalLookalikeInput,
        )

    def make_tebak_gambar_tool(self):
        return StructuredTool.from_function(
            func=self.run_tebak_gambar,
            name="play_tebak_gambar",
            description="Play local 'Tebak Gambar' rebus puzzle game (start, answer, hint, stop, leaderboard) with MongoDB session & scoring.",
            args_schema=TebakGambarInput,
        )

    def make_gacha_card_tool(self):
        return StructuredTool.from_function(
            func=self.run_gacha_card,
            name="play_gacha_card",
            description="Play collectible Gacha Card game (draw Common..Mythic card with generated artwork, or inspect player inventory).",
            args_schema=GachaCardInput,
        )

    def make_minesweeper_tool(self):
        return StructuredTool.from_function(
            func=self.run_minesweeper,
            name="play_minesweeper",
            description="Play interactive emoji-grid Minesweeper per chat (start, reveal row/col, flag row/col, status, stop).",
            args_schema=MinesweeperInput,
        )
