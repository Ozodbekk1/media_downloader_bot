import asyncio
import html
import json
import logging
import time
import uuid
from collections import defaultdict, deque
from urllib.parse import quote

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    CallbackQuery,
    ErrorEvent,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    InputMediaVideo,
    Message,
)

from . import config
from .db import db
from .downloader import (
    AUTO_PLATFORMS,
    URL_RE,
    DownloadError,
    detect_platform,
    job,
    normalize_url,
    probe,
    token_for,
)
from .i18n import LANGS, t
from .music import Song, identify

log = logging.getLogger(__name__)
router = Router()

SEM = asyncio.Semaphore(config.MAX_CONCURRENT)
BUSY: set[int] = set()
RATE: dict[int, deque] = defaultdict(deque)


class State:
    active = 0


# ---------- helpers ----------

def rate_ok(uid: int) -> bool:
    if uid in config.ADMIN_IDS:
        return True
    now, dq = time.time(), RATE[uid]
    while dq and now - dq[0] > 60:
        dq.popleft()
    if len(dq) >= config.RATE_LIMIT:
        return False
    dq.append(now)
    return True


async def safe_edit(msg: Message, text: str, **kw):
    try:
        await msg.edit_text(text, **kw)
    except TelegramBadRequest:
        pass


def fmt_duration(sec: int | None) -> str:
    if not sec:
        return ""
    h, r = divmod(sec, 3600)
    m, s = divmod(r, 60)
    return f"⏱ {h}:{m:02d}:{s:02d}" if h else f"⏱ {m}:{s:02d}"


def _fid(m: Message) -> str:
    if m.video:
        return m.video.file_id
    if m.photo:
        return m.photo[-1].file_id
    if m.audio:
        return m.audio.file_id
    return m.document.file_id


async def _send_one(bot: Bot, chat_id: int, kind: str, f, cap: str | None, markup=None):
    try:
        if kind == "video":
            m = await bot.send_video(chat_id, f, caption=cap, supports_streaming=True, reply_markup=markup)
        elif kind == "photo":
            m = await bot.send_photo(chat_id, f, caption=cap, reply_markup=markup)
        elif kind == "audio":
            m = await bot.send_audio(chat_id, f, caption=cap, reply_markup=markup)
        else:
            m = await bot.send_document(chat_id, f, caption=cap, reply_markup=markup)
    except TelegramBadRequest:
        if kind not in ("photo", "video"):
            raise
        kind = "document"
        m = await bot.send_document(chat_id, f, caption=cap, reply_markup=markup)
    return kind, _fid(m)


async def send_items(bot: Bot, chat_id: int, items: list[tuple[str, object]], caption: str | None, markup=None):
    """items: [(kind, FSInputFile | file_id)] -> [(kind, file_id)]"""
    out: list[tuple[str, str]] = []
    visual = [(k, f) for k, f in items if k in ("photo", "video")]
    rest = [(k, f) for k, f in items if k not in ("photo", "video")]
    cap = caption
    if len(visual) >= 2:
        for i in range(0, len(visual), 10):
            chunk = visual[i : i + 10]
            group = []
            for j, (k, f) in enumerate(chunk):
                kw = {"media": f}
                if cap and i == 0 and j == 0:
                    kw["caption"] = cap
                if k == "video":
                    kw["supports_streaming"] = True
                group.append((InputMediaPhoto if k == "photo" else InputMediaVideo)(**kw))
            try:
                msgs = await bot.send_media_group(chat_id, group)
                out += [(k, _fid(m)) for (k, _), m in zip(chunk, msgs)]
            except TelegramBadRequest:
                for k, f in chunk:
                    out.append(await _send_one(bot, chat_id, "document", f, None))
        cap = None
    else:
        rest = visual + rest
    for k, f in rest:
        out.append(await _send_one(bot, chat_id, k, f, cap, markup if len(items) == 1 else None))
        cap = None
    return out


# ---------- core ----------

async def run_download(bot: Bot, status: Message, url: str, quality: str, lang: str, uid: int):
    platform = detect_platform(url)
    chat_id = status.chat.id
    key = f"{normalize_url(url)}|{quality}"
    me = await bot.me()

    token = token_for(url)

    def markup_for(kinds: list[str]):
        if len(kinds) != 1:
            return None
        row = []
        if kinds[0] == "video":
            row.append(InlineKeyboardButton(text=t(lang, "btn_extract"), callback_data=f"mx:{token}"))
        if kinds[0] in ("video", "audio"):
            row.append(InlineKeyboardButton(text=t(lang, "btn_find"), callback_data=f"mf:{token}"))
        return InlineKeyboardMarkup(inline_keyboard=[row]) if row else None

    cached, cap = await db.cache_get(key)
    if cached:
        try:
            await db.link_put(token, url)
            await send_items(bot, chat_id, cached, cap, markup_for([k for k, _ in cached]))
            await db.log(uid, platform, quality, True, "cache")
            await status.delete()
            return
        except TelegramBadRequest:
            log.info("stale cache for %s", key)

    if uid in BUSY:
        await safe_edit(status, t(lang, "busy"))
        return
    BUSY.add(uid)
    try:
        async with SEM:
            State.active += 1
            try:
                await safe_edit(status, t(lang, "downloading"))
                async with job(url, quality) as media:
                    await safe_edit(status, t(lang, "uploading"))
                    title = html.escape(media[0].title[:200])
                    cap = (f"<b>{title}</b>\n\n" if title else "") + f"🤖 @{me.username}"
                    items = [(m.kind, FSInputFile(m.path)) for m in media]
                    await db.link_put(token, url)
                    sent = await send_items(bot, chat_id, items, cap, markup_for([m.kind for m in media]))
                await db.cache_put(key, sent, cap)
                await db.log(uid, platform, quality, True)
                await status.delete()
            finally:
                State.active -= 1
    except DownloadError as e:
        log.warning("download error %s %s: %s", platform, e.code, e.detail[:200])
        await db.log(uid, platform, quality, False, f"{e.code}: {e.detail}")
        await safe_edit(status, t(lang, f"e_{e.code}") if e.code != "failed" else t(lang, "e_failed"))
    except Exception as e:
        log.exception("unexpected error")
        await db.log(uid, platform, quality, False, repr(e))
        await safe_edit(status, t(lang, "e_failed"))
    finally:
        BUSY.discard(uid)


async def handle_url(bot: Bot, m: Message, url: str, lang: str):
    uid = m.from_user.id
    if not rate_ok(uid):
        await m.answer(t(lang, "rate"))
        return
    status = await m.answer(t(lang, "working"))
    if detect_platform(url) in AUTO_PLATFORMS:
        return await run_download(bot, status, url, "best", lang, uid)
    try:
        info = await probe(url)
    except DownloadError:
        return await run_download(bot, status, url, "best", lang, uid)
    if not info.heights:
        return await run_download(bot, status, url, "best", lang, uid)

    mx = max(info.heights)
    choices = [str(h) for h in (360, 480, 720, 1080) if mx >= h]
    if mx > 1080 or not choices:
        choices.append("best")

    token = token_for(url)
    await db.link_put(token, url)

    def label(q: str) -> str:
        return f"📹 {t(lang, 'best')}" if q == "best" else f"📹 {q}p"

    btns = [InlineKeyboardButton(text=label(q), callback_data=f"dl:{token}:{q}") for q in choices]
    rows = [btns[i : i + 3] for i in range(0, len(btns), 3)]
    rows.append([InlineKeyboardButton(text="🎵 MP3", callback_data=f"dl:{token}:mp3")])
    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    meta = " · ".join(x for x in (html.escape(info.uploader), fmt_duration(info.duration)) if x)
    await safe_edit(
        status, t(lang, "pick", title=html.escape(info.title[:150]) or "—", meta=meta), reply_markup=kb
    )


# ---------- handlers ----------

@router.error()
async def on_error(event: ErrorEvent):
    log.error("handler crashed: %r", event.exception, exc_info=event.exception)
    cq = event.update.callback_query
    if cq:
        try:
            await cq.answer(t("en", "e_failed"), show_alert=True)
        except Exception:
            pass


@router.message(Command("start", "help"))
async def cmd_start(m: Message):
    lang = await db.touch_user(m.from_user)
    await m.answer(t(lang, "start"))


@router.message(Command("lang"))
async def cmd_lang(m: Message):
    lang = await db.touch_user(m.from_user)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=n, callback_data=f"lang:{c}")] for c, n in LANGS.items()]
    )
    await m.answer(t(lang, "lang_prompt"), reply_markup=kb)


@router.callback_query(F.data.startswith("lang:"))
async def cb_lang(cq: CallbackQuery):
    code = cq.data.split(":")[1]
    if code in LANGS:
        await db.touch_user(cq.from_user)
        await db.set_lang(cq.from_user.id, code)
        await safe_edit(cq.message, t(code, "lang_set"))
    await cq.answer()


@router.message(Command("stats"), F.from_user.id.in_(config.ADMIN_IDS))
async def cmd_stats(m: Message):
    s = await db.stats()
    lines = [
        f"👥 Users: {s['users']} (active 24h: {s['active24']})",
        f"✅ OK 24h: {s['ok']}  ❌ Failed 24h: {s['fail']}",
        f"⚙️ Active jobs: {State.active}",
        "",
    ] + [f"{p}: ✅{o} ❌{f}" for p, o, f in s["platforms"]]
    await m.answer("\n".join(lines))


@router.message(Command("broadcast"), F.from_user.id.in_(config.ADMIN_IDS))
async def cmd_broadcast(m: Message, command: CommandObject, bot: Bot):
    if not command.args:
        return await m.answer("Usage: /broadcast text")
    sent = failed = 0
    for uid in await db.user_ids():
        try:
            await bot.send_message(uid, command.args)
            sent += 1
        except Exception:
            failed += 1
        await asyncio.sleep(0.05)
    await m.answer(f"Sent {sent}, failed {failed}")


@router.callback_query(F.data.startswith("dl:"))
async def cb_quality(cq: CallbackQuery, bot: Bot):
    lang = await db.touch_user(cq.from_user)
    try:
        _, token, q = cq.data.split(":")
    except ValueError:
        return await cq.answer()
    url = await db.link_get(token)
    log.info("quality button: user=%s token=%s q=%s found=%s", cq.from_user.id, token, q, bool(url))
    if not url or not (q in ("best", "mp3") or q.isdigit()):
        return await cq.answer(t(lang, "expired"), show_alert=True)
    await cq.answer(t(lang, "downloading"))
    await run_download(bot, cq.message, url, q, lang, cq.from_user.id)


@router.callback_query(F.data.startswith("mx:"))
async def cb_extract(cq: CallbackQuery, bot: Bot):
    lang = await db.touch_user(cq.from_user)
    url = await db.link_get(cq.data.split(":")[1])
    if not url:
        return await cq.answer(t(lang, "expired"), show_alert=True)
    if not rate_ok(cq.from_user.id):
        return await cq.answer(t(lang, "rate"), show_alert=True)
    await cq.answer()
    status = await cq.message.answer(t(lang, "downloading"))
    await run_download(bot, status, url, "mp3", lang, cq.from_user.id)


def song_markup(song: Song) -> InlineKeyboardMarkup:
    q = quote(f"{song.artist} {song.title}".strip())
    rows = []
    if song.url:
        rows.append([InlineKeyboardButton(text="Shazam", url=song.url)])
    rows.append([
        InlineKeyboardButton(text="YouTube", url=f"https://www.youtube.com/results?search_query={q}"),
        InlineKeyboardButton(text="YT Music", url=f"https://music.youtube.com/search?q={q}"),
        InlineKeyboardButton(text="Spotify", url=f"https://open.spotify.com/search/{q}"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data.startswith("mf:"))
async def cb_find(cq: CallbackQuery, bot: Bot):
    lang = await db.touch_user(cq.from_user)
    uid = cq.from_user.id
    token = cq.data.split(":")[1]
    url = await db.link_get(token)
    if not url:
        return await cq.answer(t(lang, "expired"), show_alert=True)
    if not rate_ok(uid):
        return await cq.answer(t(lang, "rate"), show_alert=True)
    if uid in BUSY:
        return await cq.answer(t(lang, "busy"), show_alert=True)
    await cq.answer()
    chat_id = cq.message.chat.id
    status = await cq.message.answer(t(lang, "finding"))
    BUSY.add(uid)
    song = None
    try:
        saved = await db.song_get(token)
        if saved:
            song = Song.loads(saved)
        else:
            async with SEM:
                State.active += 1
                try:
                    song = await identify(url)
                finally:
                    State.active -= 1
            if song:
                await db.song_put(token, song.dumps())
        await db.log(uid, detect_platform(url), "find", bool(song), "" if song else "no match")
    except DownloadError as e:
        log.warning("find-music download error %s", e.code)
        await db.log(uid, detect_platform(url), "find", False, f"{e.code}: {e.detail}")
        return await safe_edit(status, t(lang, f"e_{e.code}") if e.code != "failed" else t(lang, "e_failed"))
    except Exception as e:
        log.exception("find-music error")
        await db.log(uid, detect_platform(url), "find", False, repr(e))
        return await safe_edit(status, t(lang, "e_failed"))
    finally:
        BUSY.discard(uid)

    if not song:
        return await safe_edit(status, t(lang, "nomusic"))
    text = t(lang, "found", title=html.escape(song.title), artist=html.escape(song.artist))
    kb = song_markup(song)
    try:
        if not song.cover:
            raise ValueError("no cover")
        await bot.send_photo(chat_id, song.cover, caption=text, reply_markup=kb)
    except Exception:
        await bot.send_message(chat_id, text, reply_markup=kb)
    await status.delete()


@router.message(F.text)
async def on_text(m: Message, bot: Bot):
    lang = await db.touch_user(m.from_user)
    urls = list(dict.fromkeys(u.rstrip(".,)") for u in URL_RE.findall(m.text)))[:3]
    if not urls:
        return await m.answer(t(lang, "no_link"))
    for url in urls:
        await handle_url(bot, m, url, lang)