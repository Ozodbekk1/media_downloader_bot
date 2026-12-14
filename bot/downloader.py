import asyncio
import hashlib
import logging
import re
import shutil
import subprocess
import sys
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import yt_dlp
from yt_dlp.utils import DownloadError as YtdlpError
from yt_dlp.utils import download_range_func

from . import config

log = logging.getLogger(__name__)

URL_RE = re.compile(r"https?://[^\s<>]+", re.I)

PLATFORMS = {
    "youtube": ("youtube.com", "youtu.be"),
    "instagram": ("instagram.com",),
    "snapchat": ("snapchat.com",),
    "tiktok": ("tiktok.com",),
    "twitter": ("twitter.com", "x.com"),
    "facebook": ("facebook.com", "fb.watch", "fb.com"),
    "pinterest": ("pinterest.com", "pin.it"),
    "reddit": ("reddit.com", "redd.it"),
}
# Usually one quality only: skip the picker and send the best one.
AUTO_PLATFORMS = {"instagram", "tiktok", "snapchat", "twitter", "pinterest", "reddit"}

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp"}
STREAM_EXT = {".mp4", ".mov", ".m4v"}
AUDIO_EXT = {".mp3", ".m4a", ".ogg", ".opus", ".wav", ".flac"}
SKIP_EXT = {".part", ".json", ".txt", ".ytdl", ".temp", ".vtt", ".srt"}
TRACKING = ("utm_", "igsh", "igshid", "si", "feature", "fbclid", "ref")


class DownloadError(Exception):
    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}")
        self.code, self.detail = code, detail


@dataclass
class Media:
    path: Path
    kind: str  # photo | video | audio | document
    title: str = ""


@dataclass
class Probe:
    title: str
    duration: int | None
    heights: list[int]
    uploader: str


def detect_platform(url: str) -> str:
    host = urlparse(url).netloc.lower().removeprefix("www.")
    for name, domains in PLATFORMS.items():
        if any(host == d or host.endswith("." + d) for d in domains):
            return name
    return "other"


def normalize_url(url: str) -> str:
    p = urlparse(url.strip().rstrip(".,)"))
    q = [(k, v) for k, v in parse_qsl(p.query) if not k.startswith(TRACKING)]
    return urlunparse((p.scheme, p.netloc.lower(), p.path.rstrip("/"), "", urlencode(q), ""))


def token_for(url: str) -> str:
    return hashlib.sha1(normalize_url(url).encode()).hexdigest()[:12]


def classify(msg: str) -> str:
    m = msg.lower()
    if any(s in m for s in ("not a bot", "429", "too many requests", "rate-limit", "rate limit")):
        return "blocked"
    if re.search(r"age[- ]restrict|confirm your age|verify your age|inappropriate for some", m):
        return "age"
    if any(s in m for s in (
        "private", "login", "log in", "sign in", "cookies", "authentication",
        "empty media response", "login_required", "checkpoint", "redirected to login",
    )):
        return "private"
    if any(s in m for s in ("not available in your country", "geo", "in your country")):
        return "geo"
    if "unsupported url" in m:
        return "unsupported"
    if any(s in m for s in ("unavailable", "removed", "does not exist", "not found", "404", "deleted")):
        return "unavailable"
    return "failed"


def _cookie_file(platform: str) -> Path | None:
    for name in (f"{platform}.txt", "cookies.txt"):
        p = config.COOKIES_DIR / name
        if p.exists():
            return p
    return None


def _base_opts(url: str) -> dict:
    platform = detect_platform(url)
    o = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": platform != "instagram",
        "playlist_items": "1-10",
        "socket_timeout": 30,
        "retries": 3,
        "restrictfilenames": True,
        "format_sort": ["res", "ext:mp4:m4a"],
    }
    if platform == "youtube" and config.POT_URL:
        o["extractor_args"] = {
            "youtubepot-bgutilhttp": {"base_url": [config.POT_URL]},
        }
    cookie = _cookie_file(platform)
    if cookie:
        o["cookiefile"] = str(cookie)
    if config.PROXY:
        o["proxy"] = config.PROXY
    return o


def _run_ytdlp(url: str, opts: dict, *, download: bool) -> dict | None:
    """Run yt-dlp and retry YouTube bot-checks once with alternative clients."""
    def _exec(o: dict) -> dict | None:
        try:
            with yt_dlp.YoutubeDL(o) as y:
                return y.extract_info(url, download=download)
        except YtdlpError as e:
            raise DownloadError(classify(str(e)), str(e)) from e
        except Exception as e:
            raise DownloadError("failed", str(e)) from e

    try:
        return _exec(opts)
    except DownloadError as e:
        if e.code != "blocked" or detect_platform(url) != "youtube":
            raise
        log.info("YouTube blocked default client, retrying with tv/android_vr")
        retry_opts = dict(opts)
        ext_args = dict(opts.get("extractor_args") or {})
        ext_args["youtube"] = {"player_client": ["tv", "android_vr"]}
        retry_opts["extractor_args"] = ext_args
        return _exec(retry_opts)


def _probe_sync(url: str) -> Probe:
    opts = _base_opts(url)
    opts.update(skip_download=True, noplaylist=True)
    info = _run_ytdlp(url, opts, download=False) or {}
    if info.get("_type") == "playlist":
        entries = [e for e in info.get("entries") or [] if e]
        info = entries[0] if entries else info
    heights = sorted({
        min(f["height"], f.get("width") or f["height"]) for f in info.get("formats") or []
        if f.get("height") and f.get("vcodec") not in (None, "none")
    })
    return Probe(
        title=info.get("title") or "",
        duration=int(info["duration"]) if info.get("duration") else None,
        heights=heights,
        uploader=info.get("uploader") or "",
    )


async def probe(url: str) -> Probe:
    return await asyncio.to_thread(_probe_sync, url)


def _ytdlp_download(url: str, quality: str, workdir: Path) -> tuple[list[Path], str]:
    opts = _base_opts(url)
    opts["outtmpl"] = str(workdir / "%(autonumber)02d_%(id)s.%(ext)s")
    opts["max_filesize"] = config.MAX_FILE_MB * 1024 * 1024
    if quality == "mp3":
        opts.update(
            format="ba/b",
            postprocessors=[{"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}],
        )
    else:
        sort = ["res", "ext:mp4:m4a"] if quality == "best" else [f"res:{int(quality)}", "ext:mp4:m4a"]
        opts.update(format="bv*+ba/b", format_sort=sort, merge_output_format="mp4")
    info = _run_ytdlp(url, opts, download=True)
    files = _collect(workdir)
    if not files:
        raise DownloadError("too_large", "no output (max_filesize?)")
    return files, (info or {}).get("title") or ""


def download_for_recognition(url: str, workdir: Path) -> Path:
    """Fetch (only a ~50s middle slice for long videos) audio for song recognition."""
    dur = _probe_sync(url).duration
    opts = _base_opts(url)
    opts.update(
        format="ba/b", outtmpl=str(workdir / "rec.%(ext)s"), noplaylist=True,
        playlist_items="1", max_filesize=300 * 1024 * 1024,
    )

    def run(o):
        try:
            with yt_dlp.YoutubeDL(o) as y:
                y.download([url])
        except YtdlpError as e:
            raise DownloadError(classify(str(e)), str(e)) from e

    done = False
    if dur and dur > 150:
        mid = max(0, min(int(dur * 0.4), dur - 60))
        try:
            run(dict(opts, download_ranges=download_range_func(None, [(mid, mid + 50)]),
                     force_keyframes_at_cuts=False))
            done = bool(_collect(workdir))
        except Exception as e:
            log.info("ranged audio download failed: %s", e)
        if not done:
            for p in _collect(workdir):
                p.unlink(missing_ok=True)
            if dur > 1800:
                raise DownloadError("failed", "ranged download failed on long video")
    if not done:
        run(opts)
    files = _collect(workdir)
    if not files:
        raise DownloadError("failed", "no audio")
    return files[0]


def _gallery_download(url: str, workdir: Path) -> list[Path]:
    cmd = [sys.executable, "-m", "gallery_dl", "-d", str(workdir), "--range", "1-10"]
    cookie = _cookie_file(detect_platform(url))
    if cookie:
        cmd += ["--cookies", str(cookie)]
    if config.PROXY:
        cmd += ["--proxy", config.PROXY]
    cmd.append(url)
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=240)
    except subprocess.TimeoutExpired as e:
        raise DownloadError("failed", "gallery-dl timeout") from e
    files = _collect(workdir)
    if not files:
        raise DownloadError(classify(r.stderr or ""), (r.stderr or "")[-300:])
    return files


def _collect(workdir: Path) -> list[Path]:
    return sorted(
        p for p in workdir.rglob("*")
        if p.is_file() and p.suffix.lower() not in SKIP_EXT and not p.name.startswith(".")
    )


def kind_of(path: Path) -> str:
    ext, size = path.suffix.lower(), path.stat().st_size
    if ext in IMAGE_EXT:
        return "photo" if size <= 10 * 1024 * 1024 else "document"
    if ext in STREAM_EXT:
        return "video"
    if ext in AUDIO_EXT:
        return "audio"
    return "document"


def _to_media(files: list[Path], title: str) -> list[Media]:
    limit = config.MAX_FILE_MB * 1024 * 1024
    ok = [p for p in files if p.stat().st_size <= limit]
    if not ok:
        raise DownloadError("too_large", "all files exceed limit")
    return [Media(p, kind_of(p), title) for p in ok]


async def _fetch(url: str, quality: str, workdir: Path) -> list[Media]:
    title = ""
    try:
        files, title = await asyncio.to_thread(_ytdlp_download, url, quality, workdir)
    except DownloadError as first:
        if first.code == "too_large":
            raise
        log.info("yt-dlp failed (%s), trying gallery-dl", first.code)
        for p in workdir.iterdir():
            shutil.rmtree(p, ignore_errors=True) if p.is_dir() else p.unlink(missing_ok=True)
        try:
            files = await asyncio.to_thread(_gallery_download, url, workdir)
        except DownloadError as second:
            log.info("gallery-dl failed (%s): %s", second.code, second.detail[:200])
            if first.code == "failed" and second.code != "failed":
                raise second
            raise first
    return _to_media(files, title)


@asynccontextmanager
async def job(url: str, quality: str):
    workdir = config.TMP_DIR / uuid.uuid4().hex
    workdir.mkdir(parents=True, exist_ok=True)
    try:
        yield await _fetch(url, quality, workdir)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)