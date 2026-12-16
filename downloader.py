import re
import shutil
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yt_dlp

from config import COOKIES_FILE, DOWNLOAD_DIR, MAX_TG_UPLOAD_BYTES, PROXY_URL

URL_PATTERN = re.compile(
    r"(https?://(?:[\w-]+\.)?"
    r"(?:youtube\.com|youtu\.be|tiktok\.com|instagram\.com|facebook\.com|fb\.watch|fb\.com|"
    r"x\.com|twitter\.com|threads\.net|threads\.com|reddit\.com|redd\.it|"
    r"vimeo\.com|pinterest\.com|pin\.it|dailymotion\.com|twitch\.tv|snapchat\.com)/\S+)",
    re.IGNORECASE,
)

ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*m")


class JobCancelledError(Exception):
    """Raised when the user aborts an active job."""


def clean_text(text: str) -> str:
    return ANSI_ESCAPE_RE.sub("", text or "").strip()


def extract_supported_url(text: str) -> str | None:
    match = URL_PATTERN.search(text or "")
    if not match:
        return None
    return match.group(1).rstrip(".,)>]\"'")


def detect_platform(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    mapping = [
        ("youtube", "YouTube"),
        ("youtu.be", "YouTube"),
        ("tiktok", "TikTok"),
        ("instagram", "Instagram"),
        ("facebook", "Facebook"),
        ("fb.watch", "Facebook"),
        ("fb.com", "Facebook"),
        ("x.com", "X / Twitter"),
        ("twitter", "X / Twitter"),
        ("threads", "Threads"),
        ("reddit", "Reddit"),
        ("redd.it", "Reddit"),
        ("vimeo", "Vimeo"),
        ("pinterest", "Pinterest"),
        ("pin.it", "Pinterest"),
        ("twitch", "Twitch"),
        ("snapchat", "Snapchat"),
        ("dailymotion", "Dailymotion"),
    ]
    for needle, label in mapping:
        if needle in host:
            return label
    return host or "Web"


def format_bytes(num_bytes: float | int | None) -> str:
    if not num_bytes or num_bytes <= 0:
        return "?"
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024.0 or unit == "GB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024.0
    return f"{size:.1f} GB"


def format_duration(seconds: int | float | None) -> str:
    if not seconds or seconds <= 0:
        return "00:00"
    total = int(seconds)
    mins, secs = divmod(total, 60)
    hrs, mins = divmod(mins, 60)
    if hrs > 0:
        return f"{hrs:02d}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def build_progress_bar(percent: float, width: int = 14) -> str:
    clamped = max(0.0, min(100.0, percent))
    filled = int(round((clamped / 100.0) * width))
    return "[" + ("\u2588" * filled) + ("\u2591" * (width - filled)) + "]"


def diagnose_error(err_text: str) -> tuple[str, str]:
    """Return (short_cause, actionable_tip) for common yt-dlp / platform failures."""
    low = clean_text(err_text).lower()
    if "sign in to confirm" in low or "not a bot" in low:
        return (
            "YouTube blocked this cloud IP across all client fallbacks.",
            "Upload cookies.txt in chat (/cookies) or set PROXY_URL in Render.",
        )
    if "login required" in low or ("instagram" in low and "rate-limit" in low):
        return (
            "Platform requires a logged-in session.",
            "Send cookies.txt directly in chat (/cookies) to unlock immediately.",
        )
    if "private video" in low or "unavailable" in low or "removed" in low:
        return (
            "Media is private, deleted, or region-restricted.",
            "Confirm the link is public or provide cookies.txt via /cookies.",
        )
    if "timed out" in low or "timeout" in low:
        return (
            "Connection timed out while contacting the platform.",
            "Tap Retry; if it repeats, the platform is throttling this server IP.",
        )
    if "ffmpeg" in low:
        return (
            "FFmpeg failed during merge or compression.",
            "Check /status to verify FFmpeg availability.",
        )
    if "requested format is not available" in low:
        return (
            "Selected resolution is not offered by the platform.",
            "Tap Best Auto to let the engine pick the highest available stream.",
        )
    return (
        "All fallback strategies failed for this link.",
        "Check the error details below and try /cookies if it is a login/bot block.",
    )


@dataclass
class JobState:
    job_id: str
    url: str
    platform: str
    action_label: str
    stage: str = "inspect"
    percent: float = 0.0
    downloaded_bytes: int = 0
    total_bytes: int = 0
    speed_bps: float = 0.0
    eta_sec: int | None = None
    detail: str = "Initializing..."
    started_at: float = field(default_factory=time.monotonic)
    logs: deque[str] = field(default_factory=lambda: deque(maxlen=8))
    cancel_event: threading.Event = field(default_factory=threading.Event)
    lock: threading.Lock = field(default_factory=threading.Lock)
    active_process: subprocess.Popen[str] | None = None

    def add_log(self, msg: str) -> None:
        cleaned = clean_text(msg)
        if not cleaned:
            return
        if len(cleaned) > 95:
            cleaned = cleaned[:92] + "..."
        with self.lock:
            if not self.logs or self.logs[-1] != cleaned:
                self.logs.append(cleaned)

    def update(self, **kwargs: Any) -> None:
        with self.lock:
            for key, value in kwargs.items():
                setattr(self, key, value)

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return {
                "job_id": self.job_id,
                "platform": self.platform,
                "action_label": self.action_label,
                "stage": self.stage,
                "percent": self.percent,
                "downloaded_bytes": self.downloaded_bytes,
                "total_bytes": self.total_bytes,
                "speed_bps": self.speed_bps,
                "eta_sec": self.eta_sec,
                "detail": self.detail,
                "elapsed": int(time.monotonic() - self.started_at),
                "logs": list(self.logs),
                "cancelled": self.cancel_event.is_set(),
            }

    def request_cancel(self) -> None:
        self.cancel_event.set()
        proc = self.active_process
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass


class YtdlpLogBridge:
    """Captures yt-dlp internal activity into JobState logs for live telemetry."""

    def __init__(self, state: JobState) -> None:
        self.state = state

    def debug(self, msg: str) -> None:
        text = clean_text(msg)
        if not text:
            return
        if text.startswith("[download]") and "%" in text:
            return
        if any(
            text.startswith(prefix)
            for prefix in (
                "[youtube]",
                "[tiktok]",
                "[instagram]",
                "[facebook]",
                "[twitter]",
                "[info]",
                "[Merger]",
                "[ExtractAudio]",
                "[Fixup",
                "[download] Destination:",
            )
        ):
            self.state.add_log(text)

    def info(self, msg: str) -> None:
        self.state.add_log(msg)

    def warning(self, msg: str) -> None:
        text = clean_text(msg)
        if "ignoring" in text.lower() and "cookie" in text.lower():
            return
        self.state.add_log(f"[warn] {text}")

    def error(self, msg: str) -> None:
        self.state.add_log(f"[err] {msg}")


def _available_js_runtimes() -> dict[str, dict[str, Any]]:
    runtimes: dict[str, dict[str, Any]] = {}
    if shutil.which("deno"):
        runtimes["deno"] = {}
    if shutil.which("node"):
        runtimes["node"] = {}
    return runtimes


def _build_strategies(platform_name: str) -> list[tuple[str, dict[str, Any]]]:
    """Return ordered fallback strategies tailored to the target platform."""
    has_cookies = COOKIES_FILE.exists() and COOKIES_FILE.stat().st_size > 0
    strategies: list[tuple[str, dict[str, Any]]] = []

    if platform_name == "YouTube":
        if has_cookies:
            strategies.append((
                "yt-cookies-default",
                {"cookiefile": str(COOKIES_FILE)},
            ))
            strategies.append((
                "yt-cookies-tv-mweb",
                {
                    "cookiefile": str(COOKIES_FILE),
                    "extractor_args": {"youtube": {"player_client": ["tv", "mweb", "web"]}},
                },
            ))
            # Fallback without cookies in case uploaded cookies expired
            strategies.append((
                "yt-android_vr",
                {"extractor_args": {"youtube": {"player_client": ["android_vr", "ios"]}}},
            ))
        else:
            # On cloud IPs without cookies, mobile/VR clients bypass bot-check far more often
            strategies.append((
                "yt-android_vr",
                {"extractor_args": {"youtube": {"player_client": ["android_vr", "ios"]}}},
            ))
            strategies.append((
                "yt-tv-mweb",
                {"extractor_args": {"youtube": {"player_client": ["tv", "mweb"]}}},
            ))
            strategies.append((
                "yt-default-ejs",
                {},
            ))
            strategies.append((
                "yt-web-embedded",
                {"extractor_args": {"youtube": {"player_client": ["web_embedded", "web_safari"]}}},
            ))
    else:
        base_extra: dict[str, Any] = {}
        if has_cookies:
            base_extra["cookiefile"] = str(COOKIES_FILE)

        strategies.append(("native", dict(base_extra)))

        # TLS impersonation via curl_cffi helps with TikTok, Instagram, X, Facebook
        imp_extra = dict(base_extra)
        try:
            from yt_dlp.networking.impersonate import ImpersonateTarget
            imp_extra["impersonate"] = ImpersonateTarget("chrome")
            strategies.append(("chrome-impersonate", imp_extra))
        except Exception:
            pass

        ipv4_extra = dict(base_extra)
        ipv4_extra["source_address"] = "0.0.0.0"
        strategies.append(("ipv4-fallback", ipv4_extra))

    return strategies


def _base_ydl_opts(state: JobState, extra: dict[str, Any]) -> dict[str, Any]:
    opts: dict[str, Any] = {
        "noplaylist": True,
        "quiet": True,
        "no_warnings": False,
        "logger": YtdlpLogBridge(state),
        "socket_timeout": 15,
        "retries": 2,
        "fragment_retries": 2,
        "concurrent_fragment_downloads": 4,
        "geo_bypass": True,
    }
    js_rt = _available_js_runtimes()
    if js_rt:
        opts["js_runtimes"] = js_rt
    if PROXY_URL:
        opts["proxy"] = PROXY_URL
    opts.update(extra)
    return opts


def _estimate_quality_sizes(info: dict[str, Any]) -> dict[int, int]:
    """Estimate file size in bytes for 1080p, 720p, and 480p from yt-dlp formats."""
    formats = info.get("formats") or []
    duration = float(info.get("duration") or 0)
    best_audio = 0
    for fmt in formats:
        if fmt.get("vcodec") == "none" and fmt.get("acodec") != "none":
            sz = fmt.get("filesize") or fmt.get("filesize_approx") or 0
            if not sz and fmt.get("abr") and duration:
                sz = int((float(fmt["abr"]) * 1000 / 8) * duration)
            if sz > best_audio:
                best_audio = int(sz)

    estimates: dict[int, int] = {}
    for cap in (1080, 720, 480):
        best_size = 0
        for fmt in formats:
            height = fmt.get("height") or 0
            if not height or height > cap:
                continue
            if fmt.get("vcodec") == "none":
                continue
            sz = fmt.get("filesize") or fmt.get("filesize_approx") or 0
            if not sz and fmt.get("tbr") and duration:
                sz = int((float(fmt["tbr"]) * 1000 / 8) * duration)
            elif not sz and fmt.get("vbr") and duration:
                sz = int((float(fmt["vbr"]) * 1000 / 8) * duration)
            if not sz:
                continue
            has_audio = fmt.get("acodec") not in (None, "none")
            total = int(sz) if has_audio else int(sz) + best_audio
            if total > best_size:
                best_size = total
        if best_size > 0:
            estimates[cap] = best_size
    return estimates


def inspect_media_sync(url: str, state: JobState) -> dict[str, Any]:
    """Inspect URL metadata using multi-strategy automatic fallback."""
    strategies = _build_strategies(state.platform)
    last_error: Exception | None = None
    info: Any = None
    winning_strategy = ""

    for idx, (strat_name, extra_opts) in enumerate(strategies, start=1):
        if state.cancel_event.is_set():
            raise JobCancelledError("Cancelled by user.")

        state.update(
            stage="inspect",
            detail=f"Trying strategy {idx}/{len(strategies)}: {strat_name}",
        )
        state.add_log(f"[engine] Inspect {idx}/{len(strategies)}: {strat_name}")

        opts = _base_ydl_opts(state, extra_opts)
        opts["skip_download"] = True

        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
            if isinstance(info, dict):
                winning_strategy = strat_name
                state.add_log(f"[engine] Success via {strat_name}")
                break
        except JobCancelledError:
            raise
        except Exception as exc:
            last_error = exc
            short_err = clean_text(str(exc)).splitlines()[0][:80]
            state.add_log(f"[engine] {strat_name} failed: {short_err}")
            continue

    if not isinstance(info, dict):
        if last_error is not None:
            raise last_error
        raise RuntimeError("Could not extract metadata from URL.")

    if info.get("_type") == "playlist" and info.get("entries"):
        first = next((e for e in info["entries"] if e), None)
        if isinstance(first, dict):
            info = first

    formats = info.get("formats") or []
    heights = sorted(
        {
            int(f["height"])
            for f in formats
            if f.get("height") and f.get("vcodec") != "none"
        },
        reverse=True,
    )
    max_height = heights[0] if heights else int(info.get("height") or 0)
    estimates = _estimate_quality_sizes(info)

    return {
        "url": url,
        "webpage_url": info.get("webpage_url") or url,
        "platform": state.platform,
        "strategy": winning_strategy,
        "title": str(info.get("title") or "Untitled Media").strip(),
        "uploader": str(info.get("uploader") or info.get("channel") or "Unknown").strip(),
        "duration": int(info.get("duration") or 0),
        "width": int(info.get("width") or 0),
        "height": int(info.get("height") or 0),
        "max_height": max_height,
        "thumbnail": info.get("thumbnail") or "",
        "view_count": info.get("view_count"),
        "estimates": estimates,
        "format_count": len(formats),
    }


def compress_video_with_progress(
    input_path: Path,
    output_path: Path,
    duration: int,
    state: JobState,
) -> Path:
    """Compress video via FFmpeg while streaming live percentage progress."""
    if not shutil.which("ffmpeg"):
        raise RuntimeError("FFmpeg is not installed on this server.")

    safe_duration = max(duration or 60, 1)
    target_total_kbps = int((43 * 8192) / safe_duration)
    video_kbps = max(250, min(target_total_kbps - 128, 3500))

    state.update(
        stage="process",
        percent=0.0,
        detail=f"FFmpeg compressing to ~44MB ({video_kbps} kbps)...",
    )
    state.add_log(f"[ffmpeg] Compressing >49MB video @ {video_kbps}k")

    cmd = [
        "ffmpeg", "-y", "-i", str(input_path),
        "-vf", "scale='min(720,iw)':-2",
        "-c:v", "libx264", "-pix_fmt", "yuv420p",
        "-b:v", f"{video_kbps}k",
        "-maxrate", f"{video_kbps}k", "-bufsize", f"{video_kbps * 2}k",
        "-preset", "veryfast", "-threads", "2",
        "-c:a", "aac", "-b:a", "128k",
        "-movflags", "+faststart",
        "-progress", "pipe:1",
        "-nostats",
        str(output_path),
    ]

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    state.active_process = proc
    total_us = safe_duration * 1_000_000
    speed_str = ""

    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            if state.cancel_event.is_set():
                proc.terminate()
                raise JobCancelledError("Cancelled during FFmpeg compression.")
            line = line.strip()
            if line.startswith("speed="):
                speed_str = line.split("=", 1)[1].strip()
            elif line.startswith("out_time_us=") or line.startswith("out_time_ms="):
                raw_val = line.split("=", 1)[1].strip()
                if raw_val.isdigit():
                    us = int(raw_val)
                    pct = min(99.0, (us / total_us) * 100.0)
                    state.update(
                        percent=pct,
                        detail=f"FFmpeg compressing ({speed_str or 'working'})...",
                    )
        ret = proc.wait()
        if ret != 0:
            raise RuntimeError(f"FFmpeg exited with status code {ret}.")
        state.update(percent=100.0, detail="Compression finished.")
        state.add_log("[ffmpeg] Compression completed.")
        return output_path
    finally:
        state.active_process = None
        if proc.poll() is None:
            proc.kill()


def _cleanup_uid_files(uid: str) -> None:
    for p in DOWNLOAD_DIR.glob(f"{uid}*"):
        p.unlink(missing_ok=True)


def download_media_sync(
    url: str,
    uid: str,
    state: JobState,
    audio_only: bool = False,
    max_height: int = 1080,
    auto_compress: bool = True,
    preferred_strategy: str | None = None,
) -> dict[str, Any]:
    """Download media with multi-strategy fallback, live progress hooks, and cancel support."""
    output_template = str(DOWNLOAD_DIR / f"{uid}.%(ext)s")

    def progress_hook(data: dict[str, Any]) -> None:
        if state.cancel_event.is_set():
            raise JobCancelledError("Cancelled by user.")
        status = data.get("status")
        if status == "downloading":
            dl = int(data.get("downloaded_bytes") or 0)
            total = int(data.get("total_bytes") or data.get("total_bytes_estimate") or 0)
            speed = float(data.get("speed") or 0.0)
            eta = data.get("eta")
            pct = min(99.9, (dl / total) * 100.0) if total > 0 else 0.0
            state.update(
                stage="download",
                percent=pct,
                downloaded_bytes=dl,
                total_bytes=total,
                speed_bps=speed,
                eta_sec=int(eta) if isinstance(eta, (int, float)) else None,
                detail="Downloading stream...",
            )
        elif status == "finished":
            state.update(
                stage="process",
                percent=100.0,
                detail="Download complete. Finalizing container...",
            )
            state.add_log("[download] Stream finished.")

    def postprocessor_hook(data: dict[str, Any]) -> None:
        if state.cancel_event.is_set():
            raise JobCancelledError("Cancelled by user.")
        pp_name = data.get("postprocessor") or "FFmpeg"
        status = data.get("status")
        if status == "started":
            state.update(stage="process", detail=f"Running {pp_name}...")
            state.add_log(f"[pp] Started {pp_name}")
        elif status == "finished":
            state.add_log(f"[pp] Finished {pp_name}")

    strategies = _build_strategies(state.platform)
    if preferred_strategy:
        strategies.sort(key=lambda item: 0 if item[0] == preferred_strategy else 1)

    last_error: Exception | None = None
    info: Any = None

    for idx, (strat_name, extra_opts) in enumerate(strategies, start=1):
        if state.cancel_event.is_set():
            raise JobCancelledError("Cancelled by user.")

        _cleanup_uid_files(uid)
        state.update(
            stage="download",
            percent=0.0,
            downloaded_bytes=0,
            total_bytes=0,
            speed_bps=0.0,
            eta_sec=None,
            detail=f"Strategy {idx}/{len(strategies)}: {strat_name}",
        )
        state.add_log(f"[engine] Download {idx}/{len(strategies)}: {strat_name}")

        ydl_opts = _base_ydl_opts(state, extra_opts)
        ydl_opts.update({
            "outtmpl": output_template,
            "progress_hooks": [progress_hook],
            "postprocessor_hooks": [postprocessor_hook],
        })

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
            if max_height > 0:
                fmt_str = (
                    f"bestvideo[height<={max_height}][vcodec^=avc1][ext=mp4]+bestaudio[ext=m4a]/"
                    f"bestvideo[height<={max_height}][ext=mp4]+bestaudio[ext=m4a]/"
                    f"best[height<={max_height}][ext=mp4]/"
                    f"bestvideo[height<={max_height}]+bestaudio/"
                    f"best[height<={max_height}]/best"
                )
            else:
                fmt_str = (
                    "bestvideo[vcodec^=avc1][ext=mp4]+bestaudio[ext=m4a]/"
                    "bestvideo[ext=mp4]+bestaudio[ext=m4a]/"
                    "best[ext=mp4]/bestvideo+bestaudio/best"
                )
            ydl_opts.update({
                "format": fmt_str,
                "merge_output_format": "mp4",
            })

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=True)
            if isinstance(info, dict):
                break
        except JobCancelledError:
            raise
        except Exception as exc:
            last_error = exc
            short_err = clean_text(str(exc)).splitlines()[0][:80]
            state.add_log(f"[engine] {strat_name} failed: {short_err}")
            info = None
            continue

    if state.cancel_event.is_set():
        raise JobCancelledError("Cancelled by user.")

    if not isinstance(info, dict):
        if last_error is not None:
            raise last_error
        raise RuntimeError("Failed to download media.")

    ext = "mp3" if audio_only else "mp4"
    matches = [
        p for p in DOWNLOAD_DIR.glob(f"{uid}.*")
        if not p.name.endswith((".part", ".ytdl", ".temp"))
    ]
    file_path = next(
        (p for p in matches if p.suffix.lower() == f".{ext}"),
        matches[0] if matches else None,
    )

    if not file_path or not file_path.exists():
        raise FileNotFoundError("Output file was not created by yt-dlp.")

    duration = int(info.get("duration") or 0)
    size_bytes = file_path.stat().st_size

    if not audio_only and auto_compress and size_bytes > MAX_TG_UPLOAD_BYTES:
        compressed_path = DOWNLOAD_DIR / f"{uid}_compressed.mp4"
        file_path = compress_video_with_progress(
            file_path, compressed_path, duration, state
        )

    return {
        "path": file_path,
        "title": str(info.get("title") or "Media").strip()[:950],
        "uploader": str(info.get("uploader") or info.get("channel") or "").strip(),
        "duration": duration,
        "width": int(info.get("width") or 0) or None,
        "height": int(info.get("height") or 0) or None,
        "size_bytes": file_path.stat().st_size,
    }
