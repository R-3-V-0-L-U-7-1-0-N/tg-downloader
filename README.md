# Private Telegram Media Downloader v3 (Chat-Native + Live Telemetry)

Private Telegram bot locked to `OWNER_ID=6020946229`.

## Features
- Chat-native workflow: paste any link directly in Telegram and choose quality/format via inline buttons.
- Live real-time progress dashboard: stage checklist, progress bar, downloaded/total MB, speed, ETA, elapsed time, and background `yt-dlp` / `FFmpeg` log stream.
- Non-blocking background execution (prevents Render webhook timeouts and hangs) with hard timeouts and live `Abort Job` button.
- IPv4 enforcement (`0.0.0.0`) to prevent cloud IPv6 hangs on YouTube/TikTok/Instagram.
- Built-in `/settings`, `/status`, `/history`, `/cookies` (upload `cookies.txt` directly in chat), `/mp3`, and `/cancel`.
