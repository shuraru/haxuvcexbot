#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
dl-bot — Telegram-бот для скачивания видео с TikTok (только TikTok).
Серверная сборка: systemd / Docker, вебхук или long polling.

Возможности:
  - выбор качества из реальных форматов видео (кнопки строятся по факту)
  - аудио mp3 (128/192/320) через ffmpeg, без ffmpeg — m4a копированием потока
  - вырезка фрагментов:  ссылка 1:20-2:05
  - плейлисты по номеру: ссылка #3  или  #3-5
  - до 5 ссылок одним сообщением
  - живой прогресс скачивания в сообщении
  - обложка-превью у видео и аудио
  - статистика /stats (SQLite)
  - лимит скачиваний на пользователя в час, квота диска на кэш
  - прямые ссылки на файлы на 24 часа (PUBLIC_URL)
"""

import asyncio
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import sys
import time
from pathlib import Path

import aiohttp
from aiohttp import web

# ----------------------------------------------------------------------------
# Конфигурация: переменные окружения + .env рядом с кодом (если есть)
# ----------------------------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent


def load_dotenv(path: Path) -> None:
    """Простой парсер .env — без внешних зависимостей."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


load_dotenv(BASE_DIR / ".env")

TOKEN = os.environ.get("MAIN_BOT_TOKEN", "").strip()
if not TOKEN:
    sys.exit("MAIN_BOT_TOKEN не задан. Укажи его в .env рядом с video_bot.py")

WEBHOOK_URL = os.environ.get("WEBHOOK_URL", "").strip() or None
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "").strip() or None
PUBLIC_URL = os.environ.get("PUBLIC_URL", "").strip().rstrip("/") or None
PORT = int(os.environ.get("PORT", "8080"))
LISTEN_HOST = os.environ.get("LISTEN_HOST", "0.0.0.0")

COOKIES_FILE = os.environ.get("COOKIES_FILE", "").strip() or None
MAX_CACHE_MB = int(os.environ.get("MAX_CACHE_MB", "1000"))
DOWNLOADS_PER_HOUR = int(os.environ.get("DOWNLOADS_PER_HOUR", "10"))
MAX_LINKS_PER_MESSAGE = int(os.environ.get("MAX_LINKS_PER_MESSAGE", "5"))

TMP_DIR = Path(os.environ.get("TMP_DIR", "/tmp/dlbot"))
LINKS_DIR = TMP_DIR / "links"
DB_PATH = Path(os.environ.get("DB_PATH", str(BASE_DIR / "bot.db")))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("dl-bot")

API = f"https://api.telegram.org/bot{TOKEN}"

# ----------------------------------------------------------------------------
# Ограничения Telegram
# ----------------------------------------------------------------------------

VIDEO_LIMIT_HD = 100 * 1024 * 1024      # 1080p и выше
VIDEO_LIMIT_SD = 50 * 1024 * 1024       # всё ниже 1080p
AUDIO_LIMIT = 30 * 1024 * 1024
THUMB_LIMIT = 200 * 1024

JOBS_TTL = 3 * 3600                     # жизнь задачи (и её кнопок), сек
LINK_TTL = 24 * 3600                    # жизнь прямых ссылок, сек

# ----------------------------------------------------------------------------
# Фильтр платформы: только TikTok
# ----------------------------------------------------------------------------

TIKTOK_HOSTS = {"tiktok.com"}

URL_RE = re.compile(
    r"(?:https?://)?(?:www\.)?"
    r"(?:vm\.|vt\.)?tiktok\.com/\S+",
    re.IGNORECASE,
)


SUBDOMAIN_PREFIXES = ("www.", "vm.", "vt.", "m.")


def normalize_url(raw: str):
    url = raw.strip().strip(").,;")
    if not re.match(r"^https?://", url, re.IGNORECASE):
        url = "https://" + url
    try:
        host = url.split("/", 3)[2].lower()
    except IndexError:
        return None
    changed = True
    while changed:
        changed = False
        for p in SUBDOMAIN_PREFIXES:
            if host.startswith(p):
                host = host[len(p):]
                changed = True
    if host not in TIKTOK_HOSTS:
        return None
    return url


def extract_tiktok_urls(text: str) -> list:
    urls, seen = [], set()
    for raw in URL_RE.findall(text or ""):
        url = normalize_url(raw)
        if url and url not in seen:
            seen.add(url)
            urls.append(url)
    return urls


# ----------------------------------------------------------------------------
# Разбор фрагментов и плейлистов
# ----------------------------------------------------------------------------

FRAGMENT_RE = re.compile(
    r"\b(\d{1,2}:\d{2}(?::\d{2})?)\s*[-\u2014\u2013]\s*(\d{1,2}:\d{2}(?::\d{2})?)\b"
)
PLAYLIST_RE = re.compile(r"#(\d{1,3}(?:-\d{1,3})?)\b")


def ts_to_seconds(ts: str) -> int:
    parts = [int(p) for p in ts.split(":")]
    if len(parts) == 2:
        return parts[0] * 60 + parts[1]
    return parts[0] * 3600 + parts[1] * 60 + parts[2]


def parse_fragment(text: str):
    m = FRAGMENT_RE.search(text)
    if not m:
        return None
    a, b = ts_to_seconds(m.group(1)), ts_to_seconds(m.group(2))
    if a >= b:
        return None
    return a, b


def fmt_ts(sec: int) -> str:
    return f"{sec // 3600:02d}:{(sec % 3600) // 60:02d}:{sec % 60:02d}"


def parse_playlist(text: str):
    m = PLAYLIST_RE.search(text)
    return m.group(1) if m else None

# ----------------------------------------------------------------------------
# База данных: статистика
# ----------------------------------------------------------------------------

DB = sqlite3.connect(str(DB_PATH), check_same_thread=False)
DB.execute(
    "CREATE TABLE IF NOT EXISTS downloads ("
    " user_id INTEGER, chat_id INTEGER, platform TEXT, kind TEXT,"
    " quality TEXT, bytes INTEGER, ts REAL)"
)
DB.execute(
    "CREATE TABLE IF NOT EXISTS users (user_id INTEGER PRIMARY KEY, first_seen REAL)"
)
DB.commit()


def record_download(user_id, chat_id, kind, quality, nbytes):
    DB.execute(
        "INSERT INTO downloads VALUES (?,?,?,?,?,?,?)",
        (user_id, chat_id, "tiktok", kind, quality, nbytes, time.time()),
    )
    DB.commit()


def user_hour_count(user_id: int) -> int:
    row = DB.execute(
        "SELECT COUNT(*) FROM downloads WHERE user_id=? AND ts>?",
        (user_id, time.time() - 3600),
    ).fetchone()
    return row[0] if row else 0


def stats_text() -> str:
    total = DB.execute("SELECT COUNT(*), COALESCE(SUM(bytes),0) FROM downloads").fetchone()
    users = DB.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    rows = DB.execute(
        "SELECT kind, COUNT(*) FROM downloads GROUP BY kind ORDER BY COUNT(*) DESC"
    ).fetchall()
    lines = [
        "\U0001F4CA Статистика бота",
        f"Всего скачано: {total[0]} ({total[1] / 1024 / 1024:.1f} МБ)",
        f"Пользователей: {users}",
    ]
    for kind, cnt in rows:
        lines.append(f"\u2022 {kind}: {cnt}")
    return "\n".join(lines)

# ----------------------------------------------------------------------------
# Внешние процессы: yt-dlp
# ----------------------------------------------------------------------------


def base_ytdlp_args() -> list:
    args = ["yt-dlp", "--no-warnings"]
    if COOKIES_FILE:
        args += ["--cookies", COOKIES_FILE]
    return args


async def run_ytdlp(args: list, timeout: float):
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError:
        raise RuntimeError("yt-dlp не найден в системе — установи его: pip install yt-dlp")
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        raise RuntimeError("yt-dlp не ответил за отведённое время, попробуй ещё раз")
    return (proc.returncode or 0,
            out.decode("utf-8", "replace"),
            err.decode("utf-8", "replace"))


async def fetch_info(url: str) -> dict:
    args = base_ytdlp_args() + [
        "--no-playlist", "--dump-single-json", "--skip-download", url,
    ]
    code, out, err = await run_ytdlp(args, timeout=90)
    if code != 0 or not out.strip():
        raise RuntimeError(short_err(err))
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        raise RuntimeError("Не смог разобрать ответ yt-dlp, попробуй ещё раз")


def short_err(stderr: str) -> str:
    lines = [l for l in stderr.strip().splitlines() if l.strip()]
    if not lines:
        return "yt-dlp вернул пустую ошибку"
    last = lines[-1]
    for marker in ("ERROR:", "Sign in to confirm", "not available", "private video"):
        if marker.lower() in last.lower():
            return last.strip()
    return last.strip()[:300]

# ----------------------------------------------------------------------------
# Задачи скачивания (в памяти) и защита от двойных нажатий
# ----------------------------------------------------------------------------

jobs: dict = {}
processed_callbacks: set = set()


def new_job(url: str, meta: dict) -> str:
    job_id = secrets.token_hex(4)
    jobs[job_id] = {
        "url": url,
        "title": meta.get("title") or "video",
        "heights": meta["heights"],
        "fragment": meta.get("fragment"),
        "playlist": meta.get("playlist"),
        "created": time.time(),
    }
    return job_id


def cleanup_jobs():
    now = time.time()
    stale = [jid for jid, j in jobs.items() if now - j["created"] > JOBS_TTL]
    for jid in stale:
        jobs.pop(jid, None)
    if len(processed_callbacks) > 5000:
        processed_callbacks.clear()

# ----------------------------------------------------------------------------
# Telegram API
# ----------------------------------------------------------------------------

session = None  # aiohttp.ClientSession


async def tg(method: str, payload: dict, timeout: float = 35) -> dict:
    async with session.post(
        f"{API}/{method}", json=payload,
        timeout=aiohttp.ClientTimeout(total=timeout),
    ) as resp:
        data = await resp.json(content_type=None)
    if not data.get("ok"):
        desc = data.get("description", "?")
        if "message is not modified" not in desc:
            log.warning("Telegram %s: %s", method, desc)
    return data


async def send(chat_id, text, keyboard=None):
    payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML"}
    if keyboard is not None:
        payload["reply_markup"] = keyboard
    return await tg("sendMessage", payload)


async def answer_cb(cb_id, text=None, alert=False):
    payload = {"callback_query_id": cb_id}
    if text:
        payload["text"] = text
        payload["show_alert"] = alert
    await tg("answerCallbackQuery", payload, timeout=15)

# ----------------------------------------------------------------------------
# Форматы и меню качества
# ----------------------------------------------------------------------------


def collect_heights(info: dict) -> list:
    heights = set()
    for f in info.get("formats") or []:
        h = f.get("height")
        if h and f.get("vcodec") not in (None, "none"):
            heights.add(int(h))
    return sorted(heights, reverse=True)


def build_menu(info: dict, job_id: str, has_ffmpeg: bool) -> dict:
    heights = collect_heights(info)
    rows = []
    for h in heights[:5]:
        rows.append([{"text": f"\U0001F3AC {h}p", "callback_data": f"dl:{job_id}:h{h}"}])
    rows.append([{"text": "\u2B50 Лучшее качество", "callback_data": f"dl:{job_id}:best"}])
    if has_ffmpeg:
        rows.append([
            {"text": "\U0001F3B5 MP3 320", "callback_data": f"dl:{job_id}:a320"},
            {"text": "MP3 192", "callback_data": f"dl:{job_id}:a192"},
            {"text": "MP3 128", "callback_data": f"dl:{job_id}:a128"},
        ])
    else:
        rows.append([{"text": "\U0001F3B5 Аудио (m4a)", "callback_data": f"dl:{job_id}:aorig"}])
    return {"inline_keyboard": rows}

# ----------------------------------------------------------------------------
# Построение команды yt-dlp для скачивания
# ----------------------------------------------------------------------------


def build_download_cmd(job: dict, choice: str, outdir: Path):
    """Возвращает (список аргументов, kind, описание качества).

    URL всегда идёт последним аргументом после "--" — и проверяется
    на непустоту ДО запуска (защита от ошибки "at least one URL").
    """
    if not job.get("url"):
        raise ValueError("empty url")

    args = base_ytdlp_args() + [
        "--no-playlist",
        "--newline",
        "--windows-filenames",
        "--no-mtime",
        "-P", str(outdir),
    ]
    if job.get("playlist"):
        args += ["--playlist-items", job["playlist"]]
    if job.get("fragment"):
        a, b = job["fragment"]
        args += [
            "--download-sections", f"*{fmt_ts(a)}-{fmt_ts(b)}",
            "--force-keyframes-at-cuts",
        ]

    if choice.startswith("h") and choice[1:].isdigit():
        height = int(choice[1:])
        args += [
            "-f", f"bv*[height<={height}]+ba/b[height<={height}]/b",
            "--merge-output-format", "mp4",
            "-o", "%(title).80s.%(ext)s",
        ]
        kind, quality = "video", f"{height}p"
    elif choice == "best":
        args += [
            "-f", "bv*+ba/b",
            "--merge-output-format", "mp4",
            "-o", "%(title).80s.%(ext)s",
        ]
        kind, quality = "video", "best"
    elif choice in ("a320", "a192", "a128"):
        bitrate = choice[1:]
        args += [
            "-f", "bestaudio/best",
            "-x", "--audio-format", "mp3", "--audio-quality", f"{bitrate}K",
            "-o", "%(title).80s.%(ext)s",
        ]
        kind, quality = "audio", f"mp3 {bitrate}"
    elif choice == "aorig":
        args += [
            "-f", "bestaudio[ext=m4a]/bestaudio/best",
            "-o", "%(title).80s.%(ext)s",
        ]
        kind, quality = "audio", "m4a"
    else:
        raise ValueError(choice)

    args += ["--", job["url"]]
    return args, kind, quality


def limit_for(kind: str, quality: str) -> int:
    if kind == "audio":
        return AUDIO_LIMIT
    try:
        return VIDEO_LIMIT_HD if int(quality[:-1]) >= 1080 else VIDEO_LIMIT_SD
    except ValueError:
        return VIDEO_LIMIT_SD

# ----------------------------------------------------------------------------
# Прогресс скачивания
# ----------------------------------------------------------------------------

PROG_RE = re.compile(r"PROG:\s*([\d.]+)%\|(.+)")


async def pump_progress(proc, chat_id, msg_id, label):
    last_edit = 0.0
    last_text = ""
    async for raw in proc.stdout:
        line = raw.decode("utf-8", "replace").strip()
        m = PROG_RE.search(line)
        if not m:
            continue
        now = time.time()
        pct = float(m.group(1))
        speed = m.group(2).strip()
        text = f"\u23EC {label}: {pct:.0f}% \u00B7 {speed}"
        if now - last_edit >= 3.0 and text != last_text:
            last_edit, last_text = now, text
            await tg("editMessageText", {
                "chat_id": chat_id, "message_id": msg_id, "text": text,
            })

# ----------------------------------------------------------------------------
# Файлы, ссылки, кэш
# ----------------------------------------------------------------------------

HAS_FFMPEG = shutil.which("ffmpeg") is not None
link_index: dict = {}


def find_output(d: Path):
    """(основной файл, обложка)"""
    files = [p for p in d.iterdir() if p.is_file()]
    thumb_exts = (".jpg", ".jpeg", ".png", ".webp")
    media = [p for p in files if p.suffix.lower() not in thumb_exts]
    thumbs = [p for p in files if p.suffix.lower() in thumb_exts]
    media.sort(key=lambda p: p.stat().st_size, reverse=True)
    thumbs.sort(key=lambda p: p.stat().st_size, reverse=True)
    return (media[0] if media else None), (thumbs[0] if thumbs else None)


def human(nbytes: int) -> str:
    return f"{nbytes / 1024 / 1024:.1f} МБ"


async def send_file(chat_id, path: Path, kind: str, thumb, caption: str) -> bool:
    """Отправка файла через multipart. Возвращает True при успехе."""
    if kind == "video":
        method, field = "sendVideo", "video"
    else:
        method, field = "sendAudio", "audio"
    form = aiohttp.FormData()
    form.add_field("chat_id", str(chat_id))
    form.add_field("caption", caption[:1024])
    form.add_field("parse_mode", "HTML")
    if thumb and thumb.stat().st_size <= THUMB_LIMIT:
        form.add_field("thumbnail", thumb.read_bytes(), filename=thumb.name,
                       content_type="image/jpeg")
    form.add_field(field, path.read_bytes(), filename=path.name,
                   content_type="application/octet-stream")
    try:
        async with session.post(f"{API}/{method}", data=form,
                                timeout=aiohttp.ClientTimeout(total=300)) as resp:
            data = await resp.json(content_type=None)
        return bool(data.get("ok"))
    except Exception as e:
        log.warning("send_file: %s", e)
        return False


def register_link(path: Path):
    if not PUBLIC_URL:
        return None
    token = secrets.token_urlsafe(12)
    LINKS_DIR.mkdir(parents=True, exist_ok=True)
    dest = LINKS_DIR / f"{token}{path.suffix}"
    shutil.copy2(path, dest)
    link_index[token] = {"path": dest, "name": path.name,
                         "expires": time.time() + LINK_TTL}
    return f"{PUBLIC_URL}/f/{token}/{path.name}"


def cleanup_links():
    now = time.time()
    for token in [t for t, v in link_index.items() if v["expires"] < now]:
        v = link_index.pop(token)
        try:
            v["path"].unlink(missing_ok=True)
        except OSError:
            pass


def cleanup_cache():
    """Чистит временные папки задач и следит за квотой LINKS_DIR."""
    cleanup_links()
    if TMP_DIR.exists():
        for d in TMP_DIR.iterdir():
            if d.is_dir() and d.name.startswith("job_") \
                    and time.time() - d.stat().st_mtime > 6 * 3600:
                shutil.rmtree(d, ignore_errors=True)
    if LINKS_DIR.exists() and MAX_CACHE_MB > 0:
        quota = MAX_CACHE_MB * 1024 * 1024
        files = sorted(LINKS_DIR.iterdir(), key=lambda p: p.stat().st_mtime)
        total = sum(p.stat().st_size for p in files if p.is_file())
        for p in files:
            if total <= quota:
                break
            link_index.pop(p.stem, None)
            try:
                total -= p.stat().st_size
                p.unlink(missing_ok=True)
            except OSError:
                pass

# ----------------------------------------------------------------------------
# Обработка одной ссылки
# ----------------------------------------------------------------------------


async def handle_url(chat_id, user_id, url, raw_text):
    if user_hour_count(user_id) >= DOWNLOADS_PER_HOUR:
        await send(chat_id, f"\u231B Лимит {DOWNLOADS_PER_HOUR} скачиваний в час исчерпан — попробуй позже.")
        return
    meta_note = ""
    fragment = parse_fragment(raw_text)
    playlist = parse_playlist(raw_text)
    if fragment:
        a, b = fragment
        meta_note += f"\u2702\uFE0F Фрагмент {fmt_ts(a)}\u2013{fmt_ts(b)}\n"
    if playlist:
        meta_note += f"\U0001F4CB Позиция плейлиста: {playlist}\n"
    notice = await send(chat_id, f"\U0001F50E Смотрю видео\u2026\n{meta_note}")
    notice_id = (notice.get("result") or {}).get("message_id")

    try:
        info = await fetch_info(url)
    except RuntimeError as e:
        await edit_or_send(chat_id, notice_id, f"\u274C {e}")
        return

    if info.get("_type") == "playlist" and not playlist:
        n = info.get("playlist_count") or len(info.get("entries") or [])
        await edit_or_send(
            chat_id, notice_id,
            f"Это плейлист из {n} видео. Укажи номер: <code>{url} #1</code> или <code>#1-3</code>",
        )
        return
    if info.get("_type") == "playlist":
        entries = info.get("entries") or []
        try:
            first = int(str(playlist).split("-")[0])
            info = entries[first - 1] if 0 < first <= len(entries) else {}
        except (ValueError, IndexError):
            info = {}

    title = (info.get("title") or "видео").strip()
    heights = collect_heights(info)
    if not heights:
        await edit_or_send(chat_id, notice_id,
                           "\u274C Не нашёл видеоформаты у этого ролика. Возможно, он защищён или удалён.")
        return
    job_id = new_job(url, {
        "title": title, "heights": heights,
        "fragment": fragment, "playlist": playlist,
    })
    top = ", ".join(f"{h}p" for h in heights[:5])
    has_ffmpeg = shutil.which("ffmpeg") is not None
    await edit_or_send(
        chat_id, notice_id,
        f"\U0001F3AC <b>{title[:80]}</b>\nДоступно: {top}\nВыбирай качество:",
        keyboard=build_menu(info, job_id, has_ffmpeg),
    )


async def edit_or_send(chat_id, msg_id, text, keyboard=None):
    payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML"}
    if keyboard is not None:
        payload["reply_markup"] = keyboard
    if msg_id:
        payload["message_id"] = msg_id
        data = await tg("editMessageText", payload)
        if data.get("ok"):
            return
        payload.pop("message_id")
    await tg("sendMessage", payload)


async def process_download(chat_id, user_id, job_id, choice):
    job = jobs.get(job_id)
    if not job:
        await send(chat_id, "\U0001F550 Задача устарела — отправь ссылку заново.")
        return
    if not job.get("url"):
        await send(chat_id, "\u274C Внутренняя ошибка: потерялась ссылка. Отправь её заново.")
        return
    if choice.startswith("h") and choice[1:].isdigit():
        if int(choice[1:]) not in job["heights"]:
            avail = ", ".join(f"{h}p" for h in job["heights"][:6])
            await send(chat_id, f"\u274C Качество {choice[1:]}p недоступно у этого видео.\nДоступны: {avail}")
            return
    outdir = TMP_DIR / f"job_{user_id % 1000:02d}_{job_id}"
    shutil.rmtree(outdir, ignore_errors=True)
    outdir.mkdir(parents=True, exist_ok=True)

    try:
        args, kind, quality = build_download_cmd(job, choice, outdir)
    except ValueError:
        await send(chat_id, "\u274C Неизвестный выбор качества — выбери из списка.")
        return

    label = "Аудио" if kind == "audio" else f"Видео {quality}"
    prog = await send(chat_id, f"\u23EC {label}: 0%")
    msg_id = (prog.get("result") or {}).get("message_id")
    t0 = time.time()
    try:
        code, _out, err = await run_ytdlp_progress(args, outdir, chat_id, msg_id, label)
    except RuntimeError as e:
        await edit_or_send(chat_id, msg_id, f"\u274C {e}")
        shutil.rmtree(outdir, ignore_errors=True)
        return
    took = time.time() - t0
    if code != 0:
        await edit_or_send(chat_id, msg_id, f"\u274C yt-dlp ошибка: {short_err(err)}")
        log.error("yt-dlp ошибка: %s", err[-800:])
        shutil.rmtree(outdir, ignore_errors=True)
        return

    path, thumb = find_output(outdir)
    if not path:
        await edit_or_send(chat_id, msg_id, "\u274C Файл не найден после скачивания.")
        shutil.rmtree(outdir, ignore_errors=True)
        return
    size = path.stat().st_size
    limit = limit_for(kind, quality)
    if size > limit and not PUBLIC_URL:
        await edit_or_send(chat_id, msg_id,
                           f"\U0001F4E6 Файл {human(size)} больше лимита Telegram ({human(limit)}).\n"
                           "Задай PUBLIC_URL в .env — тогда бот отдаст прямую ссылку.")
        shutil.rmtree(outdir, ignore_errors=True)
        return

    cap = f"\U0001F3AC <b>{job['title'][:80]}</b>\n{quality} \u00B7 {human(size)} \u00B7 {took:.0f} \u0441"
    ok = await send_file(chat_id, path, kind, thumb, cap)
    link = register_link(path)
    text = f"\u2705 Готово!\n{cap}"
    if link:
        text += f"\n\U0001F517 Прямая ссылка (24 \u0447): {link}"
    await edit_or_send(chat_id, msg_id, text)
    record_download(user_id, chat_id, kind, quality, size)
    shutil.rmtree(outdir, ignore_errors=True)


async def run_ytdlp_progress(args, outdir: Path, chat_id, msg_id, label):
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError:
        raise RuntimeError("yt-dlp не найден в системе — установи его: pip install yt-dlp")
    pump = asyncio.ensure_future(pump_progress(proc, chat_id, msg_id, label))
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=600)
    except asyncio.TimeoutError:
        proc.kill()
        raise RuntimeError("Скачивание шло дольше 10 минут — прервано")
    finally:
        pump.cancel()
    return (proc.returncode or 0,
            out.decode("utf-8", "replace"),
            err.decode("utf-8", "replace"))

# ----------------------------------------------------------------------------
# Обработчики Telegram-событий
# ----------------------------------------------------------------------------

HELP = (
    "Я скачиваю видео с TikTok \U0001F3B5\n\n"
    "Просто пришли ссылку — я покажу доступные качества.\n"
    "\u2022 <code>ссылка 1:20-2:05</code> — вырезать фрагмент\n"
    "\u2022 <code>ссылка #3</code> или <code>#3-5</code> — позиция в плейлисте\n"
    "\u2022 до 5 ссылок одним сообщением\n"
    "\u2022 после файла — кнопки «Другое качество» и «Аудио»\n\n"
    "/stats — статистика"
)

START = (
    "Привет! Кидай ссылку на TikTok \U0001F3B5\n"
    "Я предложу качества и аудио. Справка: /help"
)


async def on_update(update_msg: dict):
    msg = update_msg
    chat_id = msg["chat"]["id"]
    user_id = (msg.get("from") or {}).get("id", 0)
    DB.execute("INSERT OR IGNORE INTO users VALUES (?,?)", (user_id, time.time()))
    DB.commit()
    text = (msg.get("text") or "").strip()

    if text == "/start":
        await send(chat_id, START)
        return
    if text == "/help":
        await send(chat_id, HELP)
        return
    if text == "/stats":
        await send(chat_id, stats_text())
        return
    if not text:
        await send(chat_id, "Пришли ссылку на TikTok \U0001F3B5")
        return

    urls = extract_tiktok_urls(text)
    if not urls:
        await send(chat_id, "\U0001F6AB Я работаю только с TikTok. Пришли ссылку на видео с tiktok.com")
        return
    if len(urls) > MAX_LINKS_PER_MESSAGE:
        urls = urls[:MAX_LINKS_PER_MESSAGE]
        await send(chat_id, f"\u2139\uFE0F Обрабатываю первые {MAX_LINKS_PER_MESSAGE} ссылок.")
    for url in urls:
        await handle_url(chat_id, user_id, url, text)


async def on_callback(cb: dict):
    data = cb.get("data", "")
    cb_id = cb.get("id")
    msg = cb.get("message") or {}
    chat_id = msg.get("chat", {}).get("id")
    user_id = (cb.get("from") or {}).get("id", 0)

    if not data.startswith("dl:"):
        await answer_cb(cb_id)
        return
    parts = data.split(":", 2)
    if len(parts) != 3:
        await answer_cb(cb_id)
        return
    _, job_id, choice = parts
    key = f"{job_id}:{choice}"
    if key in processed_callbacks:
        await answer_cb(cb_id, "Этот выбор уже обработан \U0001F642")
        return
    processed_callbacks.add(key)

    job = jobs.get(job_id)
    if not job:
        await answer_cb(cb_id, "Задача устарела — отправь ссылку заново", alert=True)
        return
    if choice.startswith("h") and choice[1:].isdigit():
        if int(choice[1:]) not in job["heights"]:
            avail = ", ".join(f"{h}p" for h in job["heights"][:6])
            await answer_cb(cb_id, f"Качество {choice[1:]}p недоступно. Доступны: {avail}", alert=True)
            processed_callbacks.discard(key)
            return
    if choice.startswith("a") and choice not in ("a320", "a192", "a128", "aorig"):
        await answer_cb(cb_id, "Неизвестный выбор — выбери из списка.", alert=True)
        processed_callbacks.discard(key)
        return

    # Кнопки умирают: убираем клавиатуру и ставим статус
    label = "Аудио" if choice.startswith("a") else f"Видео {choice[1:]}p"
    try:
        await tg("editMessageText", {
            "chat_id": chat_id, "message_id": msg.get("message_id"),
            "text": f"\u23EC Скачиваю: {label}\u2026",
        })
    except Exception:
        pass
    await answer_cb(cb_id)

    try:
        await process_download(chat_id, user_id, job_id, choice)
    except Exception:
        log.exception("process_download failed")
        await send(chat_id, "\u274C Внутренняя ошибка, попробуй ещё раз.")

# ----------------------------------------------------------------------------
# HTTP-сервер: вебхук + раздача файлов
# ----------------------------------------------------------------------------


async def h_webhook(request: web.Request) -> web.Response:
    if WEBHOOK_SECRET:
        header = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if header != WEBHOOK_SECRET:
            return web.Response(status=403, text="forbidden")
    try:
        update = await request.json()
    except Exception:
        return web.Response(status=400, text="bad json")
    asyncio.ensure_future(dispatch(update))
    return web.Response(text="ok")


async def h_file(request: web.Request) -> web.Response:
    token = request.match_info.get("token", "")
    v = link_index.get(token)
    if not v or v["expires"] < time.time():
        return web.Response(status=404, text="Ссылка устарела или не существует (24 ч)")
    if not v["path"].is_file():
        return web.Response(status=410, text="Файл уже удалён")
    return web.FileResponse(v["path"], headers={
        "Content-Disposition": f'attachment; filename="{v["name"]}"',
    })


async def h_root(request: web.Request) -> web.Response:
    return web.Response(text="dl-bot alive")

# ----------------------------------------------------------------------------
# Диспетчер апдейтов и long polling
# ----------------------------------------------------------------------------


async def dispatch(update: dict):
    try:
        if "callback_query" in update:
            await on_callback(update["callback_query"])
        elif "message" in update:
            await on_update(update["message"])
    except Exception:
        log.exception("dispatch error")


async def long_polling():
    offset = 0
    while True:
        try:
            async with session.get(
                f"{API}/getUpdates",
                params={"offset": offset, "timeout": 30},
                timeout=aiohttp.ClientTimeout(total=40),
            ) as resp:
                data = await resp.json(content_type=None)
            if not data.get("ok"):
                log.warning("getUpdates: %s", data.get("description"))
                await asyncio.sleep(3)
                continue
            for upd in data.get("result", []):
                offset = max(offset, upd["update_id"] + 1)
                await dispatch(upd)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("polling error")
            await asyncio.sleep(3)


async def maintenance_loop():
    while True:
        await asyncio.sleep(3600)
        try:
            cleanup_jobs()
            cleanup_cache()
        except Exception:
            log.exception("maintenance error")

# ----------------------------------------------------------------------------
# Запуск
# ----------------------------------------------------------------------------


async def setup_webhook() -> bool:
    if not WEBHOOK_URL:
        return False
    payload = {"url": WEBHOOK_URL,
               "allowed_updates": ["message", "callback_query"],
               "drop_pending_updates": True}
    if WEBHOOK_SECRET:
        payload["secret_token"] = WEBHOOK_SECRET
    data = await tg("setWebhook", payload)
    ok = bool(data.get("ok"))
    log.info("Вебхук: %s", data.get("description") or ("установлен" if ok else "ошибка"))
    return ok


async def main():
    global session
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    session = aiohttp.ClientSession()
    await setup_webhook()

    app = web.Application()
    app.router.add_post("/webhook", h_webhook)
    app.router.add_get("/f/{token}/{name}", h_file)
    app.router.add_get("/f/{token}", h_file)
    app.router.add_get("/", h_root)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, LISTEN_HOST, PORT)
    await site.start()
    log.info("Веб-сервер слушает порт %d", PORT)

    me = await tg("getMe")
    if me.get("ok"):
        log.info("Бот @%s запущен", me["result"]["username"])

    tasks = [asyncio.create_task(maintenance_loop())]
    if not WEBHOOK_URL:
        await tg("deleteWebhook", {"drop_pending_updates": True})
        log.info("Режим: long polling")
        tasks.append(asyncio.create_task(long_polling()))
    else:
        log.info("Режим: вебхук %s", WEBHOOK_URL)

    await asyncio.gather(*tasks)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("Остановлено вручную")
