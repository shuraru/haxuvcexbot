#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
dlbot — скачивание видео из TikTok / YouTube / Instagram
Точка входа для Bothost (запускается автоматически).
Без Docker: сервер сам ставит пакеты из requirements.txt.

При /start бот предлагает выбрать язык интерфейса (RU/EN),
по ссылке показывает только реально доступные качества,
умеет скачивать аудио (MP3 320/192, M4A).
"""

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path

from aiohttp import web
import aiohttp
from dotenv import load_dotenv

# ---------------------------------------------------------------- config

load_dotenv()  # локально подхватит .env; на Bothost переменные приходят из панели

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x.isdigit()}
MAX_PER_HOUR = int(os.getenv("MAX_PER_HOUR", "10"))
MAX_DURATION = int(os.getenv("MAX_DURATION", "7200"))  # сек
DATA_DIR = Path(os.getenv("DATA_DIR", os.getcwd()))
TMP_DIR = DATA_DIR / "tmp"
LOG = logging.getLogger("dlbot")

if not BOT_TOKEN:
    raise SystemExit("BOT_TOKEN не задан: укажите переменную окружения BOT_TOKEN в панели Bothost")

API = f"https://api.telegram.org/bot{BOT_TOKEN}"
WEBHOOK_PATH = "webhook"

DOMAIN_RE = re.compile(
    r"https?://(?:www\.|m\.|vm\.|vt\.)?"
    r"(youtube\.com|youtu\.be|tiktok\.com|instagram\.com|instagr\.am)"
    r"/\S+", re.I
)

# ---------------------------------------------------------------- ffmpeg

def find_ffmpeg() -> str | None:
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None

FFMPEG = find_ffmpeg()

# ---------------------------------------------------------------- языки

LANGS = {
    "ru": {
        "choose": "Выбери язык интерфейса:",
        "chosen": "Язык: русский. Кидай ссылку на видео — покажу доступные качества.",
        "only_links": "Пришли ссылку на YouTube, TikTok или Instagram.",
        "quality": "Доступные качества:",
        "with_sound": "со звуком",
        "video_only": "без звука (соединю)",
        "processing": "⏳ Скачиваю…",
        "downloading": "📥 Загружаю {pct}% ({speed})",
        "uploading": "📤 Отправляю файл…",
        "too_big": "❌ Файл больше 50 МБ — Telegram не пропустит. Попробуй качество ниже.",
        "too_long": "❌ Видео длиннее {n} минут — не потяну.",
        "no_formats": "❌ Не нашёл доступных форматов для этой ссылки.",
        "failed": "❌ Не получилось скачать. Проверь ссылку и попробуй ещё раз.",
        "limit": "⏳ Лимит {n} скачиваний в час. Попробуй позже.",
        "cancelled": "Отменено.",
        "help": (
            "Что я умею:\n"
            "— видео из YouTube, TikTok, Instagram в любом доступном качестве\n"
            "— аудио в MP3 320/192 или M4A\n"
            "— список качеств строю по самому видео: показываю только то, что реально можно скачать\n\n"
            "Просто пришли ссылку. Язык меняется командой /lang."
        ),
        "stats": "Скачано за час: {n}/{limit}. Всего: {total}.",
    },
    "en": {
        "choose": "Choose interface language:",
        "chosen": "Language: English. Send a video link and I'll show available qualities.",
        "only_links": "Send a YouTube, TikTok or Instagram link.",
        "quality": "Available qualities:",
        "with_sound": "with sound",
        "video_only": "no sound (I'll merge)",
        "processing": "⏳ Downloading…",
        "downloading": "📥 Downloading {pct}% ({speed})",
        "uploading": "📤 Uploading file…",
        "too_big": "❌ File exceeds 50 MB — Telegram won't accept it. Try a lower quality.",
        "too_long": "❌ Video is longer than {n} minutes — can't handle it.",
        "no_formats": "❌ No downloadable formats found for this link.",
        "failed": "❌ Download failed. Check the link and try again.",
        "limit": "⏳ Limit of {n} downloads per hour. Try again later.",
        "cancelled": "Cancelled.",
        "help": (
            "What I do:\n"
            "— videos from YouTube, TikTok, Instagram in any available quality\n"
            "— audio as MP3 320/192 or M4A\n"
            "— the quality list is built from the actual video: only what can really be downloaded\n\n"
            "Just send a link. Change language with /lang."
        ),
        "stats": "Downloads this hour: {n}/{limit}. Total: {total}.",
    },
}

def t(lang: str, key: str, **kw) -> str:
    return LANGS.get(lang, LANGS["ru"])[key].format(**kw)

# ---------------------------------------------------------------- хранилище

_db_lock = asyncio.Lock()

async def load_db() -> dict:
    async with _db_lock:
        p = DATA_DIR / "db.json"
        if p.exists():
            try:
                return json.loads(p.read_text("utf-8"))
            except Exception:
                return {}
        return {}

async def save_db(db: dict) -> None:
    async with _db_lock:
        (DATA_DIR / "db.json").write_text(json.dumps(db), "utf-8")

# ---------------------------------------------------------------- TG API

_session: aiohttp.ClientSession | None = None

async def _get_session() -> aiohttp.ClientSession:
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession()
    return _session

async def tg(method: str, payload: dict | None = None) -> dict:
    s = await _get_session()
    body = {} if payload is None else payload
    async with s.post(f"{API}/{method}", json=body) as r:
        data = await r.json()
        if not data.get("ok"):
            LOG.error("TG API %s error: %s", method, data)
        return data

async def send_message(chat_id: int, text: str, reply_markup: dict | None = None) -> dict:
    payload = {"chat_id": chat_id, "text": text}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    return await tg("sendMessage", payload)

async def edit_message(chat_id: int, message_id: int, text: str,
                       reply_markup: dict | None = None) -> None:
    payload = {"chat_id": chat_id, "message_id": message_id, "text": text}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    await tg("editMessageText", payload)

async def answer_callback(cid: str, chat_id: int, text: str) -> None:
    await tg("answerCallbackQuery", {"callback_query_id": cid, "text": text})

async def send_media(chat_id: int, path: Path, caption: str) -> None:
    s = await _get_session()
    suffix = path.suffix.lower()
    field, mime = ("video", "video/mp4") if suffix in (".mp4", ".mkv", ".webm") else ("audio", "audio/mpeg")
    form = aiohttp.FormData()
    form.add_field("chat_id", str(chat_id))
    form.add_field("caption", caption)
    form.add_field(field, path.open("rb"), filename=path.name, content_type=mime)
    async with s.post(f"{API}/send{field.capitalize()}", data=form) as r:
        data = await r.json()
    if not data.get("ok"):
        form = aiohttp.FormData()
        form.add_field("chat_id", str(chat_id))
        form.add_field("caption", caption)
        form.add_field("document", path.open("rb"), filename=path.name,
                       content_type="application/octet-stream")
        async with s.post(f"{API}/sendDocument", data=form) as r:
            await r.json()

# ---------------------------------------------------------------- yt-dlp

def yt_args(extra: list[str] | None = None) -> list[str]:
    args = ["yt-dlp", "--no-warnings", "--no-playlist"]
    if FFMPEG:
        args += ["--ffmpeg-location", FFMPEG]
    if extra:
        args += extra
    return args

async def run_cmd(args: list[str], timeout: int = 240) -> subprocess.CompletedProcess:
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        return await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        raise

async def probe(url: str) -> dict:
    proc = await run_cmd(yt_args(["-J", "--", url]), timeout=120)
    out = (proc.stdout or b"").decode("utf-8", "replace")
    if not out.strip():
        raise RuntimeError("yt-dlp вернул пустой вывод")
    return json.loads(out)

def human_size(n) -> str:
    if not n:
        return "?"
    n = float(n)
    for unit in ("Б", "КБ", "МБ"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "Б" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} ГБ"

def is_downloadable(f: dict) -> bool:
    ext = (f.get("ext") or "").lower()
    if ext in ("mhtml", "ttml", "srt", "vtt", "m3u8_txt"):
        return False
    if (f.get("format_note") or "").lower() in ("storyboard",):
        return False
    return f.get("vcodec") != "none" or f.get("acodec") != "none"

def pick_formats(info: dict, lang: str = "ru") -> list[dict]:
    """Один лучший формат на каждое разрешение. Приоритет — со звуком."""
    fmts = [f for f in info.get("formats", []) if is_downloadable(f) and f.get("vcodec") != "none"]
    best: dict[int, dict] = {}
    for f in fmts:
        h = f.get("height") or 0
        if not h:
            continue
        cur = best.get(h)
        size = f.get("filesize") or f.get("filesize_approx") or 0
        cur_size = (cur.get("filesize") or cur.get("filesize_approx") or 0) if cur else 0
        cur_audio = (cur.get("acodec") != "none") if cur else False
        has_audio = f.get("acodec") != "none"
        if cur is None or (has_audio and not cur_audio) or (has_audio == cur_audio and size > cur_size):
            best[h] = f
    return sorted(best.values(), key=lambda f: -f["height"])[:8]

def format_button(f: dict, lang: str) -> tuple[str, str]:
    h = f.get("height", 0)
    has_audio = f.get("acodec") != "none"
    size = f.get("filesize") or f.get("filesize_approx") or 0
    fps = f.get("fps")
    label = f"🎬 {h}p"
    if fps and fps not in (25, 30):
        label += f"{fps}"
    label += f" · {t(lang, 'with_sound') if has_audio else t(lang, 'video_only')}"
    if size:
        label += f" · {human_size(size)}"
    return label, f"dl:{f['format_id']}:{int(not has_audio)}"

def merge_needed(f: dict) -> bool:
    return f.get("acodec") == "none"

def quality_keyboard(lang: str, info: dict) -> dict:
    rows = []
    for f in pick_formats(info, lang):
        label, _ = format_button(f, lang)
        rows.append([{"text": label,
                      "callback_data": f"dl:{f['format_id']}:{int(merge_needed(f))}"}])
    rows.append([{"text": "🎧 MP3 320", "callback_data": "audio:a320"},
                 {"text": "🎧 MP3 192", "callback_data": "audio:a192"}])
    rows.append([{"text": "🎧 M4A", "callback_data": "audio:m4a"}])
    return {"inline_keyboard": rows}

def lang_keyboard() -> dict:
    return {"inline_keyboard": [[
        {"text": "🇷🇺 Русский", "callback_data": "lang:ru"},
        {"text": "🇬🇧 English", "callback_data": "lang:en"},
    ]]}

def clean_old(stats: dict) -> None:
    now = time.time()
    for key in list(stats):
        stats[key] = [ts for ts in stats[key] if now - ts < 3600]
        if not stats[key]:
            del stats[key]

# ---------------------------------------------------------------- скачивание

tasks: dict[int, dict] = {}

async def download_worker(chat_id: int, url: str, lang: str,
                          selector: str, to_audio: bool) -> None:
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    db = await load_db()
    clean_old(db.setdefault("stats", {}).setdefault(str(chat_id), []))
    db["stats"][str(chat_id)].append(time.time())
    db.setdefault("total", {})[str(chat_id)] = db.get("total", {}).get(str(chat_id), 0) + 1
    await save_db(db)

    out_tmpl = str(TMP_DIR / f"{chat_id}_{uuid.uuid4().hex[:8]}.%(ext)s")
    if to_audio:
        if selector == "m4a":
            fmt, extra = "bestaudio[ext=m4a]/bestaudio", []
        else:
            q = "0" if selector == "a320" else "192k"
            fmt, extra = "bestaudio/best", ["-x", "--audio-format", "mp3", "--audio-quality", q]
        args = yt_args(["-f", fmt, *extra, "-o", out_tmpl, "--newline", "--no-part", "--", url])
    else:
        args = yt_args(["-f", selector, "-o", out_tmpl, "--newline", "--no-part", "--", url])

    LOG.info("yt-dlp: %s", " ".join(args))
    status = await send_message(chat_id, t(lang, "processing"))
    mid = status.get("result", {}).get("message_id")

    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    tasks[chat_id] = {"proc": proc, "cancelled": False}

    last_edit = 0.0
    try:
        async for raw in proc.stdout:
            line = raw.decode("utf-8", "replace").strip()
            m = re.search(r"(\d+(?:\.\d+)?)%.*?at\s+([\d.~]+[KMG]iB/s)", line)
            now = time.time()
            if m and mid and now - last_edit > 3:
                last_edit = now
                try:
                    await edit_message(chat_id, mid, t(lang, "downloading", pct=m.group(1), speed=m.group(2)))
                except Exception:
                    pass
        if tasks.get(chat_id, {}).get("cancelled"):
            if mid:
                await edit_message(chat_id, mid, t(lang, "cancelled"))
            return
        await proc.wait()
        if proc.returncode != 0:
            err = (await proc.stderr.read()).decode("utf-8", "replace")[-500:]
            LOG.error("yt-dlp rc=%s: %s", proc.returncode, err)
            if mid:
                await edit_message(chat_id, mid, t(lang, "failed"))
            return

        files = [p for p in TMP_DIR.glob(f"{chat_id}_*")
                 if p.suffix.lower() in (".mp4", ".mkv", ".webm", ".mp3", ".m4a", ".opus")]
        if not files:
            if mid:
                await edit_message(chat_id, mid, t(lang, "failed"))
            return
        files.sort(key=lambda p: p.stat().st_mtime)
        path = files[-1]
        if path.stat().st_size > 50 * 1024 * 1024:
            if mid:
                await edit_message(chat_id, mid, t(lang, "too_big"))
        else:
            await send_media(chat_id, path, url)
            if mid:
                await edit_message(chat_id, mid, t(lang, "done"))
        for p in TMP_DIR.glob(f"{chat_id}_*"):
            try:
                p.unlink()
            except OSError:
                pass
    finally:
        tasks.pop(chat_id, None)

# ---------------------------------------------------------------- обработка

async def handle_link(chat_id: int, lang: str, url: str) -> None:
    db = await load_db()
    clean_old(db.setdefault("stats", {}).setdefault(str(chat_id), []))
    if len(db["stats"][str(chat_id)]) >= MAX_PER_HOUR:
        await send_message(chat_id, t(lang, "limit", n=MAX_PER_HOUR))
        return
    db.setdefault("pending", {})[str(chat_id)] = {"url": url}
    await save_db(db)

    status = await send_message(chat_id, t(lang, "processing"))
    mid = status.get("result", {}).get("message_id")
    try:
        info = await probe(url)
    except Exception as e:
        LOG.error("probe failed: %s", e)
        await edit_message(chat_id, mid, t(lang, "failed")) if mid else await send_message(chat_id, t(lang, "failed"))
        return

    duration = info.get("duration") or 0
    if duration > MAX_DURATION:
        await edit_message(chat_id, mid, t(lang, "too_long", n=MAX_DURATION // 60)) if mid else await send_message(chat_id, t(lang, "too_long", n=MAX_DURATION // 60))
        return

    if not pick_formats(info, lang):
        await edit_message(chat_id, mid, t(lang, "no_formats")) if mid else await send_message(chat_id, t(lang, "no_formats"))
        return

    if mid:
        await edit_message(chat_id, mid, t(lang, "quality"), quality_keyboard(lang, info))
    else:
        await send_message(chat_id, t(lang, "quality"), quality_keyboard(lang, info))

async def handle_callback(data: str, chat_id: int, mid: int, cid: str) -> None:
    db = await load_db()
    lang = db.get("langs", {}).get(str(chat_id), "ru")
    pending = db.get("pending", {}).get(str(chat_id), {}).get("url")

    if data.startswith("lang:"):
        lang = data[5:]
        db.setdefault("langs", {})[str(chat_id)] = lang
        db.get("pending", {}).pop(str(chat_id), None)
        await save_db(db)
        await answer_callback(cid, chat_id, "")
        await edit_message(chat_id, mid, t(lang, "chosen"))
        return

    if pending is None:
        await answer_callback(cid, chat_id, t(lang, "only_links"))
        return

    if data.startswith("dl:"):
        _, fid, need_merge = data.split(":")
        await answer_callback(cid, chat_id, "")
        sel = f"{fid}+bestaudio" if need_merge == "1" else fid
        await download_worker(chat_id, pending, lang, sel, False)
    elif data.startswith("audio:"):
        await answer_callback(cid, chat_id, "")
        await download_worker(chat_id, pending, lang, data.split(":")[1], True)

async def on_update(update: dict) -> None:
    if update.get("callback_query"):
        cb = update["callback_query"]
        await handle_callback(cb["data"], cb["message"]["chat"]["id"],
                              cb["message"]["message_id"], cb["id"])
        return

    msg = update.get("message") or update.get("edited_message") or {}
    chat_id = msg.get("chat", {}).get("id")
    if not chat_id:
        return
    text = (msg.get("text") or "").strip()

    db = await load_db()
    lang = db.get("langs", {}).get(str(chat_id), "ru")

    if text.startswith("/start"):
        await send_message(chat_id, t(lang, "choose"), lang_keyboard())
        return
    if text.startswith("/lang"):
        await send_message(chat_id, t(lang, "choose"), lang_keyboard())
        return
    if text.startswith("/help"):
        await send_message(chat_id, t(lang, "help"))
        return
    if text.startswith("/stats"):
        stats = db.get("stats", {}).get(str(chat_id), [])
        await send_message(chat_id, t(lang, "stats", n=len(stats), limit=MAX_PER_HOUR,
                                      total=db.get("total", {}).get(str(chat_id), 0)))
        return
    if text.startswith("/cancel"):
        task = tasks.get(chat_id)
        if task:
            task["cancelled"] = True
            try:
                task["proc"].kill()
            except ProcessLookupError:
                pass
        else:
            await send_message(chat_id, t(lang, "cancelled"))
        return

    m = DOMAIN_RE.search(text)
    if m:
        await handle_link(chat_id, lang, m.group(0))
        return

    await send_message(chat_id, t(lang, "only_links"))

# ---------------------------------------------------------------- веб-сервер

async def webhook_handler(request: web.Request) -> web.Response:
    if not request.path.endswith(WEBHOOK_PATH):
        return web.Response(status=404, text="not found")
    try:
        update = await request.json()
        asyncio.get_running_loop().create_task(on_update(update))
    except Exception as e:
        LOG.exception("update handling error: %s", e)
    return web.Response(text="ok")

async def health(request: web.Request) -> web.Response:
    return web.Response(text="ok")

async def main() -> None:
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    LOG.info("ffmpeg: %s", FFMPEG or "не найден")

    me = await tg("getMe")
    bot_name = me.get("result", {}).get("username", "?")
    LOG.info("Бот @%s запущен", bot_name)

    base_url = None
    for var in ("WEBHOOK_URL", "PUBLIC_URL", "BASE_URL", "BOT_URL", "APP_URL"):
        if os.getenv(var):
            base_url = os.getenv(var).rstrip("/")
            break

    app = web.Application()
    app.router.add_post(f"/{WEBHOOK_PATH}", webhook_handler)
    app.router.add_post(f"/{WEBHOOK_PATH}/{{tail:.*}}", webhook_handler)
    app.router.add_get("/health", health)

    if base_url:
        hook = f"{base_url}/{WEBHOOK_PATH}"
        await tg("deleteWebhook", {})
        res = await tg("setWebhook", {"url": hook, "allowed_updates": ["message", "callback_query"]})
        LOG.info("Вебхук: %s -> %s", hook, res)
    else:
        await tg("deleteWebhook", {})
        LOG.info("Вебхук не задан — включаю long polling")

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", 8080)
    await site.start()
    LOG.info("Веб-сервер слушает порт 8080")

    if not base_url:
        offset = 0
        while True:
            try:
                res = await tg("getUpdates", {"offset": offset, "timeout": 30,
                                              "allowed_updates": ["message", "callback_query"]})
                for upd in res.get("result", []):
                    offset = upd["update_id"] + 1
                    asyncio.get_running_loop().create_task(on_update(upd))
            except Exception as e:
                LOG.error("getUpdates error: %s", e)
                await asyncio.sleep(3)

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(main())
