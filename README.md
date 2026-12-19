# Epic Music Bot (@epic_india)

A production-ready Telegram Music & Video Streaming Bot built with **Pyrogram**, **PyTgCalls**, **yt-dlp**, and **SQLite** (with automatic JSON backup for Group IDs and Authorized User IDs). Engineered to run smoothly locally on **Windows** and in production on **Railway** (with `ffmpeg` support).

---

## Key Features

- **Audio & Video Voice Chat Playback**: Stream audio (`/play`) and video (`/vplay`) directly into Telegram Group / Supergroup voice chats using `PyTgCalls` and `yt-dlp`.
- **Per-Chat Queue & Auto-Next**: Independent queues (`deque`) and locks per chat so multiple groups run isolated playback without interfering with each other, automatically advancing to the next track when a stream ends.
- **Song Thumbnail Card + Inline Controls**: Displays the track thumbnail photo (with automatic text fallback if unavailable) along with inline control buttons restricted to **Group Admins** and **Authorized (`/auth`) users**:
  - Row 1: `Skip` | `Pause` / `Resume` | `Stop`
  - Row 2: `Delete Thumbnail` (deletes the Now Playing message/card)
- **Role-Based Access Control (`/auth` & `/unauth`)**:
  - Normal members can request tracks (`/play`, `/vplay`).
  - Group Admins and `/auth` users can control playback (`/skip`, `/next`, `/pause`, `/resume`, `/stop`) and use the inline playback buttons.
  - Only Group Admins can grant (`/auth`) or revoke (`/unauth`) authorization.
- **Command Auto-Deletion**: Automatically deletes command messages after reading them (when the bot has message-delete permissions in the chat).
- **Group IDs & Auth IDs JSON Sync (`auth_backup.json`)**: Automatically maintains a portable `auth_backup.json` file alongside `musicbot.db` containing tracked group IDs and authorized user IDs per group, and restores from JSON if the SQLite database starts empty.
- **Windows & Railway Ready**: Configures `WindowsProactorEventLoopPolicy` on Windows to avoid `NotImplementedError` on subprocesses while staying compatible with Linux/Railway containers.

---

## Project Structure

```text
epic-music-bot/
├── main.py            # Core bot, assistant, PyTgCalls streaming, queue & auth store
├── config.py          # Credentials and settings with environment variable fallbacks
├── requirements.txt   # Python dependencies
├── Procfile           # Process definition for deployment platforms
├── Dockerfile         # Container build with ffmpeg and Python dependencies
├── .dockerignore      # Excludes local DB/cache/temp files from Docker builds
├── .gitignore         # Excludes secrets, DB/JSON runtime files, and caches from Git
└── README.md          # Project documentation
```

*(Generated automatically at runtime: `musicbot.db` and `auth_backup.json`.)*

---

## Commands Reference

| Command | Who Can Use | Description |
| :--- | :--- | :--- |
| `/play <query/link>` | All Group Members | Search or fetch a song/link and play or add to queue (Audio) |
| `/vplay <query/link>` | All Group Members | Search or fetch a video/link and play or add to queue (Video) |
| `/skip` | Admins & Auth Users | Skip the current track and play the next track in queue |
| `/next` | Admins & Auth Users | Same as `/skip` — move to the next track in queue |
| `/pause` | Admins & Auth Users | Pause the active voice chat stream |
| `/resume` | Admins & Auth Users | Resume a paused voice chat stream |
| `/stop` | Admins & Auth Users | Stop playback, clear the queue, and leave the voice chat |
| `/auth` (reply or `<user_id>`) | Group Admins Only | Authorize a user to use playback controls and inline buttons |
| `/unauth` (reply or `<user_id>`) | Group Admins Only | Remove a user from the group's authorized list |

---

## Configuration & Environment Variables

Set these credentials either via **Environment Variables** (recommended for Railway/production) or in `config.py` (for local testing):

| Variable | Required | Description |
| :--- | :---: | :--- |
| `API_ID` | Yes | Telegram API ID from `my.telegram.org` |
| `API_HASH` | Yes | Telegram API Hash from `my.telegram.org` |
| `BOT_TOKEN` | Yes | Bot token from `@BotFather` |
| `STRING_SESSION` | Yes | Pyrogram string session for the Assistant account |
| `DB_FILENAME` | No | SQLite database filename (default: `musicbot.db`) |
| `AUTH_JSON_FILENAME` | No | JSON backup filename for Group IDs & Auth IDs (default: `auth_backup.json`) |
| `BRAND_TAG` | No | Footer tag appended to bot messages (default: `@epic_india`) |
| `RAILWAY_VOLUME_MOUNT_PATH` | No | Mount directory for persistent storage (e.g., `/data`) |

---

## Local Setup (Windows)

1. Install **Python 3.11+** and ensure **`ffmpeg`** is installed and added to your system `PATH`.
2. Install Python dependencies:
   ```bash
   pip install -r requirements.txt
   ```
3. Configure `API_ID`, `API_HASH`, `BOT_TOKEN`, and `STRING_SESSION` in `config.py` or environment variables.
4. Run the bot:
   ```bash
   python main.py
   ```

---

## Deployment on Railway

1. Push your project files to a **GitHub** repository (keep real secrets out of `config.py` and use Railway Variables).
2. Create a new project on **Railway** and deploy from your GitHub repository using the included `Dockerfile` (which installs `ffmpeg`).
3. Add `API_ID`, `API_HASH`, `BOT_TOKEN`, and `STRING_SESSION` under **Variables**.
4. *(Optional)* Attach a **Volume** (for example at `/data`) and set `RAILWAY_VOLUME_MOUNT_PATH=/data` so `musicbot.db` and `auth_backup.json` persist across redeploys.
5. Add both the **Bot** and the **Assistant** account to your target group(s)/supergroup(s), grant the bot admin/delete-message permissions as needed, and test `/play` in a voice chat.

---

## Group IDs & Auth IDs Backup (`auth_backup.json`)

Whenever groups are registered or users are authorized/unauthorized, `auth_backup.json` is atomically updated in the following format:

```json
{
  "groups": [
    -1004413547137
  ],
  "auth_users": {
    "-1004413547137": [
      123456789
    ]
  }
}
```

If you want to keep a snapshot in Git, you can manually commit `auth_backup.json` whenever needed while keeping runtime secrets out of the repository.

@epic_india
## Moderation & Tag-All (admins only)
- `/ban`, `/unban`, `/kick`, `/mute`, `/unmute` — target by reply, mention, `user_id` or `@username`.
- `/all <text>` — shows a single 💌; all members are tagged invisibly behind it (up to 90 per message), replying to the original message. Reply to any text/media/file with `/all` to tag under it.
- `/stream` — reply to an audio / voice note / video with `/stream` to play it in the voice chat.
- Now Playing card shows **Requested by:** with a clickable mention.
