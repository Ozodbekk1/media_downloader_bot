# Media Downloader Telegram Bot

yt-dlp (+ gallery-dl fallback) wrapped in aiogram 3. Send a link, get the video/photo/audio.

## Features
- YouTube, Instagram (reels, posts, carousels), TikTok, Snapchat, X, Facebook, Pinterest, Reddit, 1000+ more
- Quality picker (360/480/720/1080/Best) + MP3
- Instagram/TikTok/etc. send the best quality automatically (no picker)
- Image sets/carousels sent as albums
- Cache by URL+quality using Telegram file_id (repeat requests are instant)
- Local Bot API server: uploads up to 2 GB (limit set to 1900 MB)
- Concurrency limit, per-user rate limit, one active job per user
- uz / ru / en interface, per-user language
- Clear error messages (private, age-restricted, removed, geo, too large, blocked)
- /stats and /broadcast for admins
- Under every sent video: **🎵 Extract MP3** and **🔍 Find music** buttons (MP3 messages get Find music)
- Find music: grabs ~50s of audio (middle slice for long videos), cuts 3 x 15s clips, recognizes via Shazam (shazamio, no key); optional AudD fallback via `AUDD_TOKEN`. Result shows title/artist/cover + Shazam, YouTube, YT Music, Spotify buttons. Matches are cached.
- Buttons keep working after restarts (links stored in SQLite)
- yt-dlp auto-update + restart when idle

## Deploy
1. `cp .env.example .env` and fill BOT_TOKEN, ADMIN_IDS, TELEGRAM_API_ID/HASH (https://my.telegram.org).
2. **Once**, move the bot off the cloud API (required for the local server):
   `curl https://api.telegram.org/bot<TOKEN>/logOut`
3. `docker compose up -d --build`
4. Logs: `docker compose logs -f bot`

No Docker: `pip install -r requirements.txt`, install ffmpeg, leave LOCAL_API_URL unset (50 MB limit), `python -m bot.main`.

## Cookies (important for Instagram / Snapchat / YouTube on servers)
Export Netscape-format cookies from a logged-in browser (extension "Get cookies.txt LOCALLY") into `cookies/`:
`instagram.txt`, `youtube.txt`, `snapchat.txt`, or a generic `cookies.txt`. Use a throwaway account, not your main one.
If platforms still block your server IP, set `PROXY=http://user:pass@host:port` (residential proxies work best).

## Notes
- Only download content people have the right to access. Don't use this to bypass private accounts.
- Platforms change constantly; the daily yt-dlp update is what keeps this working.
