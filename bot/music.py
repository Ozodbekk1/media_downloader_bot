import asyncio
import json
import logging
import shutil
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path

import aiohttp

from . import config
from .downloader import download_for_recognition

log = logging.getLogger(__name__)
CLIP_SEC = 15
_shazam = None


@dataclass
class Song:
    title: str
    artist: str
    url: str | None = None
    cover: str | None = None

    def dumps(self) -> str:
        return json.dumps(asdict(self))

    @staticmethod
    def loads(s: str) -> "Song":
        return Song(**json.loads(s))


async def _run(*cmd: str) -> tuple[int, str]:
    p = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    out, _ = await p.communicate()
    return p.returncode, out.decode(errors="ignore")


async def _duration(path: Path) -> float:
    rc, out = await _run(
        "ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)
    )
    try:
        return float(out.strip())
    except ValueError:
        return 0.0


async def make_clips(src: Path, workdir: Path) -> list[Path]:
    """Up to 3 mono 44.1kHz wav clips taken from different parts of the audio."""
    dur = await _duration(src)
    if dur <= CLIP_SEC + 2:
        offsets = [0.0]
    else:
        offsets = [min(dur * f, dur - CLIP_SEC) for f in (0.15, 0.45, 0.75)]
    clips = []
    for i, off in enumerate(offsets):
        out = workdir / f"clip{i}.wav"
        rc, _ = await _run(
            "ffmpeg", "-y", "-ss", f"{off:.1f}", "-t", str(CLIP_SEC), "-i", str(src),
            "-vn", "-ac", "1", "-ar", "44100", str(out),
        )
        if rc == 0 and out.exists() and out.stat().st_size > 10_000:
            clips.append(out)
    return clips


async def _shazam_recognize(path: Path) -> Song | None:
    global _shazam
    from shazamio import Shazam

    if _shazam is None:
        _shazam = Shazam()
    out = await asyncio.wait_for(_shazam.recognize(str(path), proxy=config.PROXY), 45)
    track = (out or {}).get("track")
    if not track:
        return None
    return Song(
        title=track.get("title") or "",
        artist=track.get("subtitle") or "",
        url=track.get("url"),
        cover=(track.get("images") or {}).get("coverart"),
    )


async def _audd_recognize(path: Path) -> Song | None:
    if not config.AUDD_TOKEN:
        return None
    form = aiohttp.FormData()
    form.add_field("api_token", config.AUDD_TOKEN)
    form.add_field("file", path.read_bytes(), filename=path.name)
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as s:
        async with s.post("https://api.audd.io/", data=form, proxy=config.PROXY) as r:
            data = await r.json()
    res = data.get("result")
    if not res:
        return None
    return Song(title=res.get("title") or "", artist=res.get("artist") or "", url=res.get("song_link"))


async def identify(url: str) -> Song | None:
    workdir = config.TMP_DIR / uuid.uuid4().hex
    workdir.mkdir(parents=True, exist_ok=True)
    try:
        src = await asyncio.to_thread(download_for_recognition, url, workdir)
        for clip in await make_clips(src, workdir):
            for engine in (_shazam_recognize, _audd_recognize):
                try:
                    song = await engine(clip)
                except Exception as e:
                    log.warning("%s failed: %r", engine.__name__, e)
                    continue
                if song and song.title:
                    return song
        return None
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
