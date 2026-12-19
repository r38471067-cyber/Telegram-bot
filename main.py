import asyncio
import json
import logging
import os
import re
import sqlite3
import sys
import time
import urllib.request
from collections import defaultdict, deque
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


def ensure_pyrogram_errors_compat() -> None:
    try:
        import pyrogram.errors as pg_errors

        if not hasattr(pg_errors, "GroupcallForbidden"):
            class GroupcallForbidden(pg_errors.RPCError):
                CODE = 403
                NAME = "GROUPCALL_FORBIDDEN"

            pg_errors.GroupcallForbidden = GroupcallForbidden  # type: ignore[attr-defined]
    except Exception:
        pass


ensure_pyrogram_errors_compat()

import yt_dlp
from pyrogram import Client, filters, idle
from pyrogram.errors import FloodWait, InputUserDeactivated, PeerIdInvalid, UserIsBlocked
from pyrogram.enums import ChatAction, ChatMemberStatus, ChatType
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from pytgcalls import PyTgCalls
from pytgcalls.types import AudioQuality, MediaStream, StreamEnded, Update, VideoQuality

import config

# ==================== PLATFORM EVENT LOOP POLICY ====================
if sys.platform.startswith("win"):
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

# ==================== LOGGING ====================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
)
log = logging.getLogger("epic_music_bot")

BASE_DIR = Path(__file__).resolve().parent


def get_api_id() -> int:
    env_val = os.getenv("API_ID")
    if env_val and env_val.isdigit():
        return int(env_val)
    return int(config.API_ID)


def get_api_hash() -> str:
    return os.getenv("API_HASH") or config.API_HASH


def get_bot_token() -> str:
    return os.getenv("BOT_TOKEN") or config.BOT_TOKEN


def get_string_session() -> str:
    return os.getenv("STRING_SESSION") or config.STRING_SESSION


DB_NAME = os.getenv("DB_FILENAME") or getattr(config, "DB_FILENAME", "musicbot.db")
JSON_NAME = os.getenv("AUTH_JSON_FILENAME") or getattr(config, "AUTH_JSON_FILENAME", "auth_backup.json")
BRAND_TAG = os.getenv("BRAND_TAG") or getattr(config, "BRAND_TAG", "@epic_india")

VOLUME_PATH = os.getenv("RAILWAY_VOLUME_MOUNT_PATH")
DATA_DIR = Path(VOLUME_PATH) if VOLUME_PATH else BASE_DIR
DATA_DIR.mkdir(parents=True, exist_ok=True)

DB_PATH = DATA_DIR / DB_NAME
JSON_PATH = DATA_DIR / JSON_NAME


def resolve_cookies_file() -> Optional[str]:
    env_cookie = os.getenv("YTDL_COOKIES_FILE") or getattr(config, "YTDL_COOKIES_FILE", "")
    candidates: list[Path] = []
    if env_cookie:
        candidates.append(Path(env_cookie))
    candidates.append(DATA_DIR / "cookies.txt")
    candidates.append(BASE_DIR / "cookies.txt")

    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return None


def validate_config() -> None:
    api_id = get_api_id()
    api_hash = get_api_hash()
    bot_token = get_bot_token()
    string_session = get_string_session()

    missing: list[str] = []
    if not isinstance(api_id, int) or api_id <= 0:
        missing.append("API_ID")
    if not api_hash or "your_api_hash" in api_hash:
        missing.append("API_HASH")
    if not bot_token or "your_bot_token" in bot_token or ":" not in bot_token:
        missing.append("BOT_TOKEN")
    if not string_session or "your_pyrogram_session" in string_session:
        missing.append("STRING_SESSION")
    if missing:
        raise ValueError(
            "Ye credentials missing ya placeholder hain: " + ", ".join(missing)
        )


# ==================== DATABASE + JSON SYNC (GROUPS & AUTH IDS) ====================
class AuthStore:
    def __init__(self, db_path: Path, json_path: Path) -> None:
        self.db_path = db_path
        self.json_path = json_path
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.cur = self.conn.cursor()
        self._init_schema()
        self._restore_from_json_if_empty()
        self.sync_json()

    def _init_schema(self) -> None:
        self.cur.execute(
            """
            CREATE TABLE IF NOT EXISTS known_groups (
                chat_id INTEGER PRIMARY KEY
            )
            """
        )
        self.cur.execute(
            """
            CREATE TABLE IF NOT EXISTS auth_users (
                chat_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                PRIMARY KEY (chat_id, user_id)
            )
            """
        )
        self.conn.commit()

    def register_group(self, chat_id: int) -> None:
        self.cur.execute(
            "INSERT OR IGNORE INTO known_groups (chat_id) VALUES (?)",
            (chat_id,),
        )
        self.conn.commit()
        self.sync_json()

    def add_auth_user(self, chat_id: int, user_id: int) -> None:
        self.cur.execute(
            "INSERT OR IGNORE INTO known_groups (chat_id) VALUES (?)",
            (chat_id,),
        )
        self.cur.execute(
            "INSERT OR IGNORE INTO auth_users (chat_id, user_id) VALUES (?, ?)",
            (chat_id, user_id),
        )
        self.conn.commit()
        self.sync_json()

    def remove_auth_user(self, chat_id: int, user_id: int) -> bool:
        self.cur.execute(
            "DELETE FROM auth_users WHERE chat_id = ? AND user_id = ?",
            (chat_id, user_id),
        )
        removed = self.cur.rowcount > 0
        self.conn.commit()
        self.sync_json()
        return removed

    def is_authorized(self, chat_id: int, user_id: int) -> bool:
        row = self.cur.execute(
            "SELECT 1 FROM auth_users WHERE chat_id = ? AND user_id = ?",
            (chat_id, user_id),
        ).fetchone()
        return row is not None

    def get_snapshot(self) -> dict:
        group_rows = self.cur.execute(
            "SELECT chat_id FROM known_groups ORDER BY chat_id ASC"
        ).fetchall()
        auth_rows = self.cur.execute(
            "SELECT chat_id, user_id FROM auth_users ORDER BY chat_id ASC, user_id ASC"
        ).fetchall()

        groups_list: list[int] = [int(r[0]) for r in group_rows]
        auth_map: dict[str, list[int]] = {}

        for g_id in groups_list:
            auth_map[str(g_id)] = []

        for chat_id, user_id in auth_rows:
            key = str(int(chat_id))
            auth_map.setdefault(key, []).append(int(user_id))
            if int(chat_id) not in groups_list:
                groups_list.append(int(chat_id))

        groups_list.sort()
        return {
            "groups": groups_list,
            "auth_users": auth_map,
        }

    def sync_json(self) -> None:
        payload = self.get_snapshot()
        tmp_path = self.json_path.with_suffix(".json.tmp")
        try:
            tmp_path.write_text(
                json.dumps(payload, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
            os.replace(tmp_path, self.json_path)
        except Exception:
            log.exception("JSON backup sync karte waqt error aaya: %s", self.json_path)
            try:
                tmp_path.unlink(missing_ok=True)
            except Exception:
                pass

    def _restore_from_json_if_empty(self) -> None:
        if not self.json_path.exists():
            return
        db_group_count = self.cur.execute("SELECT COUNT(*) FROM known_groups").fetchone()[0]
        db_auth_count = self.cur.execute("SELECT COUNT(*) FROM auth_users").fetchone()[0]
        if db_group_count > 0 or db_auth_count > 0:
            return

        try:
            data = json.loads(self.json_path.read_text(encoding="utf-8"))
        except Exception:
            log.warning("Existing JSON backup parse nahi ho saka: %s", self.json_path)
            return

        groups = data.get("groups") if isinstance(data, dict) else []
        auth_users = data.get("auth_users") if isinstance(data, dict) else {}

        if isinstance(groups, list):
            for gid in groups:
                if isinstance(gid, int):
                    self.cur.execute(
                        "INSERT OR IGNORE INTO known_groups (chat_id) VALUES (?)",
                        (gid,),
                    )

        if isinstance(auth_users, dict):
            for chat_key, uid_list in auth_users.items():
                try:
                    cid = int(chat_key)
                except ValueError:
                    continue
                self.cur.execute(
                    "INSERT OR IGNORE INTO known_groups (chat_id) VALUES (?)",
                    (cid,),
                )
                if isinstance(uid_list, list):
                    for uid in uid_list:
                        if isinstance(uid, int):
                            self.cur.execute(
                                "INSERT OR IGNORE INTO auth_users (chat_id, user_id) VALUES (?, ?)",
                                (cid, uid),
                            )

        self.conn.commit()
        log.info("Groups aur Auth IDs JSON backup se restore kiye gaye.")

    def close(self) -> None:
        try:
            self.sync_json()
        finally:
            try:
                self.conn.close()
            except Exception:
                log.exception("Database close karte waqt error aaya")


auth_store = AuthStore(DB_PATH, JSON_PATH)


# ==================== DATA MODELS & STATE ====================
@dataclass
class Track:
    title: str
    stream_url: str
    is_video: bool
    requested_by: int
    requested_name: str = ""
    thumbnail: Optional[str] = None
    duration_sec: Optional[int] = None

    @property
    def media_type(self) -> str:
        return "Video" if self.is_video else "Audio"


queues: dict[int, deque[Track]] = defaultdict(deque)
now_playing: dict[int, Optional[Track]] = defaultdict(lambda: None)
is_paused: dict[int, bool] = defaultdict(lambda: False)
chat_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
now_playing_msg_id: dict[int, Optional[int]] = defaultdict(lambda: None)

bot: Optional[Client] = None
assistant: Optional[Client] = None
calls: Optional[PyTgCalls] = None

PLAY_TIMEOUT = int(os.getenv("PLAY_TIMEOUT", "45"))
PLAY_ATTEMPTS = 2
last_play_at: dict[int, float] = defaultdict(float)


# ==================== YT-DLP & THUMBNAIL HELPERS ====================
def build_ytdl_opts(is_video: bool) -> dict:
    fmt = (
        "best[ext=mp4][height<=720]/bestvideo[height<=720]+bestaudio/best[height<=720]/best"
        if is_video
        else "bestaudio[ext=m4a]/bestaudio/best/worst"
    )
    opts: dict = {
        "format": fmt,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "default_search": "ytsearch",
        "http_headers": {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            )
        },
    }
    cookiefile = resolve_cookies_file()
    if cookiefile:
        opts["cookiefile"] = cookiefile
    return opts


def pick_thumbnail(info: dict) -> Optional[str]:
    thumb = info.get("thumbnail")
    if isinstance(thumb, str) and thumb.startswith(("http://", "https://")):
        return thumb

    thumbs = info.get("thumbnails")
    if isinstance(thumbs, list) and thumbs:
        for item in reversed(thumbs):
            url = item.get("url") if isinstance(item, dict) else None
            if isinstance(url, str) and url.startswith(("http://", "https://")):
                return url

    video_id = info.get("id")
    if isinstance(video_id, str) and video_id.strip():
        return f"https://i.ytimg.com/vi/{video_id.strip()}/hqdefault.jpg"

    return None


def _download_thumbnail_sync(url: str, dest_path: Path) -> Optional[Path]:
    try:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "Mozilla/5.0"},
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = resp.read()
        if not data:
            return None
        dest_path.write_bytes(data)
        return dest_path
    except Exception:
        return None


FLOWER_EMOJIS = ["💐", "🌹", "🥀", "🌺", "🌷", "🌸", "💮", "🏵️", "🌻", "🌼", "🍂", "🍁", "🍄", "🌴", "🌴", "🌵", "🪴", "🍀", "☘️", "🍃", "🌿", "🌱", "🌾", "🏜️", "🏞️", "🌋", "⭐", "⚡", "🌟", "💫", "🌙"]
# Ek message mein utne members tag hote hain jitne emojis hain.
TAG_BATCH_SIZE = len(FLOWER_EMOJIS)
