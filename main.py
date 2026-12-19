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


# ==================== DM SONG DELIVERY (MP4 ONLY, NO BRANDING) ====================
WELCOME_TEXT = (
    "✦ WELCOME TO EPIC INDIA ✦\n\n"
    "🎧 Your personal music companion.\n"
    "Send any YouTube or Instagram link, or just a song name, and I will get it to you in seconds — "
    "as a high-quality MP3 or a Telegram video.\n\n"
    "✨ Try it now: send a link or a song name below."
)
THANKS_TEXT = "thank you 😌"
DM_MAX_BYTES = 500 * 1024 * 1024  # requests above 500MB are refused; sent via pyrogram (MTProto)
WELCOMED_PATH = DATA_DIR / "welcomed_users.json"
_welcomed: set[int] = set()
try:
    _welcomed = set(json.loads(WELCOMED_PATH.read_text(encoding="utf-8")))
except Exception:
    _welcomed = set()


def _mark_welcomed(user_id: int) -> None:
    _welcomed.add(user_id)
    try:
        WELCOMED_PATH.write_text(json.dumps(sorted(_welcomed)), encoding="utf-8")
    except Exception:
        log.exception("welcomed_users save failed")


USERS_PATH = DATA_DIR / "dm_users.json"
_dm_users: dict[str, dict] = {}
try:
    _dm_users = json.loads(USERS_PATH.read_text(encoding="utf-8"))
except Exception:
    _dm_users = {}


def _save_dm_users() -> None:
    try:
        tmp = USERS_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(_dm_users, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(USERS_PATH)
    except Exception:
        log.exception("dm_users save failed")


def _track_dm_user(user) -> None:
    key = str(user.id)
    if key in _dm_users:
        return
    _dm_users[key] = {
        "name": " ".join(x for x in (user.first_name, user.last_name) if x) or "User",
        "username": user.username or "",
        "first_seen": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()),
    }
    _save_dm_users()


def _download_mp4_sync(query: str) -> tuple[Path, str]:
    out_dir = DATA_DIR / "dm_downloads"
    out_dir.mkdir(parents=True, exist_ok=True)
    opts = build_ytdl_opts(is_video=True)
    opts.update(
        {
            "format": (
                "best[ext=mp4][height<=720]/"
                "bestvideo[ext=mp4][height<=720]+bestaudio[ext=m4a]/best[ext=mp4]/best"
            ),
            "merge_output_format": "mp4",
            "outtmpl": str(out_dir / "%(id)s.%(ext)s"),
        }
    )
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(query, download=True)
        if info and info.get("entries"):
            info = next((e for e in info["entries"] if e), None)
        if not info:
            raise RuntimeError("Koi result nahi mila.")
        path = Path(ydl.prepare_filename(info)).with_suffix(".mp4")
        if not path.exists():
            raise RuntimeError("MP4 file nahi ban saki.")
        title = re.sub(r'[\\/:*?"<>|]+', " ", str(info.get("title") or path.stem)).strip() or path.stem
        named = path.with_name(title[:100] + ".mp4")
        path.rename(named)
        return named, title


def _probe_video_sync(src: Path) -> tuple[int, int, int]:
    import subprocess
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=width,height:format=duration", "-of", "json", str(src)],
            capture_output=True, text=True, check=True,
        )
        info = json.loads(out.stdout)
        return (int(info["streams"][0]["width"]), int(info["streams"][0]["height"]),
                int(float(info.get("format", {}).get("duration") or 0)))
    except Exception:
        return 0, 0, 0


def _download_mp3_sync(query: str) -> tuple[Path, str]:
    out_dir = DATA_DIR / "dm_downloads"
    out_dir.mkdir(parents=True, exist_ok=True)
    opts = build_ytdl_opts(is_video=False)
    opts.update(
        {
            "format": "bestaudio/best",
            "outtmpl": str(out_dir / "%(id)s.%(ext)s"),
            "postprocessors": [
                {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}
            ],
        }
    )
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(query, download=True)
        if info and info.get("entries"):
            info = next((e for e in info["entries"] if e), None)
        if not info:
            raise RuntimeError("Koi result nahi mila.")
        path = out_dir / f"{info['id']}.mp3"
        if not path.exists():
            raise RuntimeError("MP3 file nahi ban saki.")
        title = re.sub(r'[\\/:*?"<>|]+', " ", str(info.get("title") or path.stem)).strip() or path.stem
        named = path.with_name(title[:100] + ".mp3")
        path.rename(named)
        return named, title


dm_pending: dict[tuple[int, int], str] = {}


def emoji_mention(user_id: int, emoji: str) -> str:
    return f"[{emoji}](tg://user?id={user_id})"


def _load_font(size: int, bold: bool = False):
    from PIL import ImageFont
    names = ["DejaVuSans-Bold.ttf", "FreeSansBold.ttf"] if bold else ["DejaVuSans.ttf", "FreeSans.ttf"]
    for n in names:
        for base in ("", "/usr/share/fonts/truetype/dejavu/", "/usr/share/fonts/truetype/freefont/"):
            try:
                return ImageFont.truetype(base + n, size)
            except Exception:
                continue
    return ImageFont.load_default()


def _fmt_dur(sec: Optional[int]) -> str:
    if not sec:
        return "LIVE"
    m, s = divmod(int(sec), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _render_modern_card_sync(src: Path, title: str, duration: Optional[int],
                             media_type: str, brand: str) -> Optional[Path]:
    """Blurred-glass now-playing card. Returns new path or None on failure."""
    try:
        from PIL import Image, ImageDraw, ImageFilter, ImageEnhance
        W, H = 1280, 720
        cover = Image.open(src).convert("RGB")
        if abs(cover.width / cover.height - 4 / 3) < 0.02:  # yt hqdefault black bars
            bar = cover.height // 8
            cover = cover.crop((0, bar, cover.width, cover.height - bar))
        bg = cover.resize((W, H), Image.LANCZOS).filter(ImageFilter.GaussianBlur(40))
        bg = ImageEnhance.Brightness(bg).enhance(0.45)
        bg = ImageEnhance.Color(bg).enhance(1.4)
        card = bg.convert("RGBA")

        # glass panel
        panel = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        pd = ImageDraw.Draw(panel)
        pd.rounded_rectangle((60, 60, W - 60, H - 60), 48, fill=(255, 255, 255, 38),
                             outline=(255, 255, 255, 90), width=2)
        card = Image.alpha_composite(card, panel)

        # rounded cover with shadow
        size = 480
        side = min(cover.size)
        l, t = (cover.width - side) // 2, (cover.height - side) // 2
        art = cover.crop((l, t, l + side, t + side)).resize((size, size), Image.LANCZOS).convert("RGBA")
        mask = Image.new("L", (size, size), 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, size, size), 40, fill=255)
        shadow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        ImageDraw.Draw(shadow).rounded_rectangle((120, 150, 120 + size, 150 + size), 40, fill=(0, 0, 0, 170))
        card = Image.alpha_composite(card, shadow.filter(ImageFilter.GaussianBlur(25)))
        card.paste(art, (110, 120), mask)

        ov = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        od = ImageDraw.Draw(ov)
        x = 650
        od.rounded_rectangle((x, 130, x + 230, 176), 23, fill=(255, 255, 255, 60))
        bw = W - x - 100
        od.rounded_rectangle((x, 540, x + bw, 550), 5, fill=(255, 255, 255, 70))
        card = Image.alpha_composite(card, ov)
        d = ImageDraw.Draw(card)
        d.text((x + 22, 139), "NOW PLAYING", font=_load_font(24, True), fill="white")

        # title, wrapped to 3 lines
        tf = _load_font(50, True)
        words, lines, cur = title.split(), [], ""
        for w in words:
            trial = (cur + " " + w).strip()
            if d.textlength(trial, font=tf) <= W - x - 100:
                cur = trial
            else:
                lines.append(cur)
                cur = w
        lines.append(cur)
        if len(lines) > 3:
            lines = lines[:3]
            lines[2] = lines[2][:-1].rstrip() + "…"
        y = 210
        for ln in lines:
            d.text((x, y), ln, font=tf, fill="white")
            y += 66

        d.text((x, 450), media_type.upper(), font=_load_font(28), fill=(255, 255, 255, 190))

        # progress bar
        by = 540
        d.rounded_rectangle((x, by, x + 90, by + 10), 5, fill="white")
        d.ellipse((x + 80, by - 7, x + 100, by + 17), fill="white")
        sf = _load_font(24)
        d.text((x, by + 28), "0:00", font=sf, fill=(255, 255, 255, 200))
        dur = _fmt_dur(duration)
        d.text((x + bw - d.textlength(dur, font=sf), by + 28), dur, font=sf, fill=(255, 255, 255, 200))
        d.text((x, 600), brand, font=_load_font(26, True), fill=(255, 255, 255, 220))

        out = src.with_suffix(".card.jpg")
        card.convert("RGB").save(out, "JPEG", quality=92)
        return out
    except Exception:
        log.exception("modern thumbnail render failed")
        return None


async def extract_track(query: str, is_video: bool, requested_by: int) -> Track:
    loop = asyncio.get_running_loop()
    opts = build_ytdl_opts(is_video=is_video)

    def _to_track(info: dict, as_video: bool) -> Track:
        if "entries" in info and info["entries"]:
            entries = [e for e in info["entries"] if e]
            if not entries:
                raise RuntimeError("Koi matching video/song nahi mila.")
            info = entries[0]

        url = info.get("url")
        if not url and info.get("formats"):
            for fmt in reversed(info["formats"]):
                if fmt.get("url"):
                    url = fmt["url"]
                    break

        if not url:
            raise RuntimeError("Playable stream URL extract nahi ho saka.")

        return Track(
            title=str(info.get("title") or "Untitled Track"),
            stream_url=str(url),
            is_video=as_video,
            requested_by=requested_by,
            thumbnail=pick_thumbnail(info),
            duration_sec=info.get("duration"),
        )

    def _youtube() -> Track:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(query, download=False)
            if not info:
                raise RuntimeError("Search result khali aaya.")
            return _to_track(info, is_video)

    def _fallback_query() -> str:
        # YouTube URL ho to oEmbed (bina login ke) se title nikaal kar search karo
        if query.startswith(("http://", "https://")):
            import json
            import urllib.parse
            import urllib.request

            api = "https://www.youtube.com/oembed?format=json&url=" + urllib.parse.quote(query, safe="")
            with urllib.request.urlopen(api, timeout=10) as r:
                return str(json.load(r).get("title") or "")
        return query

    def _soundcloud() -> Track:
        q = _fallback_query()
        if not q:
            raise RuntimeError("Fallback search ke liye title nahi mila.")
        fb = {k: v for k, v in opts.items() if k not in ("cookiefile", "format", "default_search")}
        fb["format"] = "bestaudio/best"
        # SoundCloud sirf HLS (.m3u8) deta hai jo VC engine sahi se nahi chalata,
        # isliye file download karke local file chalate hain.
        cache = DATA_DIR / "audio_cache"
        cache.mkdir(parents=True, exist_ok=True)
        files = sorted(cache.glob("*"), key=lambda f: f.stat().st_mtime)
        for old in files[:-15]:
            old.unlink(missing_ok=True)
        fb["outtmpl"] = str(cache / "%(id)s.%(ext)s")
        with yt_dlp.YoutubeDL(fb) as ydl:
            info = ydl.extract_info(f"scsearch1:{q}", download=True)
            if not info:
                raise RuntimeError("Fallback search khali aaya.")
            if info.get("entries"):
                info = next((e for e in info["entries"] if e), None)
                if not info:
                    raise RuntimeError("Fallback mein koi gaana nahi mila.")
            path = None
            for d in info.get("requested_downloads") or []:
                path = d.get("filepath") or path
            if not path or not Path(path).is_file():
                path = ydl.prepare_filename(info)
            if not Path(path).is_file():
                raise RuntimeError("Downloaded audio file nahi mili.")
            info = dict(info)
            info["url"] = path
            return _to_track(info, False)

    def _extract() -> Track:
        try:
            return _youtube()
        except Exception as yt_err:
            log.warning("YouTube extract fail (%s); SoundCloud fallback try kar raha hoon", str(yt_err)[:200])
            try:
                return _soundcloud()
            except Exception:
                log.exception("fallback bhi fail")
                raise yt_err

    return await loop.run_in_executor(None, _extract)


def build_stream(track: Track) -> MediaStream:
    if track.is_video:
        return MediaStream(
            track.stream_url,
            audio_parameters=AudioQuality.HIGH,
            video_parameters=VideoQuality.HD_720p,
        )
    return MediaStream(
        track.stream_url,
        audio_parameters=AudioQuality.HIGH,
    )


def build_now_playing_keyboard(paused: bool = False) -> InlineKeyboardMarkup:
    pause_btn = (
        InlineKeyboardButton("▶️ Resume", callback_data="ctrl:resume")
        if paused
        else InlineKeyboardButton("⏸️ Pause", callback_data="ctrl:pause")
    )
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("⏭️ Skip", callback_data="ctrl:skip"),
                pause_btn,
                InlineKeyboardButton("⏹️ Stop", callback_data="ctrl:stop"),
            ],
            [
                InlineKeyboardButton("🗑️ Delete Thumbnail", callback_data="ctrl:del_thumb"),
            ],
        ]
    )


# ==================== PERMISSIONS & MESSAGE HELPERS ====================
async def invite_assistant(client: Client, chat) -> tuple[bool, str]:
    """Bot makes an invite link and the assistant account joins the group with it."""
    from pyrogram.errors import UserAlreadyParticipant
    try:
        a_me = await assistant.get_me()
        try:
            await client.get_chat_member(chat.id, a_me.id)
            return True, "✅ Assistant is already in this group. Use /play <song> to start."
        except Exception:
            pass
        try:
            link = chat.username and f"https://t.me/{chat.username}" or await client.export_chat_invite_link(chat.id)
        except Exception:
            return False, (
                "👋 Thanks for adding me! Please make me an admin with the "
                "\"Invite users via link\" permission, and I'll invite my assistant automatically."
            )
        try:
            await assistant.join_chat(link)
        except UserAlreadyParticipant:
            pass
        return True, "✅ Assistant joined the group. Use /play <song> to start."
    except Exception as exc:
        log.exception("invite_assistant failed chat=%s", getattr(chat, "id", None))
        return False, f"⚠️ I couldn't invite my assistant automatically ({str(exc)[:80]})."


def is_group_chat(message: Optional[Message]) -> bool:
    return bool(
        message
        and message.chat
        and message.chat.type in {ChatType.GROUP, ChatType.SUPERGROUP}
    )


async def delete_command_message(message: Message) -> None:
    try:
        await message.delete()
    except Exception:
        pass


async def is_chat_admin(client: Client, chat_id: int, user_id: int) -> bool:
    try:
        member = await client.get_chat_member(chat_id, user_id)
        return member.status in {ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER}
    except Exception:
        log.exception("Admin status check failed in chat=%s user=%s", chat_id, user_id)
        return False


AUTH_ACTIONS = {"skip", "stop"}


async def can_control_playback(
    client: Client, chat_id: int, user_id: int, action: str = ""
) -> bool:
    """Admins: everything. /auth users: skip and stop only. Others: nothing."""
    if await is_chat_admin(client, chat_id, user_id):
        return True
    return action in AUTH_ACTIONS and auth_store.is_authorized(chat_id, user_id)


def extract_query(message: Message) -> str:
    parts = message.text.split(maxsplit=1) if message.text else []
    if len(parts) > 1 and parts[1].strip():
        return parts[1].strip()
    if message.reply_to_message:
        replied = (
            message.reply_to_message.text
            or message.reply_to_message.caption
            or ""
        ).strip()
        if replied:
            return replied
    return ""


def parse_target_user_id(message: Message) -> Optional[int]:
    if message.reply_to_message and message.reply_to_message.from_user:
        return message.reply_to_message.from_user.id
    if message.text:
        match = re.search(r"\b(\d{5,})\b", message.text)
        if match:
            return int(match.group(1))
    return None


async def safe_leave_call(chat_id: int) -> None:
    if calls is None:
        return
    try:
        await calls.leave_call(chat_id)
    except Exception:
        pass


def mention(user_id: int, name: str = "") -> str:
    name = (name or "User").replace("[", "").replace("]", "")[:40]
    return f"[{name}](tg://user?id={user_id})"


async def resolve_target(client: Client, message: Message):
    """Target from reply, text-mention, user id, or @username."""
    if message.reply_to_message and message.reply_to_message.from_user:
        return message.reply_to_message.from_user
    for ent in message.entities or []:
        if ent.user:
            return ent.user
    parts = (message.text or "").split()[1:]
    for p in parts:
        p = p.strip()
        if p.lstrip("-").isdigit() or p.startswith("@"):
            try:
                return await client.get_users(int(p) if p.lstrip("-").isdigit() else p)
            except Exception:
                return None
    return None


async def send_now_playing_card(chat_id: int, track: Track) -> None:
    caption = (
        f"▶️ **ɴᴏᴡ ᴘʟᴀʏɪɴɢ** ({track.media_type})\n\n"
        f"🎵 **Title:** {track.title}\n"
        f"👤 **Requested by:** {mention(track.requested_by, track.requested_name)}\n\n"
        f"{BRAND_TAG}"
    )
    keyboard = build_now_playing_keyboard(paused=is_paused[chat_id])
    if bot is None:
        return

    sent: Optional[Message] = None
    tmp_thumb: Optional[Path] = None

    if track.thumbnail:
        loop = asyncio.get_running_loop()
        candidate = BASE_DIR / f"thumb_{abs(chat_id)}.jpg"
        tmp_thumb = await loop.run_in_executor(
            None, _download_thumbnail_sync, track.thumbnail, candidate
        )
        if tmp_thumb and tmp_thumb.exists():
            card_path = await loop.run_in_executor(
                None, _render_modern_card_sync, tmp_thumb, track.title,
                track.duration_sec, track.media_type, BRAND_TAG,
            )
            if card_path:
                tmp_thumb.unlink(missing_ok=True)
                tmp_thumb = card_path

    if tmp_thumb and tmp_thumb.exists():
        try:
            sent = await bot.send_photo(
                chat_id=chat_id,
                photo=str(tmp_thumb),
                caption=caption,
                reply_markup=keyboard,
            )
        except Exception as exc:
            log.warning("Thumbnail photo send failed for %s: %s", track.title, exc)
        finally:
            try:
                tmp_thumb.unlink(missing_ok=True)
            except Exception:
                pass

    if sent is None:
        sent = await bot.send_message(
            chat_id=chat_id,
            text=caption,
            reply_markup=keyboard,
        )

    if sent:
        now_playing_msg_id[chat_id] = sent.id


# ==================== PLAYBACK & QUEUE ENGINE ====================
async def play_with_retry(chat_id: int, stream) -> None:
    """Join/play with a hard timeout and one retry so a lost reply cannot hang the chat."""
    assert calls is not None
    last_exc: Optional[BaseException] = None
    for attempt in range(PLAY_ATTEMPTS):
        try:
            await asyncio.wait_for(calls.play(chat_id, stream), timeout=PLAY_TIMEOUT)
            return
        except asyncio.TimeoutError as exc:
            last_exc = exc
            log.warning("calls.play timed out chat=%s attempt=%s", chat_id, attempt + 1)
            await safe_leave_call(chat_id)
            await asyncio.sleep(1)
    raise TimeoutError("Voice chat join timed out, dobara try karein") from last_exc


async def play_next_in_chat(chat_id: int) -> None:
    if calls is None:
        return

    async with chat_locks[chat_id]:
        while True:
            q = queues[chat_id]
            if not q:
                now_playing[chat_id] = None
                is_paused[chat_id] = False
                now_playing_msg_id[chat_id] = None
                await safe_leave_call(chat_id)
                return

            track = q.popleft()
            now_playing[chat_id] = track
            is_paused[chat_id] = False
            stream = build_stream(track)

            try:
                await play_with_retry(chat_id, stream)
                last_play_at[chat_id] = time.monotonic()
                await send_now_playing_card(chat_id, track)
                return
            except Exception as exc:
                log.exception("Playback failed in chat=%s track=%s", chat_id, track.title)
                now_playing[chat_id] = None
                if bot is not None:
                    try:
                        await bot.send_message(
                            chat_id=chat_id,
                            text=f"❌ **{track.title}** play nahi ho saka: `{exc}`\n\n{BRAND_TAG}",
                        )
                    except Exception:
                        pass


async def perform_pause(chat_id: int) -> tuple[bool, str]:
    if calls is None:
        return False, "Voice call service ready nahi hai."
    if now_playing[chat_id] is None:
        return False, "Abhi kuch play nahi ho raha."
    if is_paused[chat_id]:
        return False, "Stream pehle se pause hai."
    await calls.pause_stream(chat_id)
    is_paused[chat_id] = True
    return True, "⏸️ Playback pause kar diya gaya."


async def perform_resume(chat_id: int) -> tuple[bool, str]:
    if calls is None:
        return False, "Voice call service ready nahi hai."
    if now_playing[chat_id] is None:
        return False, "Resume karne ke liye koi active track nahi hai."
    if not is_paused[chat_id]:
        return False, "Stream pehle se chal raha hai."
    await calls.resume_stream(chat_id)
    is_paused[chat_id] = False
    return True, "▶️ Playback resume kar diya gaya."


async def perform_stop(chat_id: int) -> str:
    async with chat_locks[chat_id]:
        queues[chat_id].clear()
        now_playing[chat_id] = None
        is_paused[chat_id] = False
        now_playing_msg_id[chat_id] = None
        await safe_leave_call(chat_id)
    return "⏹️ Playback stop, queue clear, aur voice chat leave kar di gayi."


async def handle_play_request(client: Client, message: Message, is_video: bool) -> None:
    if not is_group_chat(message):
        await message.reply_text(f"Ye command sirf group mein kaam karegi.\n\n{BRAND_TAG}")
        return

    chat_id = message.chat.id
    user_id = message.from_user.id if message.from_user else 0
    query = extract_query(message)
    cmd_name = "/vplay" if is_video else "/play"

    auth_store.register_group(chat_id)
    await delete_command_message(message)

    if not query:
        await client.send_message(
            chat_id=chat_id,
            text=f"Usage: `{cmd_name} <song name or YouTube link>`\n\n{BRAND_TAG}",
        )
        return

    status = await client.send_message(chat_id=chat_id, text="🔎 Search kar raha hoon...")

    try:
        track = await extract_track(query=query, is_video=is_video, requested_by=user_id)
        track.requested_name = message.from_user.first_name if message.from_user else ""
    except Exception as exc:
        log.exception("Search/extract error in chat=%s query=%s", chat_id, query)
        await status.edit_text(f"❌ Track nahi mila: `{exc}`\n\n{BRAND_TAG}")
        return

    async with chat_locks[chat_id]:
        is_idle = now_playing[chat_id] is None and len(queues[chat_id]) == 0
        queues[chat_id].append(track)
        position = len(queues[chat_id])

    if is_idle:
        try:
            await status.delete()
        except Exception:
            pass
        await play_next_in_chat(chat_id)
    else:
        await status.edit_text(
            f"➕ **Queue #{position} mein add hua ({track.media_type}):** {track.title}\n\n{BRAND_TAG}"
        )


async def handle_skip_request(client: Client, message: Message, cmd_label: str) -> None:
    if not is_group_chat(message):
        return

    chat_id = message.chat.id
    user_id = message.from_user.id if message.from_user else 0
    auth_store.register_group(chat_id)
    await delete_command_message(message)

    if not user_id or not await can_control_playback(client, chat_id, user_id, "skip"):
        await client.send_message(
            chat_id=chat_id,
            text=f"⛔ Sirf Group Admins ya Authorized users hi `{cmd_label}` kar sakte hain.\n\n{BRAND_TAG}",
        )
        return

    if now_playing[chat_id] is None and not queues[chat_id]:
        await client.send_message(
            chat_id=chat_id,
            text=f"Queue khali hai, kuch play nahi ho raha.\n\n{BRAND_TAG}",
        )
        return

    await client.send_message(
        chat_id=chat_id,
        text=f"⏭️ Moving to next track...\n\n{BRAND_TAG}",
    )
    await play_next_in_chat(chat_id)


_seen_updates: "deque[tuple[int, int]]" = deque(maxlen=500)


async def _first_delivery(_, __, message: Message) -> bool:
    """Drop a command that was already handled (same chat + message id)."""
    key = (message.chat.id if message.chat else 0, message.id)
    if key in _seen_updates:
        return False
    _seen_updates.append(key)
    return True


once = filters.create(_first_delivery)


def cmd(name: str):
    return filters.command(name) & once


def get_owner_id() -> int:
    try:
        return int(os.getenv("OWNER_ID") or getattr(config, "OWNER_ID", 0) or 0)
    except (TypeError, ValueError):
        return 0


COOKIES_SAVE_PATH = DATA_DIR / "cookies.txt"
_awaiting_cookies: set[int] = set()


def _looks_like_cookies(text: str) -> bool:
    lines = [l for l in text.splitlines() if l.strip() and not l.startswith("#")]
    good = sum(1 for l in lines if l.count("\t") >= 6)
    return good >= 3 and "youtube.com" in text


def save_cookies_text(text: str) -> None:
    tmp = COOKIES_SAVE_PATH.with_suffix(".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(COOKIES_SAVE_PATH)


def register_handlers() -> None:
    assert bot is not None
    assert calls is not None

    @bot.on_message(filters.private & ~filters.me, group=-1)
    async def track_dm_users(client: Client, message: Message) -> None:
        if message.from_user and not message.from_user.is_bot:
            _track_dm_user(message.from_user)
        message.continue_propagation()

    @bot.on_message(filters.private & filters.command("users") & once)
    async def cmd_users(client: Client, message: Message) -> None:
        if not message.from_user or message.from_user.id != get_owner_id():
            return
        if not _dm_users:
            await message.reply_text("Abhi koi user nahi hai.")
            return
        lines = [f"👥 Total users: {len(_dm_users)}\n"]
        for i, (uid, u) in enumerate(_dm_users.items(), 1):
            uname = f" @{u['username']}" if u.get("username") else ""
            lines.append(f"{i}. {u['name']}{uname} ({uid}) — {u['first_seen']}")
        text = "\n".join(lines)
        for i in range(0, len(text), 4000):
            await message.reply_text(text[i:i + 4000])

    @bot.on_message(filters.private & filters.command("broadcast") & once)
    async def cmd_broadcast(client: Client, message: Message) -> None:
        if not message.from_user or message.from_user.id != get_owner_id():
            return
        parts = (message.text or "").split(None, 1)
        note = parts[1].strip() if len(parts) > 1 else ""
        if not note:
            await message.reply_text("Use: /broadcast your note")
            return
        sent = failed = 0
        for uid in list(_dm_users):
            try:
                await client.send_message(int(uid), note)
                sent += 1
            except FloodWait as fw:
                await asyncio.sleep(fw.value + 1)
                try:
                    await client.send_message(int(uid), note)
                    sent += 1
                except Exception:
                    failed += 1
            except (UserIsBlocked, InputUserDeactivated, PeerIdInvalid):
                _dm_users.pop(uid, None)
                failed += 1
            except Exception:
                log.exception("broadcast to %s failed", uid)
                failed += 1
            await asyncio.sleep(0.05)
        _save_dm_users()
        await message.reply_text(f"📣 Broadcast done. Sent: {sent}, Failed/removed: {failed}")

    @bot.on_message(filters.private & filters.command("add") & once)
    async def cmd_add(client: Client, message: Message) -> None:
        owner = get_owner_id()
        if not owner:
            await message.reply_text("OWNER_ID set nahi hai. Railway variables mein OWNER_ID (aapki Telegram user id) daalo.")
            return
        if not message.from_user or message.from_user.id != owner:
            return
        _awaiting_cookies.add(owner)
        await message.reply_text(
            "YouTube cookies.txt (Netscape format) ki file yahan bhejo, ya uska text paste karo.\n"
            "Export ke liye incognito window mein login karke youtube.com/robots.txt kholo, "
            "extension se cookies export karo aur window band kar do.\n"
            "Bhejne ke baad apna message delete kar dena."
        )

    @bot.on_message(filters.private & (filters.document | filters.text) & ~filters.command(["add", "users", "broadcast"]) & once)
    async def on_cookie_payload(client: Client, message: Message) -> None:
        owner = get_owner_id()
        if not owner or not message.from_user or message.from_user.id != owner:
            return
        if owner not in _awaiting_cookies:
            return
        try:
            if message.document:
                if (message.document.file_size or 0) > 1_000_000:
                    await message.reply_text("File bahut badi hai.")
                    return
                path = await message.download(in_memory=True)
                text = bytes(path.getbuffer()).decode("utf-8", errors="ignore")
            else:
                text = message.text or ""
            if not _looks_like_cookies(text):
                await message.reply_text("Yeh valid cookies.txt nahi lag raha (Netscape format, youtube.com). Dobara bhejo.")
                return
            save_cookies_text(text)
            _awaiting_cookies.discard(owner)
            await message.reply_text("Cookies save ho gayi. Ab /play try karo.")
        except Exception:
            log.exception("cookies save failed")
            await message.reply_text("Cookies save nahi hui, logs dekho.")

    @bot.on_message(
        filters.private & filters.text & ~filters.command(["add", "play", "vplay", "users", "broadcast"]) & ~filters.me,
        group=1,
    )
    async def on_dm_song(client: Client, message: Message) -> None:
        if os.getenv("DM_VIDEO_ENABLED", "1").lower() not in ("1", "true", "yes", "on"):
            return
        user = message.from_user
        if not user or user.is_bot:
            return
        if user.id == get_owner_id() and user.id in _awaiting_cookies:
            return
        text = (message.text or "").strip()
        first_time = user.id not in _welcomed
        if first_time:
            _mark_welcomed(user.id)
        is_start = text.lower().startswith("/start")
        if first_time or is_start:
            await message.reply_text(WELCOME_TEXT)
        if is_start or not text or text.startswith("/"):
            return
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("🎵 MP3 (Song)", callback_data="dm:mp3"),
                    InlineKeyboardButton("🎬 MP4 (Video Song)", callback_data="dm:mp4"),
                ]
            ]
        )
        sent = await message.reply_text(f"🔎 {text[:200]}\n\nFormat chuno:", reply_markup=kb)
        dm_pending[(sent.chat.id, sent.id)] = text

    @bot.on_callback_query(filters.regex(r"^dm:(mp3|mp4)$"))
    async def on_dm_format(client: Client, query: CallbackQuery) -> None:
        msg = query.message
        if not msg:
            return
        key = (msg.chat.id, msg.id)
        text = dm_pending.pop(key, None)
        if not text:
            await query.answer("Request expire ho gayi, dobara bhejo.", show_alert=True)
            return
        fmt = query.data.split(":")[1]
        await query.answer()
        try:
            await msg.delete()
        except Exception:
            pass
        processing = await client.send_message(msg.chat.id, "processing your query...")
        path: Optional[Path] = None
        try:
            loop = asyncio.get_running_loop()
            if fmt == "mp3":
                await client.send_chat_action(msg.chat.id, ChatAction.UPLOAD_AUDIO)
                path, title = await loop.run_in_executor(None, _download_mp3_sync, text)
            else:
                await client.send_chat_action(msg.chat.id, ChatAction.UPLOAD_VIDEO)
                path, title = await loop.run_in_executor(None, _download_mp4_sync, text)
            if path.stat().st_size > DM_MAX_BYTES:
                await client.send_message(msg.chat.id, "File is too large 🙏")
                return
            if fmt == "mp3":
                await client.send_audio(msg.chat.id, str(path), title=title)
            else:
                vw, vh, vdur = await loop.run_in_executor(None, _probe_video_sync, path)
                await client.send_video(
                    msg.chat.id, str(path), caption=title, width=vw, height=vh,
                    duration=vdur, supports_streaming=True, file_name=title[:100] + ".mp4",
                )
            await client.send_message(msg.chat.id, THANKS_TEXT)
        except Exception as exc:
            log.exception("dm song failed")
            await client.send_message(msg.chat.id, f"Song nahi mila, dobara try karo. ({str(exc)[:100]})")
        finally:
            try:
                await processing.delete()
            except Exception:
                pass
            if path:
                try:
                    path.unlink()
                except OSError:
                    pass

    @bot.on_chat_member_updated(filters.group)
    async def on_bot_added(client: Client, update) -> None:
        new = update.new_chat_member
        me = await client.get_me()
        if not new or not new.user or new.user.id != me.id:
            return
        if new.status not in (ChatMemberStatus.MEMBER, ChatMemberStatus.ADMINISTRATOR):
            return
        if update.old_chat_member and update.old_chat_member.status in (
            ChatMemberStatus.MEMBER, ChatMemberStatus.ADMINISTRATOR
        ):
            return
        chat = update.chat
        auth_store.register_group(chat.id)
        ok, note = await invite_assistant(client, chat)
        try:
            await client.send_message(chat.id, note)
        except Exception:
            log.exception("on_bot_added notify failed")

    @bot.on_message(cmd("play"))
    async def cmd_play(client: Client, message: Message) -> None:
        await handle_play_request(client, message, is_video=False)

    @bot.on_message(cmd("vplay"))
    async def cmd_vplay(client: Client, message: Message) -> None:
        await handle_play_request(client, message, is_video=True)

    @bot.on_message(cmd("skip"))
    async def cmd_skip(client: Client, message: Message) -> None:
        await handle_skip_request(client, message, "/skip")

    @bot.on_message(cmd("next"))
    async def cmd_next(client: Client, message: Message) -> None:
        await handle_skip_request(client, message, "/next")

    @bot.on_message(cmd("pause"))
    async def cmd_pause(client: Client, message: Message) -> None:
        if not is_group_chat(message):
            return
        chat_id = message.chat.id
        user_id = message.from_user.id if message.from_user else 0
        auth_store.register_group(chat_id)
        await delete_command_message(message)

        if not user_id or not await can_control_playback(client, chat_id, user_id, "pause"):
            await client.send_message(
                chat_id=chat_id,
                text=f"⛔ Sirf Group Admins hi `/pause` kar sakte hain.\n\n{BRAND_TAG}",
            )
            return

        try:
            _, status_text = await perform_pause(chat_id)
            await client.send_message(
                chat_id=chat_id,
                text=f"{status_text}\n\n{BRAND_TAG}",
            )
        except Exception as exc:
            log.exception("Pause failed in chat=%s", chat_id)
            await client.send_message(
                chat_id=chat_id,
                text=f"❌ Pause nahi ho saka: `{exc}`\n\n{BRAND_TAG}",
            )

    @bot.on_message(cmd("resume"))
    async def cmd_resume(client: Client, message: Message) -> None:
        if not is_group_chat(message):
            return
        chat_id = message.chat.id
        user_id = message.from_user.id if message.from_user else 0
        auth_store.register_group(chat_id)
        await delete_command_message(message)

        if not user_id or not await can_control_playback(client, chat_id, user_id, "resume"):
            await client.send_message(
                chat_id=chat_id,
                text=f"⛔ Sirf Group Admins hi `/resume` kar sakte hain.\n\n{BRAND_TAG}",
            )
            return

        try:
            _, status_text = await perform_resume(chat_id)
            await client.send_message(
                chat_id=chat_id,
                text=f"{status_text}\n\n{BRAND_TAG}",
            )
        except Exception as exc:
            log.exception("Resume failed in chat=%s", chat_id)
            await client.send_message(
                chat_id=chat_id,
                text=f"❌ Resume nahi ho saka: `{exc}`\n\n{BRAND_TAG}",
            )

    @bot.on_message(cmd("stop"))
    async def cmd_stop(client: Client, message: Message) -> None:
        if not is_group_chat(message):
            return
        chat_id = message.chat.id
        user_id = message.from_user.id if message.from_user else 0
        auth_store.register_group(chat_id)
        await delete_command_message(message)

        if not user_id or not await can_control_playback(client, chat_id, user_id, "stop"):
            await client.send_message(
                chat_id=chat_id,
                text=f"⛔ Sirf Group Admins ya Authorized users hi `/stop` kar sakte hain.\n\n{BRAND_TAG}",
            )
            return

        status_text = await perform_stop(chat_id)
        await client.send_message(
            chat_id=chat_id,
            text=f"{status_text}\n\n{BRAND_TAG}",
        )

    @bot.on_message(cmd("auth"))
    async def cmd_auth(client: Client, message: Message) -> None:
        if not is_group_chat(message):
            return
        chat_id = message.chat.id
        user_id = message.from_user.id if message.from_user else 0
        target_user_id = parse_target_user_id(message)
        auth_store.register_group(chat_id)
        await delete_command_message(message)

        if not user_id or not await is_chat_admin(client, chat_id, user_id):
            await client.send_message(
                chat_id=chat_id,
                text=f"⛔ Sirf Group Admins hi kisi user ko `/auth` kar sakte hain.\n\n{BRAND_TAG}",
            )
            return

        if not target_user_id:
            await client.send_message(
                chat_id=chat_id,
                text=f"Usage: Kisi user ke message ko reply karke `/auth` likhein ya `/auth <user_id>` bhejein.\n\n{BRAND_TAG}",
            )
            return

        auth_store.add_auth_user(chat_id, target_user_id)
        await client.send_message(
            chat_id=chat_id,
            text=f"✅ User `{target_user_id}` ko is group ke liye **Authorized** kar diya gaya.\n\n{BRAND_TAG}",
        )

    @bot.on_message(cmd("unauth"))
    async def cmd_unauth(client: Client, message: Message) -> None:
        if not is_group_chat(message):
            return
        chat_id = message.chat.id
        user_id = message.from_user.id if message.from_user else 0
        target_user_id = parse_target_user_id(message)
        auth_store.register_group(chat_id)
        await delete_command_message(message)

        if not user_id or not await is_chat_admin(client, chat_id, user_id):
            await client.send_message(
                chat_id=chat_id,
                text=f"⛔ Sirf Group Admins hi kisi user ko `/unauth` kar sakte hain.\n\n{BRAND_TAG}",
            )
            return

        if not target_user_id:
            await client.send_message(
                chat_id=chat_id,
                text=f"Usage: Kisi user ke message ko reply karke `/unauth` likhein ya `/unauth <user_id>` bhejein.\n\n{BRAND_TAG}",
            )
            return

        removed = auth_store.remove_auth_user(chat_id, target_user_id)
        status_text = (
            f"🗑️ User `{target_user_id}` ko Authorized list se hata diya gaya."
            if removed
            else f"ℹ️ User `{target_user_id}` pehle se Authorized list mein nahi tha."
        )
        await client.send_message(
            chat_id=chat_id,
            text=f"{status_text}\n\n{BRAND_TAG}",
        )

    # ---------- Moderation & tag-all ----------
    from pyrogram.types import ChatPermissions

    async def _mod(client: Client, message: Message, name: str) -> None:
        if not is_group_chat(message):
            return
        chat_id = message.chat.id
        actor = message.from_user.id if message.from_user else 0
        await delete_command_message(message)
        if not actor or not await is_chat_admin(client, chat_id, actor):
            await client.send_message(chat_id, f"⛔ Sirf Group Admins `/{name}` use kar sakte hain.\n\n{BRAND_TAG}")
            return
        user = await resolve_target(client, message)
        if not user:
            await client.send_message(
                chat_id,
                f"Usage: `/{name}` reply karke, ya mention / user_id / @username ke saath.\n\n{BRAND_TAG}",
            )
            return
        if user.id == OWNER_ID or await is_chat_admin(client, chat_id, user.id):
            await client.send_message(chat_id, f"⚠️ Admin par `/{name}` nahi chalega.\n\n{BRAND_TAG}")
            return
        who = mention(user.id, user.first_name)
        try:
            if name == "ban":
                await client.ban_chat_member(chat_id, user.id)
                text = f"🔨 {who} ko **ban** kar diya gaya."
            elif name == "unban":
                await client.unban_chat_member(chat_id, user.id)
                text = f"✅ {who} ko **unban** kar diya gaya."
            elif name == "kick":
                await client.ban_chat_member(chat_id, user.id)
                await client.unban_chat_member(chat_id, user.id)
                text = f"👢 {who} ko group se **kick** kar diya gaya."
            elif name == "mute":
                await client.restrict_chat_member(chat_id, user.id, ChatPermissions())
                text = f"🔇 {who} ko **mute** kar diya gaya."
            else:
                await client.restrict_chat_member(
                    chat_id, user.id,
                    ChatPermissions(
                        can_send_messages=True, can_send_media_messages=True,
                        can_send_other_messages=True, can_send_polls=True,
                        can_add_web_page_previews=True, can_invite_users=True,
                    ),
                )
                text = f"🔊 {who} ko **unmute** kar diya gaya."
        except Exception as exc:
            text = f"❌ `/{name}` fail hua: `{exc}`\n(Bot ke paas admin rights hone chahiye.)"
        await client.send_message(chat_id, f"{text}\n\n{BRAND_TAG}")

    for _name in ("ban", "unban", "kick", "mute", "unmute"):
        def _make(n):
            async def handler(client: Client, message: Message) -> None:
                await _mod(client, message, n)
            return handler
        bot.on_message(cmd(_name))(_make(_name))

    @bot.on_message(cmd("all"))
    async def cmd_all(client: Client, message: Message) -> None:
        if not is_group_chat(message):
            return
        chat_id = message.chat.id
        actor = message.from_user.id if message.from_user else 0
        if not actor or not await is_chat_admin(client, chat_id, actor):
            await message.reply_text(f"⛔ Sirf Group Admins `/all` use kar sakte hain.\n\n{BRAND_TAG}")
            return
        text = " ".join((message.text or "").split()[1:]).strip()
        original = message.reply_to_message
        target_id = original.id if original else message.id
        if not text and not original:
            await message.reply_text(f"Usage: `/all <text>` ya kisi text/media/file ko reply karke `/all`.\n\n{BRAND_TAG}")
            return
        header = f"📢 {text}\n\n" if text else "📢 "
        batch: list = []

        async def flush(first: bool) -> None:
            body = (header if first else "📢 ") + " ".join(batch)
            try:
                await client.send_message(chat_id, body, reply_to_message_id=target_id)
            except Exception:
                log.exception("tag-all send failed in chat=%s", chat_id)
            await asyncio.sleep(2)

        first = True
        async for m in client.get_chat_members(chat_id):
            u = m.user
            if not u or u.is_bot or u.is_deleted:
                continue
            batch.append(emoji_mention(u.id, FLOWER_EMOJIS[len(batch) % len(FLOWER_EMOJIS)]))
            if len(batch) == TAG_BATCH_SIZE:
                await flush(first)
                first, batch = False, []
        if batch:
            await flush(first)

    @bot.on_message(cmd("stream"))
    async def cmd_stream(client: Client, message: Message) -> None:
        if not is_group_chat(message):
            await message.reply_text(f"Ye command sirf group mein kaam karegi.\n\n{BRAND_TAG}")
            return
        chat_id = message.chat.id
        user_id = message.from_user.id if message.from_user else 0
        src = message.reply_to_message or message
        media = (src.audio or src.voice or src.video or src.video_note
                 or src.animation or src.document)
        if not media or (src.document and not (src.document.mime_type or "").startswith(("audio/", "video/"))):
            await message.reply_text(
                f"Usage: kisi audio / voice note / video ko reply karke `/stream` likho.\n\n{BRAND_TAG}"
            )
            return
        is_video = bool(src.video or src.video_note or src.animation
                        or (src.document and (src.document.mime_type or "").startswith("video/")))
        auth_store.register_group(chat_id)
        await delete_command_message(message)
        status = await client.send_message(chat_id, "⬇️ Media download ho raha hai...")
        try:
            cache = DATA_DIR / "audio_cache"
            cache.mkdir(parents=True, exist_ok=True)
            for old in sorted(cache.glob("*"), key=lambda f: f.stat().st_mtime)[:-15]:
                old.unlink(missing_ok=True)
            path = await client.download_media(src, file_name=str(cache) + "/")
            if not path:
                raise RuntimeError("Download fail hua.")
        except Exception as exc:
            log.exception("stream download failed chat=%s", chat_id)
            await status.edit_text(f"❌ Media download nahi hua: `{exc}`\n\n{BRAND_TAG}")
            return
        title = (getattr(media, "title", None) or getattr(media, "file_name", None)
                 or ("Voice Note" if src.voice else "Telegram Media"))
        track = Track(
            title=str(title), stream_url=str(path), is_video=is_video, requested_by=user_id,
            requested_name=message.from_user.first_name if message.from_user else "",
            duration_sec=getattr(media, "duration", None),
        )
        async with chat_locks[chat_id]:
            is_idle = now_playing[chat_id] is None and len(queues[chat_id]) == 0
            queues[chat_id].append(track)
            position = len(queues[chat_id])
        if is_idle:
            try:
                await status.delete()
            except Exception:
                pass
            await play_next_in_chat(chat_id)
        else:
            await status.edit_text(
                f"➕ **Queue #{position} mein add hua ({track.media_type}):** {track.title}\n\n{BRAND_TAG}"
            )

    @bot.on_callback_query(filters.regex(r"^ctrl:"))
    async def on_control_callback(client: Client, query: CallbackQuery) -> None:
        msg = query.message
        if not is_group_chat(msg) or not query.from_user:
            await query.answer("Ye button sirf group mein kaam karta hai.", show_alert=True)
            return

        assert msg is not None
        chat_id = msg.chat.id
        user_id = query.from_user.id
        auth_store.register_group(chat_id)

        action = (query.data or "").split(":", maxsplit=1)[-1]

        if not await can_control_playback(client, chat_id, user_id, action):
            await query.answer(
                "Authorized users sirf Skip aur Stop use kar sakte hain. Baaki buttons sirf Group Admins ke liye hain!",
                show_alert=True,
            )
            return

        if action == "del_thumb":
            try:
                await msg.delete()
                if now_playing_msg_id[chat_id] == msg.id:
                    now_playing_msg_id[chat_id] = None
                await query.answer("Thumbnail delete kar diya gaya.")
            except Exception:
                await query.answer("Thumbnail delete nahi ho saka.", show_alert=True)
            return

        if action == "skip":
            if now_playing[chat_id] is None and not queues[chat_id]:
                await query.answer("Queue khali hai.", show_alert=True)
                return
            await query.answer("Skipping...")
            await client.send_message(
                chat_id=chat_id,
                text=f"⏭️ Moving to next track...\n\n{BRAND_TAG}",
            )
            await play_next_in_chat(chat_id)
            return

        if action == "pause":
            try:
                changed, status_text = await perform_pause(chat_id)
                if changed:
                    try:
                        await msg.edit_reply_markup(
                            reply_markup=build_now_playing_keyboard(paused=True)
                        )
                    except Exception:
                        pass
                await query.answer(status_text, show_alert=not changed)
            except Exception as exc:
                await query.answer(f"Error: {exc}", show_alert=True)
            return

        if action == "resume":
            try:
                changed, status_text = await perform_resume(chat_id)
                if changed:
                    try:
                        await msg.edit_reply_markup(
                            reply_markup=build_now_playing_keyboard(paused=False)
                        )
                    except Exception:
                        pass
                await query.answer(status_text, show_alert=not changed)
            except Exception as exc:
                await query.answer(f"Error: {exc}", show_alert=True)
            return

        if action == "stop":
            status_text = await perform_stop(chat_id)
            await query.answer("Stopped.")
            await client.send_message(
                chat_id=chat_id,
                text=f"{status_text}\n\n{BRAND_TAG}",
            )
            return

    @calls.on_update()
    async def on_call_update(_: PyTgCalls, update: Update) -> None:
        if isinstance(update, StreamEnded):
            chat_id = update.chat_id
            # A stream we just replaced (skip/next) can emit a late StreamEnded; ignore it.
            if time.monotonic() - last_play_at[chat_id] < 3:
                return
            log.info("Stream ended in chat=%s, moving to next track", chat_id)
            await play_next_in_chat(chat_id)


# ==================== LIFECYCLE & RUNNER ====================
async def start_with_floodwait(client_obj: Client, label: str) -> None:
    """Start a client; on Telegram FloodWait, sleep it out instead of crashing
    (a crash loop re-logins on every restart and keeps extending the ban)."""
    from pyrogram.errors import AuthKeyDuplicated, FloodWait

    while True:
        try:
            await client_obj.start()
            return
        except AuthKeyDuplicated:
            log.error(
                "%s: AUTH_KEY_DUPLICATED - yeh session kisi doosri jagah chal raha hai. "
                "Doosra instance band karein ya naya session string banayein. 60s baad retry.",
                label,
            )
            try:
                await client_obj.disconnect()
            except Exception:
                pass
            await asyncio.sleep(60)
        except FloodWait as exc:
            wait = int(getattr(exc, "value", 0) or 60) + 5
            log.warning("%s login FloodWait: sleeping %ss", label, wait)
            try:
                await client_obj.disconnect()
            except Exception:
                pass
            await asyncio.sleep(wait)


async def run_services() -> None:
    global bot, assistant, calls

    bot = Client(
        name="epic_music_bot_client",
        api_id=get_api_id(),
        api_hash=get_api_hash(),
        bot_token=get_bot_token(),
        in_memory=True,
    )
    assistant = Client(
        name="epic_music_assistant_client",
        api_id=get_api_id(),
        api_hash=get_api_hash(),
        session_string=get_string_session(),
        in_memory=True,
    )
    calls = PyTgCalls(assistant)

    register_handlers()

    try:
        # Start assistant + calls BEFORE the bot, so no /play update can arrive
        # while PyTgCalls is not yet running (ClientNotStarted).
        await start_with_floodwait(assistant, "assistant")
        await calls.start()
        await start_with_floodwait(bot, "bot")
        me = await bot.get_me()
        log.info("Epic Music Bot online as @%s", me.username or me.first_name)
        await idle()
    finally:
        for chat_id in list(now_playing.keys()):
            if now_playing[chat_id] is not None:
                await safe_leave_call(chat_id)
                now_playing[chat_id] = None
                is_paused[chat_id] = False
                now_playing_msg_id[chat_id] = None
        for client_obj in (assistant, bot):
            if client_obj is not None:
                try:
                    await client_obj.stop()
                except ConnectionError:
                    pass
                except Exception:
                    log.exception("Client stop karte waqt error aaya")
        auth_store.close()


def main() -> None:
    validate_config()
    try:
        asyncio.run(run_services())
    except KeyboardInterrupt:
        log.info("Shutdown signal mila (Ctrl+C). Bot band ho raha hai...")


if __name__ == "__main__":
    main()
