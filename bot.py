import asyncio
import base64
import html
import logging
import platform
import shutil
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yt_dlp
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatAction, ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.filters import Command
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MenuButtonCommands,
    Message,
    ReplyParameters,
)
from aiogram.webhook.aiohttp_server import SimpleRequestHandler

from config import (
    BOT_TOKEN,
    COOKIES_FILE,
    DOWNLOAD_DIR,
    DOWNLOAD_TIMEOUT_SEC,
    INSPECT_TIMEOUT_SEC,
    OWNER_ID,
    PORT,
    PROGRESS_REFRESH_SEC,
    PROXY_URL,
    PUBLIC_URL,
    TG_HARD_LIMIT_BYTES,
    USE_WEBHOOK,
    WEBHOOK_PATH,
    WEBHOOK_SECRET,
    HistoryStore,
    UserSettings,
    init_cookies_from_env,
)
from downloader import (
    JobCancelledError,
    JobState,
    build_progress_bar,
    clean_text,
    detect_platform,
    diagnose_error,
    download_media_sync,
    extract_supported_url,
    format_bytes,
    format_duration,
    inspect_media_sync,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)

START_TIME = time.monotonic()
SETTINGS = UserSettings.load()
HISTORY = HistoryStore.load()

ON_BADGE = "\u2705 ON"
OFF_BADGE = "\u274c OFF"
DIVIDER = "\u2501" * 20

dp = Dispatcher()
dp.message.filter(F.from_user.id == OWNER_ID)
dp.callback_query.filter(F.from_user.id == OWNER_ID)


@dataclass
class PendingMedia:
    token: str
    url: str
    meta: dict[str, Any]
    created_at: float


PENDING_LINKS: dict[str, PendingMedia] = {}
ACTIVE_JOBS: dict[str, JobState] = {}
BACKGROUND_TASKS: set[asyncio.Task[Any]] = set()


def spawn_task(coro: Any) -> asyncio.Task[Any]:
    task = asyncio.create_task(coro)
    BACKGROUND_TASKS.add(task)
    task.add_done_callback(BACKGROUND_TASKS.discard)
    return task


def store_pending(url: str, meta: dict[str, Any]) -> str:
    token = uuid.uuid4().hex[:8]
    PENDING_LINKS[token] = PendingMedia(
        token=token, url=url, meta=meta, created_at=time.monotonic()
    )
    while len(PENDING_LINKS) > 80:
        oldest_key = next(iter(PENDING_LINKS))
        PENDING_LINKS.pop(oldest_key, None)
    return token


def cookies_status_text() -> str:
    if COOKIES_FILE.exists() and COOKIES_FILE.stat().st_size > 0:
        size = format_bytes(COOKIES_FILE.stat().st_size)
        return f"\u2705 Loaded ({size})"
    return "\u26aa Not loaded"


async def safe_edit_message(
    msg: Message,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    try:
        await msg.edit_text(
            text=text,
            reply_markup=reply_markup,
            disable_web_page_preview=True,
        )
    except TelegramRetryAfter as exc:
        await asyncio.sleep(min(exc.retry_after, 5))
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            logging.debug("Telegram edit warning: %s", exc)
    except Exception as exc:
        logging.debug("Edit message error: %s", exc)


# --- UI Builders ---
def build_main_menu_text() -> str:
    mode_lbl = "\U0001f39b\ufe0f Ask Options" if SETTINGS.mode == "ask" else "\u26a1 Instant Download"
    return (
        "<b>\U0001f680 Private Media Downloader v4</b>\n"
        f"{DIVIDER}\n"
        "Drop any link right here in chat:\n"
        "<code>YouTube \u2022 TikTok \u2022 Instagram \u2022 Facebook \u2022 X</code>\n\n"
        f"\U0001f3af <b>Mode:</b> {mode_lbl}\n"
        f"\U0001f3ac <b>Default Quality:</b> {SETTINGS.default_quality}p\n"
        f"\U0001f36a <b>Cookies:</b> {cookies_status_text()}\n"
        f"\u2699\ufe0f <b>Active Jobs:</b> {len(ACTIVE_JOBS)}"
    )


def build_main_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="\u2699\ufe0f Settings", callback_data="nav:settings"),
                InlineKeyboardButton(text="\U0001f4ca Status", callback_data="nav:status"),
            ],
            [
                InlineKeyboardButton(text="\U0001f4dc History", callback_data="nav:history"),
                InlineKeyboardButton(text="\U0001f36a Cookies", callback_data="nav:cookies"),
            ],
        ]
    )


def build_settings_text() -> str:
    return (
        "<b>\u2699\ufe0f Bot Settings</b>\n"
        f"{DIVIDER}\n"
        "Tap any option below to toggle it live:"
    )


def build_settings_kb() -> InlineKeyboardMarkup:
    mode_text = (
        "Mode: \U0001f39b\ufe0f Ask Options"
        if SETTINGS.mode == "ask"
        else "Mode: \u26a1 Instant Download"
    )
    comp_badge = ON_BADGE if SETTINGS.auto_compress else OFF_BADGE
    cap_badge = ON_BADGE if SETTINGS.send_caption else OFF_BADGE
    log_badge = ON_BADGE if SETTINGS.show_live_logs else OFF_BADGE

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=mode_text, callback_data="set:mode")],
            [
                InlineKeyboardButton(
                    text=f"Default Quality: {SETTINGS.default_quality}p",
                    callback_data="set:quality",
                )
            ],
            [InlineKeyboardButton(text=f"Auto-Compress (>49MB): {comp_badge}", callback_data="set:compress")],
            [InlineKeyboardButton(text=f"Include Caption: {cap_badge}", callback_data="set:caption")],
            [InlineKeyboardButton(text=f"Show Live Logs: {log_badge}", callback_data="set:logs")],
            [InlineKeyboardButton(text="\u2b05\ufe0f Back", callback_data="nav:home")],
        ]
    )


def build_options_card(token: str, meta: dict[str, Any]) -> tuple[str, InlineKeyboardMarkup]:
    title = html.escape(meta.get("title") or "Untitled")[:120]
    plat = html.escape(meta.get("platform") or "Web")
    uploader = html.escape(meta.get("uploader") or "Unknown")[:50]
    dur = format_duration(meta.get("duration"))
    max_h = int(meta.get("max_height") or 0)
    res_line = f"{max_h}p" if max_h else "Auto"
    strat = html.escape(str(meta.get("strategy") or "auto"))

    text = (
        f"<b>\U0001f3ac {title}</b>\n"
        f"{DIVIDER}\n"
        f"\U0001f310 <b>Platform:</b> {plat} (<code>{strat}</code>)\n"
        f"\U0001f464 <b>Creator:</b> {uploader}\n"
        f"\u23f1\ufe0f <b>Duration:</b> {dur}  |  \U0001f4d0 <b>Max:</b> {res_line}\n\n"
        "Select format to start:"
    )

    estimates: dict[int, int] = meta.get("estimates") or {}

    def q_label(q: int) -> str:
        sz = estimates.get(q)
        return f"\U0001f3ac {q}p (~{format_bytes(sz)})" if sz else f"\U0001f3ac {q}p"

    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(text=q_label(1080), callback_data=f"dl:{token}:1080"),
            InlineKeyboardButton(text=q_label(720), callback_data=f"dl:{token}:720"),
        ],
        [
            InlineKeyboardButton(text=q_label(480), callback_data=f"dl:{token}:480"),
            InlineKeyboardButton(text="\u26a1 Best Auto", callback_data=f"dl:{token}:best"),
        ],
        [
            InlineKeyboardButton(text="\U0001f3b5 Audio MP3", callback_data=f"dl:{token}:mp3"),
            InlineKeyboardButton(text="\U0001f5bc\ufe0f Thumbnail", callback_data=f"dl:{token}:thumb"),
        ],
        [
            InlineKeyboardButton(text="\U0001f50d Info", callback_data=f"dl:{token}:info"),
            InlineKeyboardButton(text="\u274c Cancel", callback_data=f"dl:{token}:cancel"),
        ],
    ]
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def render_live_telemetry(state: JobState) -> tuple[str, InlineKeyboardMarkup]:
    snap = state.snapshot()
    stage = snap["stage"]

    stage_order = ["inspect", "download", "process", "upload"]
    stage_labels = {
        "inspect": "1. Inspect link",
        "download": "2. Download media",
        "process": "3. FFmpeg merge / compress",
        "upload": "4. Upload to Telegram",
    }

    current_idx = stage_order.index(stage) if stage in stage_order else 0
    step_lines = []
    for idx, key in enumerate(stage_order):
        if idx < current_idx:
            icon = "\u2705"
        elif idx == current_idx:
            icon = "\u23f3"
        else:
            icon = "\u2b1c"
        step_lines.append(f"{icon} {stage_labels[key]}")

    pct = float(snap["percent"])
    bar = build_progress_bar(pct)
    dl_b = int(snap["downloaded_bytes"])
    tot_b = int(snap["total_bytes"])
    spd = float(snap["speed_bps"])
    eta = snap["eta_sec"]
    elapsed = int(snap["elapsed"])

    lines = [
        f"<b>\u26a1 Live Job #{snap['job_id']}</b>  |  {html.escape(snap['platform'])} ({html.escape(snap['action_label'])})",
        DIVIDER,
        *step_lines,
        "",
        f"<code>{bar}</code> <b>{pct:.1f}%</b>",
    ]

    if stage == "download" and (dl_b > 0 or tot_b > 0):
        size_part = f"{format_bytes(dl_b)} / {format_bytes(tot_b)}" if tot_b else format_bytes(dl_b)
        spd_part = f"{format_bytes(spd)}/s" if spd > 0 else "..."
        eta_part = format_duration(eta) if eta is not None else "--:--"
        lines.append(f"\U0001f4e6 {size_part}  |  \U0001f680 {spd_part}")
        lines.append(f"\u23f3 ETA: {eta_part}  |  \u23f1\ufe0f Elapsed: {elapsed}s")
    else:
        lines.append(f"\U0001f4cc {html.escape(snap['detail'])}  |  \u23f1\ufe0f {elapsed}s")

    if SETTINGS.show_live_logs and snap["logs"]:
        tail = "\n".join(f"> {html.escape(line)}" for line in snap["logs"][-5:])
        lines.append("")
        lines.append(f"<b>\U0001f5a5\ufe0f Background Log:</b>\n<pre>{tail}</pre>")

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="\U0001f6d1 Abort Job",
                    callback_data=f"abort:{snap['job_id']}",
                )
            ]
        ]
    )
    return "\n".join(lines), kb


def build_status_text() -> str:
    uptime_sec = int(time.monotonic() - START_TIME)
    ffmpeg_ok = "\u2705 Ready" if shutil.which("ffmpeg") else "\u274c Missing"
    deno_ok = "\u2705 Ready" if shutil.which("deno") else "\u26a0\ufe0f Missing"
    proxy_ok = "\u2705 Set" if PROXY_URL else "\u26aa Off"
    dl_files = list(DOWNLOAD_DIR.glob("*"))
    dl_size = sum(p.stat().st_size for p in dl_files if p.is_file())
    run_mode = "Webhook (HTTPS)" if (USE_WEBHOOK and PUBLIC_URL.startswith("https://")) else "Polling"

    return (
        "<b>\U0001f4ca System Diagnostics (v4)</b>\n"
        f"{DIVIDER}\n"
        f"\U0001f40d <b>Python:</b> <code>{platform.python_version()}</code>\n"
        f"\U0001f4e5 <b>yt-dlp:</b> <code>{yt_dlp.version.__version__}</code>\n"
        f"\U0001f39e\ufe0f <b>FFmpeg:</b> {ffmpeg_ok}\n"
        f"\U0001f995 <b>Deno JS:</b> {deno_ok}\n"
        f"\U0001f36a <b>Cookies:</b> {cookies_status_text()}\n"
        f"\U0001f6e1\ufe0f <b>Proxy:</b> {proxy_ok}\n"
        f"\U0001f310 <b>Transport:</b> {run_mode}\n"
        f"\u2699\ufe0f <b>Active Jobs:</b> {len(ACTIVE_JOBS)}\n"
        f"\U0001f4be <b>Temp Cache:</b> {len(dl_files)} files ({format_bytes(dl_size)})\n"
        f"\u23f1\ufe0f <b>Uptime:</b> {format_duration(uptime_sec)}"
    )


def build_history_text() -> str:
    if not HISTORY.entries:
        return (
            "<b>\U0001f4dc Download History</b>\n"
            f"{DIVIDER}\n"
            "No completed downloads yet."
        )
    lines = [
        "<b>\U0001f4dc Recent Downloads</b>",
        DIVIDER,
    ]
    for idx, item in enumerate(HISTORY.entries[:10], start=1):
        title = html.escape(str(item.get("title", "Media"))[:42])
        plat = html.escape(str(item.get("platform", "Web")))
        kind = html.escape(str(item.get("kind", "MP4")))
        size = html.escape(str(item.get("size", "?")))
        lines.append(f"<b>{idx}.</b> [{plat} \u2022 {kind}] {title} ({size})")
    return "\n".join(lines)


def build_cookies_text() -> str:
    return (
        "<b>\U0001f36a Cookies Manager</b>\n"
        f"{DIVIDER}\n"
        f"<b>Status:</b> {cookies_status_text()}\n\n"
        "<b>How to update cookies:</b>\n"
        "1. Export <code>cookies.txt</code> (Netscape format) from your browser.\n"
        "2. Send the <code>cookies.txt</code> file directly in this chat.\n"
        "3. The bot activates it immediately for all platforms."
    )


# --- Live Refresher & Job Runners ---
async def live_ui_loop(
    bot: Bot,
    chat_id: int,
    status_msg: Message,
    state: JobState,
    stop_event: asyncio.Event,
) -> None:
    last_rendered = ""
    tick = 0
    while not stop_event.is_set():
        text, kb = render_live_telemetry(state)
        if text != last_rendered:
            await safe_edit_message(status_msg, text, kb)
            last_rendered = text

        if tick % 3 == 0:
            action = (
                ChatAction.UPLOAD_VIDEO
                if state.stage == "upload"
                else ChatAction.TYPING
            )
            try:
                await bot.send_chat_action(chat_id=chat_id, action=action)
            except Exception:
                pass
        tick += 1

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=PROGRESS_REFRESH_SEC)
        except asyncio.TimeoutError:
            continue


async def run_inspect_flow(
    bot: Bot,
    chat_id: int,
    url: str,
    reply_to_id: int | None = None,
) -> None:
    job_id = uuid.uuid4().hex[:6]
    platform_name = detect_platform(url)
    state = JobState(
        job_id=job_id,
        url=url,
        platform=platform_name,
        action_label="Inspect",
        stage="inspect",
    )
    ACTIVE_JOBS[job_id] = state

    reply_params = (
        ReplyParameters(message_id=reply_to_id) if reply_to_id is not None else None
    )
    init_text, init_kb = render_live_telemetry(state)
    status_msg = await bot.send_message(
        chat_id=chat_id,
        text=init_text,
        reply_markup=init_kb,
        reply_parameters=reply_params,
        disable_web_page_preview=True,
    )

    stop_ui = asyncio.Event()
    ui_task = asyncio.create_task(
        live_ui_loop(bot, chat_id, status_msg, state, stop_ui)
    )

    try:
        meta = await asyncio.wait_for(
            asyncio.to_thread(inspect_media_sync, url, state),
            timeout=INSPECT_TIMEOUT_SEC,
        )
        stop_ui.set()
        await ui_task

        token = store_pending(url, meta)
        card_text, card_kb = build_options_card(token, meta)
        await safe_edit_message(status_msg, card_text, card_kb)

    except asyncio.TimeoutError:
        state.request_cancel()
        stop_ui.set()
        await ui_task
        token = store_pending(url, {"url": url, "platform": platform_name, "title": url})
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="\U0001f501 Retry Inspect", callback_data=f"retry_in:{token}"),
                    InlineKeyboardButton(text="\u26a1 Force Download", callback_data=f"dl:{token}:best"),
                ],
                [InlineKeyboardButton(text="\U0001f5d1\ufe0f Dismiss", callback_data="msg:delete")],
            ]
        )
        await safe_edit_message(
            status_msg,
            (
                f"<b>\u23f0 Inspect Timed Out ({INSPECT_TIMEOUT_SEC}s)</b>\n"
                f"Platform: <b>{html.escape(platform_name)}</b>\n"
                "The site took too long to reply. Try Retry or Force Download."
            ),
            kb,
        )
    except JobCancelledError:
        stop_ui.set()
        await ui_task
        await safe_edit_message(status_msg, "\U0001f6d1 Inspection cancelled.")
    except Exception as exc:
        stop_ui.set()
        await ui_task
        err_text = clean_text(str(exc))
        cause, tip = diagnose_error(err_text)
        snap = state.snapshot()
        tail = "\n".join(f"> {html.escape(line)}" for line in snap["logs"][-5:])
        token = store_pending(url, {"url": url, "platform": platform_name, "title": url})
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="\U0001f501 Retry", callback_data=f"retry_in:{token}"),
                    InlineKeyboardButton(text="\u26a1 Force Best", callback_data=f"dl:{token}:best"),
                ],
                [
                    InlineKeyboardButton(text="\U0001f36a Cookies", callback_data="nav:cookies"),
                    InlineKeyboardButton(text="\U0001f5d1\ufe0f Dismiss", callback_data="msg:delete"),
                ],
            ]
        )
        msg_body = (
            f"<b>\u274c Inspect Failed (#{job_id})</b>\n"
            f"{DIVIDER}\n"
            f"\U0001f4a1 <b>Cause:</b> {html.escape(cause)}\n"
            f"\U0001f527 <b>Tip:</b> {html.escape(tip)}\n"
            f"<pre>{html.escape(err_text[:340])}</pre>"
        )
        if tail:
            msg_body += f"\n<b>Fallback Logs:</b>\n<pre>{tail}</pre>"
        await safe_edit_message(status_msg, msg_body, kb)
    finally:
        ACTIVE_JOBS.pop(job_id, None)


async def run_download_flow(
    bot: Bot,
    chat_id: int,
    url: str,
    action: str,
    status_msg: Message | None = None,
    token: str | None = None,
    reply_to_id: int | None = None,
    preferred_strategy: str | None = None,
) -> None:
    audio_only = action == "mp3"
    if action in ("1080", "720", "480"):
        max_height = int(action)
        action_label = f"{action}p"
    elif action == "mp3":
        max_height = 0
        action_label = "MP3"
    else:
        max_height = 0
        action_label = "Best"

    job_id = uuid.uuid4().hex[:6]
    uid = uuid.uuid4().hex
    platform_name = detect_platform(url)
    state = JobState(
        job_id=job_id,
        url=url,
        platform=platform_name,
        action_label=action_label,
        stage="download",
    )
    ACTIVE_JOBS[job_id] = state

    init_text, init_kb = render_live_telemetry(state)
    if status_msg is None:
        reply_params = (
            ReplyParameters(message_id=reply_to_id) if reply_to_id is not None else None
        )
        status_msg = await bot.send_message(
            chat_id=chat_id,
            text=init_text,
            reply_markup=init_kb,
            reply_parameters=reply_params,
            disable_web_page_preview=True,
        )
    else:
        await safe_edit_message(status_msg, init_text, init_kb)

    stop_ui = asyncio.Event()
    ui_task = asyncio.create_task(
        live_ui_loop(bot, chat_id, status_msg, state, stop_ui)
    )

    try:
        result = await asyncio.wait_for(
            asyncio.to_thread(
                download_media_sync,
                url,
                uid,
                state,
                audio_only,
                max_height,
                SETTINGS.auto_compress,
                preferred_strategy,
            ),
            timeout=DOWNLOAD_TIMEOUT_SEC,
        )

        file_path: Path = result["path"]
        size_bytes = int(result["size_bytes"])

        if size_bytes > TG_HARD_LIMIT_BYTES:
            stop_ui.set()
            await ui_task
            await safe_edit_message(
                status_msg,
                (
                    f"<b>\u26a0\ufe0f File Too Large ({format_bytes(size_bytes)})</b>\n"
                    "Telegram Bot API limits uploads to 50 MB. Try 480p or enable Auto-Compress in /settings."
                ),
            )
            return

        state.update(
            stage="upload",
            percent=100.0,
            detail=f"Uploading {format_bytes(size_bytes)} to Telegram...",
        )
        state.add_log(f"[telegram] Uploading {format_bytes(size_bytes)}...")

        media = FSInputFile(file_path)
        caption = html.escape(result["title"]) if SETTINGS.send_caption else None

        if audio_only:
            await bot.send_audio(
                chat_id=chat_id,
                audio=media,
                title=result["title"],
                performer=result.get("uploader") or None,
                duration=result["duration"] or None,
                caption=caption,
            )
        else:
            await bot.send_video(
                chat_id=chat_id,
                video=media,
                caption=caption,
                duration=result["duration"] or None,
                width=result["width"],
                height=result["height"],
                supports_streaming=True,
            )

        stop_ui.set()
        await ui_task

        elapsed = int(time.monotonic() - state.started_at)
        HISTORY.add(
            {
                "title": result["title"],
                "platform": platform_name,
                "kind": action_label,
                "size": format_bytes(size_bytes),
                "ts": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"),
            }
        )

        buttons = []
        if token and token in PENDING_LINKS and not audio_only:
            buttons.append(
                InlineKeyboardButton(
                    text="\U0001f3b5 Also Get MP3",
                    callback_data=f"dl:{token}:mp3",
                )
            )
        buttons.append(
            InlineKeyboardButton(text="\U0001f5d1\ufe0f Hide", callback_data="msg:delete")
        )
        await safe_edit_message(
            status_msg,
            (
                f"<b>\u2705 Completed (#{job_id})</b>\n"
                f"{html.escape(platform_name)} \u2022 {action_label} \u2022 "
                f"{format_bytes(size_bytes)} \u2022 {elapsed}s"
            ),
            InlineKeyboardMarkup(inline_keyboard=[buttons]),
        )

    except asyncio.TimeoutError:
        state.request_cancel()
        stop_ui.set()
        await ui_task
        await safe_edit_message(
            status_msg,
            (
                f"<b>\u23f0 Download Timed Out ({DOWNLOAD_TIMEOUT_SEC}s)</b>\n"
                "The server terminated the stalled job automatically."
            ),
            InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="\U0001f5d1\ufe0f Dismiss", callback_data="msg:delete")]
                ]
            ),
        )
    except JobCancelledError:
        stop_ui.set()
        await ui_task
        await safe_edit_message(
            status_msg,
            f"<b>\U0001f6d1 Job #{job_id} Aborted</b>",
            InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="\U0001f5d1\ufe0f Dismiss", callback_data="msg:delete")]
                ]
            ),
        )
    except Exception as exc:
        stop_ui.set()
        await ui_task
        err_text = clean_text(str(exc))
        cause, tip = diagnose_error(err_text)
        snap = state.snapshot()
        tail = "\n".join(f"> {html.escape(line)}" for line in snap["logs"][-5:])

        retry_row: list[InlineKeyboardButton] = []
        if token and token in PENDING_LINKS:
            retry_row.append(
                InlineKeyboardButton(
                    text="\U0001f501 Retry",
                    callback_data=f"dl:{token}:{action}",
                )
            )
        retry_row.append(
            InlineKeyboardButton(text="\U0001f36a Cookies", callback_data="nav:cookies")
        )

        body = (
            f"<b>\u274c Job #{job_id} Failed</b>\n"
            f"{DIVIDER}\n"
            f"\U0001f4a1 <b>Cause:</b> {html.escape(cause)}\n"
            f"\U0001f527 <b>Tip:</b> {html.escape(tip)}\n"
            f"<pre>{html.escape(err_text[:340])}</pre>"
        )
        if tail:
            body += f"\n<b>Background Logs:</b>\n<pre>{tail}</pre>"

        await safe_edit_message(
            status_msg,
            body,
            InlineKeyboardMarkup(
                inline_keyboard=[
                    retry_row,
                    [InlineKeyboardButton(text="\U0001f5d1\ufe0f Dismiss", callback_data="msg:delete")],
                ]
            ),
        )
    finally:
        ACTIVE_JOBS.pop(job_id, None)
        for temp_file in DOWNLOAD_DIR.glob(f"{uid}*"):
            temp_file.unlink(missing_ok=True)


# --- Command Handlers ---
@dp.message(Command("start"))
async def cmd_start(message: Message) -> None:
    await message.answer(build_main_menu_text(), reply_markup=build_main_menu_kb())


@dp.message(Command("settings"))
async def cmd_settings(message: Message) -> None:
    await message.answer(build_settings_text(), reply_markup=build_settings_kb())


@dp.message(Command("status"))
async def cmd_status(message: Message) -> None:
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="\U0001f504 Refresh", callback_data="nav:status"),
                InlineKeyboardButton(text="\u2b05\ufe0f Menu", callback_data="nav:home"),
            ]
        ]
    )
    await message.answer(build_status_text(), reply_markup=kb)


@dp.message(Command("history"))
async def cmd_history(message: Message) -> None:
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="\U0001f5d1\ufe0f Clear History", callback_data="hist:clear"),
                InlineKeyboardButton(text="\u2b05\ufe0f Menu", callback_data="nav:home"),
            ]
        ]
    )
    await message.answer(build_history_text(), reply_markup=kb)


@dp.message(Command("cookies"))
async def cmd_cookies(message: Message) -> None:
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="\U0001f5d1\ufe0f Clear Cookies", callback_data="cook:clear"),
                InlineKeyboardButton(text="\u2b05\ufe0f Menu", callback_data="nav:home"),
            ]
        ]
    )
    await message.answer(build_cookies_text(), reply_markup=kb)


@dp.message(Command("cancel"))
async def cmd_cancel(message: Message) -> None:
    if not ACTIVE_JOBS:
        await message.answer("No active jobs running right now.")
        return
    count = 0
    for state in list(ACTIVE_JOBS.values()):
        state.request_cancel()
        count += 1
    await message.answer(f"\U0001f6d1 Cancel signal sent to {count} active job(s).")


@dp.message(Command("mp3"))
async def cmd_mp3(message: Message, bot: Bot) -> None:
    url = extract_supported_url(message.text or "")
    if not url:
        await message.reply("Usage: <code>/mp3 https://...</code>")
        return
    spawn_task(
        run_download_flow(
            bot=bot,
            chat_id=message.chat.id,
            url=url,
            action="mp3",
            reply_to_id=message.message_id,
        )
    )


# --- Cookies File Upload Handler ---
@dp.message(F.document)
async def handle_cookies_upload(message: Message, bot: Bot) -> None:
    doc = message.document
    if not doc or not (doc.file_name or "").lower().endswith(".txt"):
        return
    if (doc.file_size or 0) > 2 * 1024 * 1024:
        await message.reply("File too large for cookies.txt (max 2MB).")
        return

    tmp_path = DOWNLOAD_DIR / f"cookies_{uuid.uuid4().hex}.txt"
    try:
        await bot.download(doc, destination=tmp_path)
        raw_bytes = tmp_path.read_bytes()
        text_preview = raw_bytes.decode("utf-8", errors="ignore")
        if "\t" not in text_preview and "netscape" not in text_preview.lower():
            await message.reply(
                "\u26a0\ufe0f This .txt file does not look like a Netscape cookies.txt export."
            )
            return
        COOKIES_FILE.write_bytes(raw_bytes)
        b64_val = base64.b64encode(raw_bytes).decode("ascii")
        b64_note = (
            f"\n\nOptional: to persist across Render restarts, set <code>COOKIES_B64</code> "
            f"(length {len(b64_val)} chars)."
        )
        await message.reply(
            f"\u2705 <b>Cookies loaded!</b> ({format_bytes(len(raw_bytes))}){b64_note}"
        )
    finally:
        tmp_path.unlink(missing_ok=True)


# --- Direct Link Handler ---
@dp.message(F.text)
async def handle_direct_link(message: Message, bot: Bot) -> None:
    url = extract_supported_url(message.text or "")
    if not url:
        return

    if SETTINGS.mode == "instant":
        spawn_task(
            run_download_flow(
                bot=bot,
                chat_id=message.chat.id,
                url=url,
                action=str(SETTINGS.default_quality),
                reply_to_id=message.message_id,
            )
        )
    else:
        spawn_task(
            run_inspect_flow(
                bot=bot,
                chat_id=message.chat.id,
                url=url,
                reply_to_id=message.message_id,
            )
        )


# --- Inline Button Callback Handler ---
@dp.callback_query()
async def handle_callbacks(callback: CallbackQuery, bot: Bot) -> None:
    data = callback.data or ""
    msg = callback.message
    if not isinstance(msg, Message):
        await callback.answer()
        return

    if data == "msg:delete":
        await callback.answer()
        try:
            await msg.delete()
        except Exception:
            pass
        return

    if data == "nav:home":
        await callback.answer()
        await safe_edit_message(msg, build_main_menu_text(), build_main_menu_kb())
        return

    if data == "nav:settings":
        await callback.answer()
        await safe_edit_message(msg, build_settings_text(), build_settings_kb())
        return

    if data == "nav:status":
        await callback.answer("Refreshed")
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="\U0001f504 Refresh", callback_data="nav:status"),
                    InlineKeyboardButton(text="\u2b05\ufe0f Menu", callback_data="nav:home"),
                ]
            ]
        )
        await safe_edit_message(msg, build_status_text(), kb)
        return

    if data == "nav:history":
        await callback.answer()
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="\U0001f5d1\ufe0f Clear History", callback_data="hist:clear"),
                    InlineKeyboardButton(text="\u2b05\ufe0f Menu", callback_data="nav:home"),
                ]
            ]
        )
        await safe_edit_message(msg, build_history_text(), kb)
        return

    if data == "hist:clear":
        HISTORY.clear()
        await callback.answer("History cleared")
        await safe_edit_message(
            msg,
            build_history_text(),
            InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="\u2b05\ufe0f Menu", callback_data="nav:home")]
                ]
            ),
        )
        return

    if data == "nav:cookies":
        await callback.answer()
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="\U0001f5d1\ufe0f Clear Cookies", callback_data="cook:clear"),
                    InlineKeyboardButton(text="\u2b05\ufe0f Menu", callback_data="nav:home"),
                ]
            ]
        )
        await safe_edit_message(msg, build_cookies_text(), kb)
        return

    if data == "cook:clear":
        COOKIES_FILE.unlink(missing_ok=True)
        await callback.answer("Cookies removed")
        await safe_edit_message(
            msg,
            build_cookies_text(),
            InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="\u2b05\ufe0f Menu", callback_data="nav:home")]
                ]
            ),
        )
        return

    if data.startswith("set:"):
        field_name = data.split(":", 1)[1]
        if field_name == "mode":
            SETTINGS.mode = "instant" if SETTINGS.mode == "ask" else "ask"
        elif field_name == "quality":
            cycle = {1080: 720, 720: 480, 480: 1080}
            SETTINGS.default_quality = cycle.get(SETTINGS.default_quality, 1080)
        elif field_name == "compress":
            SETTINGS.auto_compress = not SETTINGS.auto_compress
        elif field_name == "caption":
            SETTINGS.send_caption = not SETTINGS.send_caption
        elif field_name == "logs":
            SETTINGS.show_live_logs = not SETTINGS.show_live_logs
        SETTINGS.save()
        await callback.answer("Saved")
        await safe_edit_message(msg, build_settings_text(), build_settings_kb())
        return

    if data.startswith("abort:"):
        job_id = data.split(":", 1)[1]
        state = ACTIVE_JOBS.get(job_id)
        if state:
            state.request_cancel()
            await callback.answer("Stopping job...")
        else:
            await callback.answer("Job already finished.")
        return

    if data.startswith("retry_in:"):
        token = data.split(":", 1)[1]
        pending = PENDING_LINKS.get(token)
        if not pending:
            await callback.answer("Link expired. Paste it again.", show_alert=True)
            return
        await callback.answer("Retrying inspect...")
        try:
            await msg.delete()
        except Exception:
            pass
        spawn_task(run_inspect_flow(bot=bot, chat_id=msg.chat.id, url=pending.url))
        return

    if data.startswith("dl:"):
        parts = data.split(":")
        if len(parts) != 3:
            await callback.answer("Invalid action.")
            return
        _, token, action = parts
        pending = PENDING_LINKS.get(token)
        if not pending:
            await callback.answer("Session expired. Paste the link again.", show_alert=True)
            return

        if action == "cancel":
            await callback.answer("Cancelled")
            try:
                await msg.delete()
            except Exception:
                pass
            return

        if action == "info":
            await callback.answer()
            m = pending.meta
            views = m.get("view_count")
            views_txt = f"{views:,}" if isinstance(views, int) else "N/A"
            info_txt = (
                f"<b>\U0001f50d Media Details</b>\n"
                f"{DIVIDER}\n"
                f"<b>Title:</b> {html.escape(str(m.get('title', '')))}\n"
                f"<b>Creator:</b> {html.escape(str(m.get('uploader', 'Unknown')))}\n"
                f"<b>Duration:</b> {format_duration(m.get('duration'))}\n"
                f"<b>Dimensions:</b> {m.get('width', 0)}x{m.get('height', 0)}\n"
                f"<b>Views:</b> {views_txt}\n"
                f"<b>Streams Found:</b> {m.get('format_count', 0)}\n"
                f"<b>Strategy:</b> <code>{html.escape(str(m.get('strategy', 'auto')))}</code>"
            )
            back_kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="\u2b05\ufe0f Back to Options", callback_data=f"dl:{token}:back")]
                ]
            )
            await safe_edit_message(msg, info_txt, back_kb)
            return

        if action == "back":
            await callback.answer()
            card_text, card_kb = build_options_card(token, pending.meta)
            await safe_edit_message(msg, card_text, card_kb)
            return

        if action == "thumb":
            thumb_url = str(pending.meta.get("thumbnail") or "").strip()
            if not thumb_url:
                await callback.answer("No thumbnail available.", show_alert=True)
                return
            await callback.answer("Sending thumbnail...")
            try:
                await bot.send_photo(
                    chat_id=msg.chat.id,
                    photo=thumb_url,
                    caption=html.escape(str(pending.meta.get("title", "Thumbnail"))[:200]),
                )
            except Exception as exc:
                await bot.send_message(
                    chat_id=msg.chat.id,
                    text=f"Could not fetch thumbnail: <code>{html.escape(str(exc)[:150])}</code>",
                )
            return

        if action in ("1080", "720", "480", "best", "mp3"):
            await callback.answer(f"Starting {action.upper()}...")
            preferred = str(pending.meta.get("strategy") or "") or None
            spawn_task(
                run_download_flow(
                    bot=bot,
                    chat_id=msg.chat.id,
                    url=pending.url,
                    action=action,
                    status_msg=msg,
                    token=token,
                    preferred_strategy=preferred,
                )
            )
            return

    await callback.answer()


# --- HTTP Health & Webhook Server ---
async def handle_health(_request: web.Request) -> web.Response:
    return web.json_response(
        {
            "status": "ok",
            "version": "v4",
            "active_jobs": len(ACTIVE_JOBS),
            "yt_dlp": yt_dlp.version.__version__,
            "deno": bool(shutil.which("deno")),
            "ffmpeg": bool(shutil.which("ffmpeg")),
            "uptime_sec": int(time.monotonic() - START_TIME),
        }
    )


async def configure_bot_ui(bot: Bot) -> None:
    await bot.set_my_commands(
        [
            BotCommand(command="start", description="Open main dashboard"),
            BotCommand(command="settings", description="Configure quality & mode"),
            BotCommand(command="status", description="Server & engine diagnostics"),
            BotCommand(command="history", description="Recent downloads"),
            BotCommand(command="cookies", description="Manage cookies.txt"),
            BotCommand(command="mp3", description="Direct MP3 download (/mp3 url)"),
            BotCommand(command="cancel", description="Abort all active jobs"),
        ]
    )
    await bot.set_chat_menu_button(menu_button=MenuButtonCommands())


async def main() -> None:
    if not BOT_TOKEN or OWNER_ID == 0:
        raise ValueError("Set BOT_TOKEN and OWNER_ID environment variables first.")

    init_cookies_from_env()

    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )

    app = web.Application()
    app.router.add_get("/", handle_health)
    app.router.add_get("/health", handle_health)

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
    logging.info("HTTP server listening on port %s", PORT)

    await configure_bot_ui(bot)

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
        for state in list(ACTIVE_JOBS.values()):
            state.request_cancel()
        await runner.cleanup()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
