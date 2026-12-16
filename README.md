# Private Telegram Media Downloader (Bot + Mini App)

Private Telegram Bot and Mini App built with `aiogram`, `aiohttp`, `yt-dlp`, and `FFmpeg` to download Shorts/Reels/Videos/Audio from YouTube, TikTok, Instagram, Facebook, and X.

## Features
- Locked exclusively to `OWNER_ID` (silent ignore for all other users).
- Telegram Mini App UI secured with `HMAC-SHA256` verification of Telegram `initData`.
- Direct chat link download and `/mp3 <url>` audio extraction.
- Automatic FFmpeg compression when a video exceeds Telegram's 50MB Bot API limit.
- Optional `cookies.txt` or `COOKIES_B64` support for login-restricted links.
- Dual mode: local polling (`USE_WEBHOOK=0`) or Render/Docker webhook (`USE_WEBHOOK=1`).

## Local Setup (Windows PowerShell)
1. Install FFmpeg:
   ```powershell
   winget install Gyan.FFmpeg
   ```
2. Install Python dependencies:
   ```powershell
   pip install -r requirements.txt
   ```
3. Copy `.env.example` to `.env` and fill in `BOT_TOKEN` and `OWNER_ID` (keep `USE_WEBHOOK=0`).
4. Run the bot:
   ```powershell
   python bot.py
   ```

## Deploy to Render (24/7 + Mini App HTTPS)
1. Push this folder to a private GitHub repository.
2. Create a new **Web Service** on Render and select **Docker** runtime.
3. Add the following Environment Variables:
   - `BOT_TOKEN`: Bot token from `@BotFather`
   - `OWNER_ID`: Your numeric Telegram ID from `@userinfobot`
   - `PUBLIC_URL`: Your Render URL (e.g. `https://your-service.onrender.com`)
   - `USE_WEBHOOK`: `1`
   - `WEBHOOK_SECRET`: Any long random alphanumeric string
4. After deployment finishes, send `/start` to your bot in Telegram. The **Downloader** Mini App button will appear automatically.
