# -*- coding: utf-8 -*-
"""
TikTok Downloader Bot — Telegram-бот для скачивания видео и аудио из TikTok.

Стек: aiohttp + yt-dlp (+ ffmpeg для MP3 и обложек).

Возможности:
- выбор качества из реально доступных у видео (меню строится по форматам)
- аудио MP3 128/192/320 (без ffmpeg бот качает исходный аудиопоток как есть)
- вырезка фрагмента: ссылка + интервал вида 1:20-2:05
- живой прогресс скачивания в сообщении
- обложка-превью у видео (если установлен ffmpeg)
- до 5 ссылок одним сообщением
- статистика /stats (SQLite)
- лимит скачиваний на пользователя (DOWNLOADS_PER_HOUR)
- прямые ссылки на файлы на 24 часа (PUBLIC_URL)
- вебхук (WEBHOOK_URL) или long polling (по умолчанию)
- чистка кэша по квоте диска (MAX_CACHE_MB)

Запуск: python video_bot.py  — конфиг читается из .env рядом со скриптом.
"""

import asyncio
import hashlib
import html
import json
import logging
import os
import random
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
from collections import deque
from urllib.parse import quote

import aiohttp
from aiohttp import web

# ---------- Конфиг ----------

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def load_env() -> None:
    for name in (".env", "env.txt", ".env.txt"):
        path = os.path.join(BASE_DIR, name)
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8-sig") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
            return


load_env()

TOKEN = os.getenv("MAIN_BOT_TOKEN", "").strip()
COOKIES_FILE = os.getenv("COOKIES_FILE", "").strip()
PUBLIC_URL = os.getenv("PUBLIC_URL", "").strip().rstrip("/")
WEBHOOK_URL = os.getenv("WEBHOOK_URL", "").strip()
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()
MAX_CACHE_MB = int(os.getenv("MAX_CACHE_MB", "1000"))
DOWNLOADS_PER_HOUR = int(os.getenv("DOWNLOADS_PER_HOUR", "30"))

MAX_VIDEO_MB = 50        # комфортный лимит Telegram
MAX_AUDIO_MB = 30
DOWNLOAD_TIMEOUT = 600   # 10 минут на скачивание
INFO_TIMEOUT = 90
MAX_BATCH = 5

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("tiktok-bot")

if not TOKEN:
    print("Ошибка: задайте MAIN_BOT_TOKEN в файле .env рядом с video_bot.py")
    sys.exit(1)

API = f"https://api.telegram.org/bot{TOKEN}"

if not WEBHOOK_SECRET:
    WEBHOOK_SECRET = hashlib.sha256(f"{TOKEN}:videobot".encode()).hexdigest()[:24]

FFMPEG = shutil.which("ffmpeg")

# ---------- База (статистика + ссылки) ----------

DB_PATH = os.path.join(BASE_DIR, "stats.db")
_db = sqlite3.connect(DB_PATH, check_same_thread=False)
_db_lock = threading.Lock()
_db.executescript(
    """
    CREATE TABLE IF NOT EXISTS stats (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts INTEGER,
        chat_id INTEGER,
        kind TEXT,
        quality TEXT,
        size_mb REAL
    );
    CREATE TABLE IF NOT EXISTS links (
        token TEXT PRIMARY KEY,
        path TEXT,
        name TEXT,
        created INTEGER
    );
    """
)


def db_exec(sql: str, args: tuple = ()) -> None:
    with _db_lock:
        _db.execute(sql, args)
        _db.commit()


def db_query(sql: str, args: tuple = ()):
    with _db_lock:
        return _db.execute(sql, args).fetchall()


# ---------- Telegram API ----------

session: aiohttp.ClientSession | None = None


async def tg(method: str, payload: dict | None = None, timeout: int = 60) -> dict:
    try:
        async with session.post(
            f"{API}/{method}",
            json=payload or {},
            timeout=aiohttp.ClientTimeout(total=timeout),
        ) as r:
            return await r.json(content_type=None)
    except asyncio.TimeoutError:
        return {"ok": False, "description": "Таймаут соединения с Telegram"}
    except Exception as e:
        return {"ok": False, "description": f"Ошибка сети: {e}"}


async def send_message(chat_id: int, text: str, reply_to: int | None = None,
                       keyboard: list | None = None) -> dict:
    payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML"}
    if reply_to:
        payload["reply_to_message_id"] = reply_to
    if keyboard is not None:
        payload["reply_markup"] = {"inline_keyboard": keyboard}
    return await tg("sendMessage", payload)


async def edit_text(chat_id: int, message_id: int, text: str,
                    keyboard: list | None = None) -> dict:
    payload = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": text,
        "parse_mode": "HTML",
    }
    if keyboard is not None:
        payload["reply_markup"] = {"inline_keyboard": keyboard}
    return await tg("editMessageText", payload)


async def delete_msg(chat_id: int, message_id: int) -> None:
    await tg("deleteMessage", {"chat_id": chat_id, "message_id": message_id})


async def send_chat_action(chat_id: int, action: str) -> None:
    await tg("sendChatAction", {"chat_id": chat_id, "action": action})


async def answer_callback(cq_id: str, text: str | None = None, alert: bool = False) -> None:
    payload = {"callback_query_id": cq_id}
    if text:
        payload["text"] = text
        payload["show_alert"] = alert
    await tg("answerCallbackQuery", payload)


# ---------- Временные папки ----------

TMP_DIR = tempfile.mkdtemp(prefix="tiktokbot_")
FILES_DIR = os.path.join(TMP_DIR, "files")
os.makedirs(FILES_DIR, exist_ok=True)


def make_workdir() -> str:
    d = tempfile.mkdtemp(prefix="dl_", dir=TMP_DIR)
    return d


# ---------- Парсинг ----------

URL_RE = re.compile(r"https?://[^\s<>\"']+", re.I)
TIKTOK_RE = re.compile(r"^https?://(?:[\w-]+\.)*tiktok\.com/", re.I)
FRAGMENT_RE = re.compile(
    r"(\d{1,2}:\d{2}(?::\d{2})?)\s*[-\u2013\u2014]\s*(\d{1,2}:\d{2}(?::\d{2})?)")


def extract_urls(text: str) -> list[str]:
    return URL_RE.findall(text or "")


def is_tiktok(url: str) -> bool:
    return bool(TIKTOK_RE.match(url))


def parse_fragment(text: str) -> tuple[str, str] | None:
    m = FRAGMENT_RE.search(text)
    if not m:
        return None
    start, end = m.group(1), m.group(2)
    if time_to_sec(start) is None or time_to_sec(end) is None:
        return None
    if time_to_sec(end) <= time_to_sec(start):
        return None
    return (start, end)


def time_to_sec(s: str) -> int | None:
    parts = s.split(":")
    if len(parts) == 2:
        try:
            m, sec = int(parts[0]), int(parts[1])
            return m * 60 + sec
        except ValueError:
            return None
    if len(parts) == 3:
        try:
            h, m, sec = int(parts[0]), int(parts[1]), int(parts[2])
            return h * 3600 + m * 60 + sec
        except ValueError:
            return None
    return None


# ---------- yt-dlp ----------

def _common_args() -> list[str]:
    args = ["--no-warnings", "--no-playlist"]
    if COOKIES_FILE and os.path.isfile(COOKIES_FILE):
        args += ["--cookies", COOKIES_FILE]
    return args


async def run_ytdlp(args: list[str], timeout: int = DOWNLOAD_TIMEOUT,
                    on_progress=None) -> tuple[int | None, str, str]:
    """Запускает yt-dlp. Возвращает (код выхода, stdout, stderr) или (None, '', 'timeout')."""
    cmd = ["yt-dlp"] + _common_args() + args
    log.info(f"Запуск: {' '.join(cmd)}")
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out_buf, err_buf = bytearray(), bytearray()

    async def pump(stream, buf: bytearray) -> None:
        while True:
            chunk = await stream.readline()
            if not chunk:
                break
            buf.extend(chunk)
            if on_progress:
                line = chunk.decode(errors="ignore").strip()
                if line.startswith("PROG "):
                    on_progress(line[5:].strip())

    try:
        await asyncio.wait_for(proc.wait(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return None, "", "Истек таймаут скачивания"

    try:
        await asyncio.wait_for(asyncio.gather(
            pump(proc.stdout, out_buf), pump(proc.stderr, err_buf)), timeout=30)
    except asyncio.TimeoutError:
        pass

    return (proc.returncode,
            out_buf.decode(errors="ignore"),
            err_buf.decode(errors="ignore"))


async def fetch_info(url: str) -> tuple[dict | None, str]:
    rc, out, err = await run_ytdlp(
        ["--dump-single-json"] + [url], timeout=INFO_TIMEOUT)
    if rc != 0:
        return None, short_reason(err)
    try:
        return json.loads(out), ""
    except json.JSONDecodeError:
        return None, "не удалось разобрать ответ yt-dlp"


def short_reason(err: str) -> str:
    lines = [l.strip() for l in err.splitlines() if l.strip()]
    for line in reversed(lines):
        if line.startswith(("ERROR", "WARNING", "yt-dlp")) or ":" in line:
            return line[-300:]
    return "неизвестная ошибка yt-dlp"


def heights_of(info: dict) -> list[int]:
    hs = set()
    for f in info.get("formats") or []:
        h = f.get("height")
        if h:
            hs.add(int(h))
    return sorted(hs)


def format_for(height: int | None) -> str:
    if height is None:
        return "b/bv*+ba/b"
    return f"b[height<={height}]/bv*[height<={height}]+ba/b"


def label_for(choice: str) -> str:
    if choice == "best":
        return "Лучшее качество"
    if choice.startswith("h"):
        return f"{choice[1:]}p"
    if choice.startswith("a"):
        return f"MP3 {choice[1:]} кбит/с"
    return choice


# ---------- Качество и меню ----------

AUDIO_CHOICES = ["a320", "a192", "a128"]
MAX_HEIGHT_BUTTONS = 5


def build_menu(info: dict) -> list[list[dict]]:
    heights = [h for h in heights_of(info) if h <= 2160][-MAX_HEIGHT_BUTTONS:]
    rows = []
    row = []
    for h in reversed(heights):
        row.append({"text": f"🎬 {h}p", "callback_data": f"q|__TOKEN__|h{h}"})
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([{"text": "⚡️ Лучшее", "callback_data": "q|__TOKEN__|best"}])
    audio_row = []
    for a in AUDIO_CHOICES:
        audio_row.append({
            "text": f"🎵 {a[1:]} кбит/с",
            "callback_data": f"q|__TOKEN__|{a}"})
    rows.append(audio_row)
    return rows


def fix_menu_tokens(rows: list[list[dict]], token: str) -> list[list[dict]]:
    out = []
    for row in rows:
        out.append([{**b, "callback_data": b["callback_data"].replace("__TOKEN__", token)}
                    for b in row])
    return out


def validate_choice(choice: str, heights: list[int]) -> str | None:
    """Возвращает None, если выбор корректен; иначе текст ошибки."""
    if choice == "best":
        return None
    if choice in AUDIO_CHOICES:
        return None
    if choice.startswith("h") and choice[1:].isdigit():
        h = int(choice[1:])
        if h in heights:
            return None
        if heights:
            avail = ", ".join(f"{x}p" for x in sorted(heights, reverse=True))
            return f"Качество {h}p недоступно у этого видео. Доступно: {avail}"
        return "У этого видео не нашлось форматов с известным качеством — жми «Лучшее»"
    return "Неизвестный вариант — выбери из списка"


# ---------- Прогресс ----------

class ProgressReporter:
    def __init__(self, chat_id: int, message_id: int, label: str):
        self.chat_id = chat_id
        self.message_id = message_id
        self.label = label
        self.last_edit = 0.0
        self.last_text = ""

    def __call__(self, progress_line: str) -> None:
        now = time.monotonic()
        if now - self.last_edit < 3:
            return
        self.last_edit = now
        text = f"⏬ Скачиваю ({self.label}): {progress_line}"
        if text == self.last_text:
            return
        self.last_text = text
        asyncio.ensure_future(self._edit(text))

    async def _edit(self, text: str) -> None:
        await edit_text(self.chat_id, self.message_id, html.escape(text))


# ---------- Скачивание ----------

PENDING: dict[str, dict] = {}   # token -> контекст меню
PROCESSED: deque = deque(maxlen=2000)
RATE: dict[int, deque] = {}
ACTIVE_PER_CHAT: dict[int, int] = {}


def rate_ok(chat_id: int) -> bool:
    now = time.monotonic()
    q = RATE.setdefault(chat_id, deque())
    while q and now - q[0] > 3600:
        q.popleft()
    return len(q) < DOWNLOADS_PER_HOUR


def rate_add(chat_id: int) -> None:
    RATE.setdefault(chat_id, deque()).append(time.monotonic())


def mark_processed(token: str, choice: str) -> bool:
    key = f"{token}|{choice}"
    if key in PROCESSED:
        return False
    PROCESSED.append(key)
    return True


def pick_file(workdir: str) -> str | None:
    files = [os.path.join(workdir, f) for f in os.listdir(workdir)]
    if not files:
        return None
    return max(files, key=os.path.getsize)


def pick_thumbnail(workdir: str) -> str | None:
    for f in sorted(os.listdir(workdir)):
        if f.endswith((".jpg", ".jpeg", ".webp")):
            p = os.path.join(workdir, f)
            if os.path.getsize(p) < 200_000:
                return p
    return None


async def to_jpg(src: str) -> str | None:
    if not FFMPEG:
        return None
    dst = os.path.splitext(src)[0] + "_t.jpg"
    proc = await asyncio.create_subprocess_exec(
        FFMPEG, "-y", "-i", src, "-vf", "scale=320:-2", dst,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
    await proc.wait()
    return dst if proc.returncode == 0 and os.path.isfile(dst) else None


async def send_media(chat_id: int, path: str, kind: str, title: str,
                     reply_to: int | None, thumbnail: str | None) -> dict:
    method = "sendVideo" if kind == "video" else "sendAudio"
    form = aiohttp.FormData()
    form.add_field("chat_id", str(chat_id))
    if reply_to:
        form.add_field("reply_to_message_id", str(reply_to))
    if kind == "video":
        form.add_field("supports_streaming", "true")
        if thumbnail:
            with open(thumbnail, "rb") as tf:
                form.add_field("thumbnail", tf, filename="thumb.jpg",
                               content_type="image/jpeg")
            with open(path, "rb") as f:
                form.add_field("video", f, filename=os.path.basename(path),
                               content_type="video/mp4")
        else:
            with open(path, "rb") as f:
                form.add_field("video", f, filename=os.path.basename(path),
                               content_type="video/mp4")
    else:
        form.add_field("title", title[:60] or "TikTok audio")
        with open(path, "rb") as f:
            form.add_field("audio", f, filename=os.path.basename(path),
                           content_type="audio/mpeg")
    try:
        async with session.post(
            f"{API}/{method}", data=form,
            timeout=aiohttp.ClientTimeout(total=300)) as r:
            return await r.json(content_type=None)
    except Exception as e:
        return {"ok": False, "description": f"Ошибка сети: {e}"}


async def send_document(chat_id: int, path: str, reply_to: int | None) -> dict:
    form = aiohttp.FormData()
    form.add_field("chat_id", str(chat_id))
    if reply_to:
        form.add_field("reply_to_message_id", str(reply_to))
    with open(path, "rb") as f:
        form.add_field("document", f, filename=os.path.basename(path))
    try:
        async with session.post(
            f"{API}/sendDocument", data=form,
            timeout=aiohttp.ClientTimeout(total=300)) as r:
            return await r.json(content_type=None)
    except Exception as e:
        return {"ok": False, "description": f"Ошибка сети: {e}"}


def register_link(path: str, name: str) -> str | None:
    token = hashlib.sha256(f"{path}{random.random()}".encode()).hexdigest()[:24]
    db_exec("INSERT INTO links (token, path, name, created) VALUES (?,?,?,?)",
            (token, path, name, int(time.time())))
    return f"{PUBLIC_URL}/f/{token}/{quote(name)}"


async def do_download(token: str, choice: str) -> None:
    ctx = PENDING.get(token)
    if not ctx:
        return
    chat_id = ctx["chat_id"]
    reply_to = ctx["reply_to"]
    info = ctx["info"]
    url = ctx["url"]
    fragment = ctx["fragment"]
    menu_msg_id = ctx["menu_msg_id"]
    label = label_for(choice)

    try:
        ACTIVE_PER_CHAT[chat_id] = ACTIVE_PER_CHAT.get(chat_id, 0) + 1
        await send_chat_action(chat_id, "upload_video")
        workdir = make_workdir()
        args = [
            "-o", os.path.join(workdir, "%(title).70B.%(ext)s"),
            "--newline",
            "--progress-template", "PROG %(progress._percent_str)s %(progress._speed_str)s ETA %(progress._eta_str)s",
            "--no-warnings",
        ]
        if choice.startswith("a"):
            if FFMPEG:
                args += ["-x", "--audio-format", "mp3",
                         "--audio-quality", f"{choice[1:]}K"]
                kind = "audio"
            else:
                args += ["-f", "ba/b"]
                kind = "audio_raw"
        else:
            height = None if choice == "best" else int(choice[1:])
            args += ["-f", format_for(height)]
            kind = "video"
            if FFMPEG:
                args += ["--write-thumbnail"]
        if fragment:
            args += ["--download-sections", f"*{fragment[0]}-{fragment[1]}",
                     "--force-keyframes-at-cuts"]

        reporter = ProgressReporter(chat_id, menu_msg_id, label)
        rc, _, err = await run_ytdlp(args + [url], on_progress=reporter)

        if rc != 0:
            reason = short_reason(err) if err else ("таймаут" if rc is None else "yt-dlp вернул ошибку")
            log.error(f"yt-dlp ошибка: {err[-1500:] if err else 'timeout'}")
            await edit_text(chat_id, menu_msg_id,
                            f"❌ Не получилось скачать ({label}).\nПричина: <code>{html.escape(reason[-250:])}</code>")
            return

        path = pick_file(workdir)
        if not path:
            await edit_text(chat_id, menu_msg_id,
                            "❌ yt-dlp отработал, но файл не появился. Пришли ссылку ещё раз.")
            return

        size_mb = os.path.getsize(path) / 1024 / 1024
        limit = MAX_AUDIO_MB if kind.startswith("audio") else MAX_VIDEO_MB
        if size_mb > limit:
            link = register_link(path, os.path.basename(path)) if PUBLIC_URL else None
            extra = f"\nПрямая ссылка (24 ч): {link}" if link else \
                f"\nЗадай PUBLIC_URL в .env — тогда большие файлы будут уезжать ссылкой."
            await edit_text(chat_id, menu_msg_id,
                            f"⚠️ Файл весит {size_mb:.1f} МБ — больше лимита Telegram ({limit} МБ).{extra}")
            return

        title = (info.get("title") or "TikTok").strip()
        if kind == "video":
            thumbnail = pick_thumbnail(workdir)
            if thumbnail and thumbnail.endswith(".webp"):
                thumbnail = await to_jpg(thumbnail) or thumbnail
        else:
            thumbnail = None

        result = await send_media(chat_id, path, kind, title, reply_to, thumbnail)
        if not result.get("ok"):
            method = "sendVideo" if kind == "video" else "sendAudio"
            log.warning(f"{method} не удался: {result.get('description')}")
            result = await send_document(chat_id, path, reply_to)

        if result.get("ok"):
            db_exec(
                "INSERT INTO stats (ts, chat_id, kind, quality, size_mb) VALUES (?,?,?,?,?)",
                (int(time.time()), chat_id, kind, label, round(size_mb, 2)))
            note = "Аудио из TikTok скачано." if kind.startswith("audio") else \
                "Видео из TikTok скачано."
            await edit_text(chat_id, menu_msg_id, f"✅ {note}")
        else:
            link = register_link(path, os.path.basename(path)) if PUBLIC_URL else None
            if link:
                await edit_text(chat_id, menu_msg_id,
                                f"⚠️ Telegram не принял файл. Прямая ссылка (24 ч):\n{link}")
            else:
                await edit_text(chat_id, menu_msg_id,
                                "⚠️ Telegram не принял файл (слишком большой?). "
                                "Задай PUBLIC_URL в .env — будем отдавать ссылкой.")

    finally:
        ACTIVE_PER_CHAT[chat_id] = max(0, ACTIVE_PER_CHAT.get(chat_id, 1) - 1)


# def cleanup_workdir(workdir: str) -> None:
#     ...

# ---------- Обработка апдейтов ----------

HELP_TEXT = (
    "🤖 <b>Бот для скачивания из TikTok</b>\n\n"
    "Просто пришли ссылку на видео — покажу доступное качество, "
    "а по кнопкам можно забрать видео или аудио (MP3).\n\n"
    "• <b>Фрагмент:</b> пришли ссылку и интервал: <code>ссылка 1:20-2:05</code>\n"
    "• <b>Несколько ссылок:</b> до 5 в одном сообщении\n"
    "• /stats — моя статистика скачиваний\n\n"
    "Поддерживается только TikTok."
)


async def cmd_stats(chat_id: int) -> None:
    total, size = db_query(
        "SELECT COUNT(*), COALESCE(SUM(size_mb),0) FROM stats")[0]
    audio, audio_mb = db_query(
        "SELECT COUNT(*), COALESCE(SUM(size_mb),0) FROM stats WHERE kind LIKE 'audio%'")[0]
    video, video_mb = db_query(
        "SELECT COUNT(*), COALESCE(SUM(size_mb),0) FROM stats WHERE kind = 'video'")[0]
    text = (
        f"📊 <b>Статистика бота</b>\n\n"
        f"Всего скачано: <b>{total}</b> файлов, {size:.1f} МБ\n"
        f"🎬 Видео: {video} ({video_mb:.1f} МБ)\n"
        f"🎵 Аудио: {audio} ({audio_mb:.1f} МБ)")
    await send_message(chat_id, text)


async def process_url(chat_id: int, url: str, reply_to: int | None,
                      fragment: tuple[str, str] | None = None) -> None:
    if not rate_ok(chat_id):
        await send_message(chat_id,
                           f"Лимит {DOWNLOADS_PER_HOUR} скачиваний в час на человека. Попробуй позже 🙂",
                           reply_to=reply_to)
        return

    info, err = await fetch_info(url)
    if info is None:
        await send_message(chat_id,
                           f"Не удалось получить информацию о видео.\nПричина: <code>{html.escape(err[:250])}</code>",
                           reply_to=reply_to)
        return

    title = (info.get("title") or "Без названия").strip()
    heights = heights_of(info)
    dur = info.get("duration") or 0
    token = hashlib.sha256(f"{url}{time.time()}{random.random()}".encode()).hexdigest()[:16]
    menu = fix_menu_tokens(build_menu(info), token)
    kb_caption = " с обложкой" if FFMPEG else ""

    msg = await send_message(
        chat_id,
        f"🎬 <b>{html.escape(title[:120])}</b>\n"
        f"Высоты: {', '.join(str(h) + 'p' for h in sorted(heights, reverse=True)) or '—'}"
        + (f" · {dur // 60}:{dur % 60:02d}" if dur else "")
        + (f"\n\nРежу фрагмент {fragment[0]}–{fragment[1]}" if fragment else "")
        + f"\n\nВыбери качество или формат{kb_caption}:",
        reply_to=reply_to,
        keyboard=menu,
    )
    if not msg.get("ok"):
        log.warning(f"sendMessage (меню) не удался: {msg.get('description')}")
        return

    PENDING[token] = {
        "born": time.monotonic(),
        "chat_id": chat_id,
        "reply_to": reply_to,
        "info": info,
        "url": url,
        "fragment": fragment,
        "menu_msg_id": msg["result"]["message_id"],
    }


async def on_callback(cq: dict) -> None:
    data = cq.get("data") or ""
    if not data.startswith("q|"):
        return
    _, token, choice = data.split("|", 2)
    chat_id = cq["message"]["chat"]["id"]
    message_id = cq["message"]["message_id"]

    ctx = PENDING.get(token)
    if not ctx:
        await answer_callback(cq["id"], "Сессия устарела — пришли ссылку заново 🙂")
        return

    if not mark_processed(token, choice):
        await answer_callback(cq["id"], "Этот выбор уже обработан 🙂")
        return

    heights = heights_of(ctx["info"])
    problem = validate_choice(choice, heights)
    if problem:
        await answer_callback(cq["id"], problem, alert=True)
        PROCESSED.remove(f"{token}|{choice}")
        return

    label = label_for(choice)
    ctx["menu_msg_id"] = message_id
    await edit_text(chat_id, message_id, f"⏬ Скачиваю ({label})…")
    asyncio.create_task(do_download(token, choice))
    await answer_callback(cq["id"])


async def handle_update(update: dict) -> None:
    msg = update.get("message")
    if msg:
        chat_id = msg["chat"]["id"]
        text = (msg.get("text") or "").strip()
        if text.startswith("/start"):
            await send_message(
                chat_id,
                "Привет! Пришли ссылку на видео из TikTok — покажу доступное "
                "качество и скачаю без водяного знака. Можно попросить и аудио (MP3) 🙂",
                reply_to=None)
            return
        if text.startswith("/help"):
            await send_message(chat_id, HELP_TEXT)
            return
        if text.startswith("/stats"):
            await cmd_stats(chat_id)
            return

        urls = [u for u in extract_urls(text) if is_tiktok(u)]
        if not urls:
            if extract_urls(text):
                await send_message(chat_id,
                                   "Я работаю только с TikTok. Пришли ссылку на видео оттуда 🙂")
            elif text:
                await send_message(chat_id, "Пришли, пожалуйста, ссылку на видео из TikTok 🙂")
            return

        fragment = parse_fragment(text)
        to_process = urls[:MAX_BATCH]
        if len(to_process) < len(urls):
            await send_message(chat_id, f"Беру первые {MAX_BATCH} ссылок из сообщения.")
        if len(to_process) > 1:
            await send_message(chat_id, f"Качаю {len(to_process)} ссылки параллельно — минуточку.")
        if ACTIVE_PER_CHAT.get(chat_id, 0) + len(to_process) > 10:
            await send_message(chat_id, "Слишком много активных скачиваний — подожди, пока закончатся текущие 🙂")
            return
        for u in to_process:
            asyncio.create_task(process_url(chat_id, u, msg.get("message_id"), fragment))
        return

    cq = update.get("callback_query")
    if cq:
        asyncio.create_task(on_callback(cq))


# ---------- Поллер / вебхук ----------


async def poller() -> None:
    offset = 0
    log.info("Начинаю long polling")
    while True:
        try:
            data = await tg(
                "getUpdates",
                {"offset": offset, "timeout": 30,
                 "allowed_updates": ["message", "callback_query"]},
                timeout=40)
            if not data.get("ok"):
                log.error(f"getUpdates: {data.get('description')}")
                await asyncio.sleep(3)
                continue
            for update in data.get("result", []):
                offset = max(offset, update["update_id"] + 1)
                asyncio.create_task(handle_update(update))
        except Exception as e:
            log.exception(f"Ошибка в поллере: {e}")
            await asyncio.sleep(3)


async def webhook_handler(request: web.Request) -> web.Response:
    if request.headers.get("X-Telegram-Bot-Api-Secret-Token") != WEBHOOK_SECRET:
        return web.Response(status=403, text="forbidden")
    try:
        update = await request.json()
        asyncio.create_task(handle_update(update))
    except Exception:
        log.exception("webhook: ошибка разбора апдейта")
    return web.json_response({"ok": True})


async def serve_file(request: web.Request) -> web.StreamResponse:
    token = request.match_info["token"]
    rows = db_query("SELECT path, name, created FROM links WHERE token = ?", (token,))
    if not rows:
        return web.Response(status=404, text="Ссылка не найдена или устарела")
    path, name, created = rows[0]
    if time.time() - created > 86400 or not os.path.isfile(path):
        return web.Response(status=410, text="Файл больше не доступен (24 часа истекли)")
    return web.FileResponse(path, headers={
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"})


async def health(request: web.Request) -> web.Response:
    return web.json_response({"ok": True})


# ---------- Чистка ----------


def _disk_usage_mb() -> float:
    total = 0
    for root, _, files in os.walk(TMP_DIR):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total / 1024 / 1024


def delete_old_files(max_age_hours: float = 24.0, cache_quota_mb: int = MAX_CACHE_MB) -> None:
    now = time.time()
    entries = []
    for root, _, files in os.walk(TMP_DIR):
        for f in files:
            p = os.path.join(root, f)
            try:
                st = os.stat(p)
            except OSError:
                continue
            entries.append((st.st_mtime, st.st_size, p))
    for mtime, _, p in entries:
        if now - mtime > max_age_hours * 3600:
            try:
                os.remove(p)
                db_exec("DELETE FROM links WHERE path = ?", (p,))
            except OSError:
                pass
    # Квота диска: удаляем самые старые, пока не влезем
    remaining = [e for e in entries if now - e[0] <= max_age_hours * 3600]
    remaining.sort()
    total_mb = sum(s for _, s, _ in remaining) / 1024 / 1024
    for mtime, size, p in remaining:
        if total_mb <= cache_quota_mb:
            break
        try:
            os.remove(p)
            db_exec("DELETE FROM links WHERE path = ?", (p,))
            total_mb -= size / 1024 / 1024
        except OSError:
            pass
    # Хвосты служебных структур
    cutoff = time.monotonic() - 3600
    for token in [t for t, c in list(PENDING.items())
                  if time.monotonic() - c.get("born", 0) > 3600]:
        PENDING.pop(token, None)
async def cleanup_loop() -> None:
    while True:
        await asyncio.sleep(3600)
        try:
            delete_old_files()
            log.info(f"Чистка кэша: {_disk_usage_mb():.1f} МБ занято")
        except Exception:
            log.exception("Чистка кэша упала")


# ---------- Запуск ----------


async def main() -> None:
    global session
    session = aiohttp.ClientSession()

    me = await tg("getMe", timeout=15)
    if not me.get("ok"):
        print(f"ОШИБКА: токен не работает: {me.get('description')}")
        await session.close()
        sys.exit(1)
    username = me["result"]["username"]
    log.info(f"Бот @{username} запущен (TikTok-only)")

    await tg("setMyCommands", {"commands": [
        {"command": "start", "description": "Начать работу"},
        {"command": "help", "description": "Что умеет бот"},
        {"command": "stats", "description": "Статистика скачиваний"},
    ]})

    port = int(os.getenv("SERVER_PORT") or os.getenv("WEB_PORT") or "8080")
    app = web.Application(client_max_size=1 * 1024 * 1024)
    app.router.add_get("/health", health)
    app.router.add_get("/f/{token}/{name}", serve_file)
    if WEBHOOK_URL:
        app.router.add_post("/webhook", webhook_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    log.info(f"Веб-сервер слушает порт {port}")

    cleanup_task = asyncio.create_task(cleanup_loop())

    try:
        if WEBHOOK_URL:
            await tg("deleteWebhook", {"drop_pending_updates": False})
            ok = await tg("setWebhook", {
                "url": WEBHOOK_URL,
                "secret_token": WEBHOOK_SECRET,
                "allowed_updates": ["message", "callback_query"],
            })
            if ok.get("ok"):
                log.info(f"Вебхук установлен: {WEBHOOK_URL}")
                while True:
                    await asyncio.sleep(3600)
            else:
                log.error(f"setWebhook не удался: {ok.get('description')} — перехожу на polling")
        else:
            await tg("deleteWebhook", {"drop_pending_updates": False})
            await poller()
    finally:
        cleanup_task.cancel()
        await runner.cleanup()
        await session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("Остановка")
