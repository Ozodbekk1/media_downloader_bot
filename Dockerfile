FROM python:3.12-slim
# Static ffmpeg/ffprobe avoids slow apt-get downloads and 400+ MB of X11/audio deps
COPY --from=mwader/static-ffmpeg:7.1 /ffmpeg /ffprobe /usr/local/bin/
# JS runtime that yt-dlp uses for YouTube
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY bot ./bot
CMD ["sh", "-c", "pip install -U -q 'yt-dlp[default,curl-cffi]' bgutil-ytdlp-pot-provider gallery-dl shazamio || true; exec python -m bot.main"]
