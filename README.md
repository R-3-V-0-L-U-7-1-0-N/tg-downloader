# Private Telegram Media Downloader v4

Chat-native Telegram downloader locked to `OWNER_ID=6020946229`.

## What Changed in v4
- Removed hardcoded desktop User-Agent override that broke YouTube/TikTok mobile clients.
- Added automatic multi-strategy fallback engine (`android_vr` -> `tv/mweb` -> `default EJS` -> `web_embedded` for YouTube, plus `curl_cffi` Chrome TLS impersonation for TikTok/Instagram/X/Facebook).
- Replaced old Debian `nodejs` with official **Deno** binary in `Dockerfile` for `yt-dlp-ejs` YouTube signature solving.
- Added optional `PROXY_URL` environment variable support.
- Live fallback telemetry shown directly inside the Telegram status message.
