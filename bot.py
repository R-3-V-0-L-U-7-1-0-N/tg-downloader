import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import shutil
import subprocess
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

import yt_dlp
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import (
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MenuButtonWebApp,
    Message,
    ReplyParameters,
    WebAppInfo,
)
from aiogram.webhook.aiohttp_server import SimpleRequestHandler

BASE_DIR = Path(__file__).resolve().parent


def load_dotenv_file(env_path: Path) -> None:
    """Load key=value pairs from a local .env file without extra dependencies."""
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def parse_int_env(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


load_dotenv_file(BASE_DIR / ".env")

# --- Configuration ---
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
OWNER_ID = parse_int_env("OWNER_ID", 0)
PUBLIC_URL = (
    os.getenv("PUBLIC_URL", "").strip()
    or os.getenv("RENDER_EXTERNAL_URL", "").strip()
).rstrip("/")
PORT = parse_int_env("PORT", 8080)
USE_WEBHOOK = os.getenv("USE_WEBHOOK", "0").strip() == "1"
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip() or None
WEBHOOK_PATH = "/webhook"

HTML_FILE = BASE_DIR / "index.html"
DOWNLOAD_DIR = BASE_DIR / "downloads"
DOWNLOAD_DIR.mkdir(exist_ok=True)
COOKIES_FILE = BASE_DIR / "cookies.txt"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)

# Decode cookies from base64 env variable if provided
cookies_b64 = os.getenv("COOKIES_B64", "").strip()
if cookies_b64 and not COOKIES_FILE.exists():
    try:
        COOKIES_FILE.write_bytes(base64.b64decode(cookies_b64))
    except Exception as exc:
        logging.warning("Failed to decode COOKIES_B64: %s", exc)

MAX_TG_SIZE = 49 * 1024 * 1024  # 49MB safety limit for Telegram Bot API
URL_PATTERN = re.compile(
    r"(https?://(?:[\w-]+\.)?"
    r"(?:youtube\.com|youtu\.be|tiktok\.com|instagram\.com|facebook\.com|fb\.watch|x\.com|twitter\.com)/\S+)"
)

BOT_APP_KEY: web.AppKey[Bot] = web.AppKey("bot", Bot)

dp = Dispatcher()
dp.message.filter(F.from_user.id == OWNER_ID)

BACKGROUND_TASKS: set[asyncio.Task[Any]] = set()


# --- Telegram Mini App Auth Verification ---
def verify_telegram_init_data(init_data: str) -> int | None:
    """Validate Telegram WebApp initData signature and return user ID."""
    if not init_data or not BOT_TOKEN:
        return None

    parsed = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = parsed.pop("hash", None)
    if not received_hash:
        return None

    data_check_string = "\n".join(
        f"{key}={value}" for key, value in sorted(parsed.items())
    )
    secret_key = hmac.new(
        b"WebAppData", BOT_TOKEN.encode("utf-8"), hashlib.sha256
    ).digest()
    computed_hash = hmac.new(
        secret_key, data_check_string.encode("utf-8"), hashlib.sha256
    ).hexdigest()

    if not hmac.compare_digest(computed_hash, received_hash):
        return None

    try:
        user_data = json.loads(parsed.get("user", "{}"))
        return int(user_data.get("id", 0))
    except (ValueError, TypeError, json.JSONDecodeError):
        return None


# --- Media Processing ---
def compress_video(input_path: Path, output_path: Path, duration: int) -> Path:
    """Compress video using FFmpeg to fit under Telegram 50MB limit."""
    if not shutil.which("ffmpeg"):
        raise RuntimeError("FFmpeg is not installed or not found on PATH.")

    safe_duration = max(duration or 60, 1)
    target_total_kbps = int((43 * 8192) / safe_duration)
    video_kbps = max(250, min(target_total_kbps - 128, 3500))

    cmd = [
        "ffmpeg", "-y", "-i", str(input_path),
        "-vf", "scale='min(720,iw)':-2",
        "-c:v", "libx264", "-b:v", f"{video_kbps}k",
        "-maxrate", f"{video_kbps}k", "-bufsize", f"{video_kbps * 2}k",
        "-preset", "veryfast", "-threads", "2",
        "-c:a", "aac", "-b:a", "128k",
        "-movflags", "+faststart",
        str(output_path),
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return output_path


def download_media_sync(
    url: str, uid: str, audio_only: bool = False, max_height: int = 1080
) -> dict[str, Any]:
    """Download media with yt-dlp in a worker thread."""
    output_template = str(DOWNLOAD_DIR / f"{uid}.%(ext)s")

    ydl_opts: dict[str, Any] = {
        "outtmpl": output_template,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 20,
        "retries": 3,
    }

    if COOKIES_FILE.exists():
        ydl_opts["cookiefile"] = str(COOKIES_FILE)

    if audio_only:
        ydl_opts.update({
            "format": "bestaudio/best",
            "postprocessors": [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }],
        })
    else:
        ydl_opts.update({
            "format": (
                f"bestvideo[ext=mp4][height<={max_height}][filesize<45M]+bestaudio[ext=m4a]/"
                f"best[ext=mp4][height<={max_height}][filesize<48M]/"
                f"bestvideo[height<={max_height}]+bestaudio/best"
            ),
            "merge_output_format": "mp4",
        })

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)

    if not isinstance(info, dict):
        raise RuntimeError("Failed to extract media information from URL.")

    ext = "mp3" if audio_only else "mp4"
    matches = [
        p for p in DOWNLOAD_DIR.glob(f"{uid}.*")
        if not p.name.endswith((".part", ".ytdl"))
    ]
    file_path = next(
        (p for p in matches if p.suffix == f".{ext}"),
        matches[0] if matches else None,
    )

    if not file_path or not file_path.exists():
        raise FileNotFoundError("Output file was not created by yt-dlp.")

    duration = int(info.get("duration") or 0)

    if not audio_only and file_path.stat().st_size > MAX_TG_SIZE:
        compressed_path = DOWNLOAD_DIR / f"{uid}_compressed.mp4"
        file_path = compress_video(file_path, compressed_path, duration)

    return {
        "path": file_path,
        "title": str(info.get("title") or "Media")[:1000],
        "duration": duration,
        "width": int(info.get("width") or 0) or None,
        "height": int(info.get("height") or 0) or None,
    }


async def safe_edit_text(msg: Message, text: str) -> None:
    try:
        await msg.edit_text(text)
    except Exception as exc:
        logging.debug("Could not edit status message: %s", exc)


async def execute_download_and_send(
    bot: Bot,
    chat_id: int,
    url: str,
    audio_only: bool = False,
    max_height: int = 1080,
    reply_to_message_id: int | None = None,
) -> None:
    """Download media and send it directly to the user chat."""
    reply_params = (
        ReplyParameters(message_id=reply_to_message_id)
        if reply_to_message_id is not None
        else None
    )
    status = await bot.send_message(
        chat_id=chat_id,
        text="Downloading...",
        reply_parameters=reply_params,
    )
    uid = uuid.uuid4().hex

    try:
        result = await asyncio.to_thread(
            download_media_sync, url, uid, audio_only, max_height
        )
        file_path: Path = result["path"]

        if file_path.stat().st_size > 50 * 1024 * 1024:
            await safe_edit_text(
                status, "File still exceeds Telegram 50MB limit after compression."
            )
            return

        await safe_edit_text(status, "Uploading...")
        media = FSInputFile(file_path)

        if audio_only:
            await bot.send_audio(
                chat_id=chat_id,
                audio=media,
                title=result["title"],
                duration=result["duration"] or None,
            )
        else:
            await bot.send_video(
                chat_id=chat_id,
                video=media,
                caption=result["title"],
                duration=result["duration"] or None,
                width=result["width"],
                height=result["height"],
                supports_streaming=True,
            )

        try:
            await status.delete()
        except Exception:
            pass

    except Exception as exc:
        logging.error("Download failed for %s: %s", url, exc)
        await safe_edit_text(status, f"Download failed:\n{str(exc)[:300]}")
    finally:
        for temp_file in DOWNLOAD_DIR.glob(f"{uid}*"):
            temp_file.unlink(missing_ok=True)


# --- Telegram Bot Handlers ---
@dp.message(Command("start"))
async def cmd_start(message: Message) -> None:
    markup = None
    if PUBLIC_URL.startswith("https://"):
        markup = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="Open Downloader App",
                        web_app=WebAppInfo(url=PUBLIC_URL),
                    )
                ]
            ]
        )

    await message.answer(
        "Private Downloader ready.\n"
        "- Open the Mini App button below.\n"
        "- Or paste any link directly here.\n"
        "- Use /mp3 <url> for audio only.",
        reply_markup=markup,
    )


@dp.message(Command("mp3"))
async def cmd_mp3(message: Message, bot: Bot) -> None:
    match = URL_PATTERN.search(message.text or "")
    if not match:
        await message.reply("Usage: /mp3 https://...")
        return
    await execute_download_and_send(
        bot=bot,
        chat_id=message.chat.id,
        url=match.group(1),
        audio_only=True,
        reply_to_message_id=message.message_id,
    )


@dp.message(F.text)
async def handle_direct_link(message: Message, bot: Bot) -> None:
    match = URL_PATTERN.search(message.text or "")
    if not match:
        return
    await execute_download_and_send(
        bot=bot,
        chat_id=message.chat.id,
        url=match.group(1),
        audio_only=False,
        reply_to_message_id=message.message_id,
    )


# --- HTTP / Mini App Endpoints ---
async def handle_index(_request: web.Request) -> web.StreamResponse:
    if not HTML_FILE.exists():
        return web.Response(text="index.html not found", status=404)
    return web.FileResponse(HTML_FILE)


async def handle_health(_request: web.Request) -> web.Response:
    return web.json_response({"status": "ok"})


async def handle_api_download(request: web.Request) -> web.Response:
    init_data = request.headers.get("X-Telegram-Init-Data", "")
    user_id = verify_telegram_init_data(init_data)
    if user_id != OWNER_ID:
        return web.json_response({"ok": False, "error": "Unauthorized"}, status=403)

    try:
        payload = await request.json()
    except json.JSONDecodeError:
        return web.json_response({"ok": False, "error": "Invalid JSON"}, status=400)

    raw_url = str(payload.get("url", "")).strip()
    match = URL_PATTERN.search(raw_url)
    if not match:
        return web.json_response(
            {"ok": False, "error": "Unsupported or invalid URL"}, status=400
        )

    mode = str(payload.get("mode", "video")).lower()
    audio_only = mode == "audio"
    try:
        max_height = int(payload.get("quality", 1080))
    except (ValueError, TypeError):
        max_height = 1080
    if max_height not in (480, 720, 1080):
        max_height = 1080

    bot = request.app[BOT_APP_KEY]
    task = asyncio.create_task(
        execute_download_and_send(
            bot=bot,
            chat_id=OWNER_ID,
            url=match.group(1),
            audio_only=audio_only,
            max_height=max_height,
        )
    )
    BACKGROUND_TASKS.add(task)
    task.add_done_callback(BACKGROUND_TASKS.discard)

    return web.json_response(
        {"ok": True, "message": "Download started. Check your chat."}
    )


# --- Startup & Main ---
async def configure_menu_button(bot: Bot) -> None:
    if PUBLIC_URL.startswith("https://"):
        await bot.set_chat_menu_button(
            menu_button=MenuButtonWebApp(
                text="Downloader",
                web_app=WebAppInfo(url=PUBLIC_URL),
            )
        )


async def main() -> None:
    if not BOT_TOKEN or OWNER_ID == 0:
        raise ValueError("Set BOT_TOKEN and OWNER_ID environment variables first.")

    bot = Bot(token=BOT_TOKEN)

    app = web.Application()
    app[BOT_APP_KEY] = bot
    app.router.add_get("/", handle_index)
    app.router.add_get("/health", handle_health)
    app.router.add_post("/api/download", handle_api_download)

    use_webhook_active = USE_WEBHOOK and PUBLIC_URL.startswith("https://")
    if USE_WEBHOOK and not use_webhook_active:
        logging.warning(
            "USE_WEBHOOK=1 but PUBLIC_URL/RENDER_EXTERNAL_URL is missing. Falling back to polling."
        )

    if use_webhook_active:
        SimpleRequestHandler(
            dispatcher=dp, bot=bot, secret_token=WEBHOOK_SECRET
        ).register(app, path=WEBHOOK_PATH)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host="0.0.0.0", port=PORT)
    await site.start()
    logging.info("Web server listening on port %s", PORT)

    await configure_menu_button(bot)

    try:
        if use_webhook_active:
            await bot.set_webhook(
                url=f"{PUBLIC_URL}{WEBHOOK_PATH}",
                secret_token=WEBHOOK_SECRET,
                drop_pending_updates=True,
            )
            logging.info("Webhook set to %s%s", PUBLIC_URL, WEBHOOK_PATH)
            await asyncio.Event().wait()
        else:
            await bot.delete_webhook(drop_pending_updates=True)
            logging.info("Starting polling mode...")
            await dp.start_polling(bot)
    finally:
        await runner.cleanup()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
