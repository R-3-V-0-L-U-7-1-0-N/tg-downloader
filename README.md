# Private Telegram Media Downloader (Bot + Mini App)

Private Telegram Bot + Mini App locked to your Telegram account (`OWNER_ID=6020946229`).

## Deploy on Render (Method A)
1. Push all files inside `tg-downloader` to a private GitHub repository.
2. In Render, create a new **Web Service** -> select your repo -> **Runtime: Docker** -> **Free**.
3. Set Environment Variables:
   - `BOT_TOKEN` = your token from `@BotFather`
   - `OWNER_ID` = `6020946229`
   - `USE_WEBHOOK` = `1`
   - `WEBHOOK_SECRET` = `RevBot2026SecretKey`
   *(No need to manually set `PUBLIC_URL`; `bot.py` automatically reads `RENDER_EXTERNAL_URL`.)*
4. Click **Deploy Web Service**, then send `/start` to your bot in Telegram.
