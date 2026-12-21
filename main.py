#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Транскрибатор: расшифровка голосовых, аудио и видео в текст.
Чистый aiohttp + faster-whisper, без внешних фреймворков.
Точка входа для Bothost: main.py
"""

import asyncio
import json
import logging
import os
import re
import sqlite3
import tempfile
import time
import uuid
from pathlib import Path

import aiohttp

# ---------- логи ----------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s,%(msecs)03d %(levelname)s %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("transcribe")

# ---------- конфиг ----------
TOKEN = os.getenv("BOT_TOKEN", "")
API = f"https://api.telegram.org/bot{TOKEN}"
SECRET = os.getenv("WEBHOOK_SECRET", "webhook")  # и путь, и секрет
DATA_DIR = Path(os.getenv("DATA_DIR", "./data"))
MODELS_DIR = Path(os.getenv("MODELS_DIR", str(DATA_DIR / "models")))
WHISPER_MODEL = os.getenv("WHISPER_MODEL", "base")
MAX_FILE_MB = int(os.getenv("MAX_FILE_MB", "19"))  # Bot API отдаёт боту файлы до 20 МБ
MAX_DUR_SEC = int(os.getenv("MAX_DURATION_SEC", "1800"))  # полчаса аудио

DATA_DIR.mkdir(parents=True, exist_ok=True)
MODELS_DIR.mkdir(parents=True, exist_ok=True)

LANGS = {"ru", "en", "de", "fr", "es", "it", "uk", "kk", "auto"}

HELP = (
    "🎧 Я расшифровываю голосовые, аудио и видео в текст.\n\n"
    "• Просто отправь голосовое, кружок или аудиофайл\n"
    "• /lang ru — расшифровывать на русском (язык известен заранее)\n"
    "• /lang auto — автоопределение (по умолчанию)\n"
    "• /stats — статистика\n\n"
    "Аудио никуда не отправляется: всё расшифровывается на этом сервере."
)

# ---------- БД ----------
DB_PATH = DATA_DIR / "stats.db"


def db_exec(query: str, params: tuple = ()) -> None:
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute(query, params)
        conn.commit()
    finally:
        conn.close()


def db_one(query: str, params: tuple = ()):
    conn = sqlite3.connect(DB_PATH)
    try:
        return conn.execute(query, params).fetchone()
    finally:
        conn.close()


def init_db() -> None:
    db_exec(
        "CREATE TABLE IF NOT EXISTS jobs ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT,"
        "user_id INTEGER, kind TEXT, duration REAL, work_time REAL, ts INTEGER)"
    )
    db_exec(
        "CREATE TABLE IF NOT EXISTS users ("
        "user_id INTEGER PRIMARY KEY, lang TEXT DEFAULT 'auto', ts INTEGER)"
    )


init_db()


def user_lang(user_id: int) -> str:
    row = db_one("SELECT lang FROM users WHERE user_id=?", (user_id,))
    return (row[0] if row else "auto") or "auto"


def set_user_lang(user_id: int, lang: str) -> None:
    db_exec(
        "INSERT INTO users (user_id, lang, ts) VALUES (?,?,?) "
        "ON CONFLICT(user_id) DO UPDATE SET lang=excluded.lang, ts=excluded.ts",
        (user_id, lang, int(time.time())),
    )


# ---------- Telegram API ----------
session: aiohttp.ClientSession | None = None


async def tg(method: str, payload: dict | None = None, timeout: int = 35) -> dict:
    """Вызов Telegram Bot API. payload можно не передавать."""
    assert session is not None
    async with session.post(
        f"{API}/{method}",
        json=payload or {},
        timeout=aiohttp.ClientTimeout(total=timeout),
    ) as resp:
        data = await resp.json(content_type=None)
    if not data.get("ok"):
        log.error("TG %s ошибка: %s", method, data.get("description"))
    return data


async def send_message(chat_id: int, text: str, reply_to: int | None = None) -> None:
    # Telegram ограничивает сообщение 4096 символами — режем на куски
    for chunk_start in range(0, len(text), 3800):
        chunk = text[chunk_start : chunk_start + 3800]
        payload: dict = {"chat_id": chat_id, "text": chunk}
        if reply_to:
            payload["reply_to_message_id"] = reply_to
        await tg("sendMessage", payload)


async def send_chat_action(chat_id: int, action: str = "typing") -> None:
    try:
        await tg("sendChatAction", {"chat_id": chat_id, "action": action})
    except Exception:
        pass


async def download_file(file_id: str, dest: Path) -> None:
    """Скачивание файла через Bot API: getFile -> file_path -> https url."""
    info = await tg("getFile", {"file_id": file_id}, timeout=30)
    fp = info.get("result", {}).get("file_path")
    if not fp:
        raise RuntimeError("Telegram не отдал file_path (файл слишком большой?)")
    url = f"https://api.telegram.org/file/bot{TOKEN}/{fp}"
    assert session is not None
    async with session.get(url, timeout=aiohttp.ClientTimeout(total=300)) as resp:
        if resp.status != 200:
            raise RuntimeError(f"Не удалось скачать файл: HTTP {resp.status}")
        with open(dest, "wb") as f:
            async for chunk in resp.content.iter_chunked(1 << 16):
                f.write(chunk)


async def send_document(chat_id: int, path: Path) -> None:
    assert session is not None
    form = aiohttp.FormData()
    form.add_field("chat_id", str(chat_id))
    form.add_field("document", path.read_bytes(),
                   filename=path.name, content_type="text/plain")
    async with session.post(f"{API}/sendDocument", data=form) as resp:
        data = await resp.json(content_type=None)
    if not data.get("ok"):
        log.error("sendDocument ошибка: %s", data.get("description"))


# ---------- Whisper ----------
WHISPER = None


def load_model():
    global WHISPER
    if WHISPER is not None:
        return WHISPER
    from faster_whisper import WhisperModel  # noqa: PLC0415 — тяжёлый импорт по требованию

    log.info("Загружаю модель %s...", WHISPER_MODEL)
    WHISPER = WhisperModel(WHISPER_MODEL, device="cpu", compute_type="int8",
                           download_root=str(MODELS_DIR))
    return WHISPER


def fmt_time(sec: float) -> str:
    sec = int(sec)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def run_transcribe(wav_path: str, lang: str) -> tuple[str, str]:
    """Блокирующая расшифровка. Возвращает (текст с таймкодами, длительность)."""
    model = load_model()
    kwargs = {"beam_size": 5}
    if lang and lang != "auto":
        kwargs["language"] = lang
    segments, info = model.transcribe(wav_path, **kwargs)
    duration = info.duration
    parts: list[str] = []
    cur_min = -1
    for seg in segments:
        if seg.end - seg.start >= 60 or int(seg.start // 60) != cur_min:
            parts.append(f"\n[{fmt_time(seg.start)}] ")
            cur_min = int(seg.start // 60)
        parts.append(seg.text.strip() + " ")
    text = "".join(parts).strip()
    if not text:
        text = "Речь не распознана."
    return text, fmt_time(duration)


# ---------- очередь задач ----------
queue: asyncio.Queue = asyncio.Queue(maxsize=8)


async def worker() -> None:
    while True:
        task = await queue.get()
        try:
            await do_job(task)
        except Exception:
            log.exception("Ошибка задачи")
            try:
                await send_message(task["chat_id"], "⚠️ Не смог расшифровать этот файл. Попробуй другой формат или короче запись.")
            except Exception:
                pass
        finally:
            queue.task_done()


async def do_job(task: dict) -> None:
    chat_id, user_id = task["chat_id"], task["user_id"]
    lang = task["lang"]
    tmpdir = Path(tempfile.mkdtemp(prefix="transcribe_"))
    wav = tmpdir / "audio.wav"
    t0 = time.monotonic()
    try:
        await download_file(task["file_id"], tmpdir / "src")
        # конвертация в моно 16к wav
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-y", "-i", str(tmpdir / "src"),
            "-ac", "1", "-ar", "16000", str(wav),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )
        _, err = await proc.communicate()
        if proc.returncode != 0:
            raise RuntimeError(f"ffmpeg: {err.decode(errors='ignore')[:300]}")
        import wave  # noqa: PLC0415

        with wave.open(str(wav), "rb") as w:
            dur = w.getnframes() / w.getframerate()
        if dur < 1:
            await send_message(chat_id, "Файл короче секунды — расшифровывать нечего.")
            return
        if dur > MAX_DUR_SEC:
            await send_message(chat_id, f"Запись длиннее {MAX_DUR_SEC // 60} мин — пока не потяну. Обрежь и пришли снова.")
            return
        await send_message(chat_id, f"⏳ Расшифровываю ~{fmt_time(dur)} аудио, это займёт немного времени…")
        text, dur_str = await asyncio.to_thread(run_transcribe, str(wav), lang)
        work = time.monotonic() - t0
        header = f"🎙 {dur_str} аудио → текст ({task['kind']}):\n\n"
        full = header + text
        await send_message(chat_id, full)
        if len(full) > 3800:
            txt_file = tmpdir / "transcript.txt"
            txt_file.write_text(full, encoding="utf-8")
            await send_document(chat_id, txt_file)
        db_exec(
            "INSERT INTO jobs (user_id, kind, duration, work_time, ts) VALUES (?,?,?,?,?)",
            (user_id, task["kind"], dur, work, int(time.time())),
        )
    finally:
        import shutil  # noqa: PLC0415

        shutil.rmtree(tmpdir, ignore_errors=True)


# ---------- веб-сервер ----------
async def handle_update(update: dict) -> None:
    msg = update.get("message") or update.get("edited_message")
    if not msg:
        return
    chat_id = msg["chat"]["id"]
    user_id = msg.get("from", {}).get("id", 0)
    text = (msg.get("text") or "").strip()

    if text.startswith("/start"):
        await send_message(chat_id, HELP)
        return
    if text.startswith("/lang"):
        arg = text[5:].strip().lower()
        if arg in LANGS:
            set_user_lang(user_id, arg)
            name = "автоопределение" if arg == "auto" else arg
            await send_message(chat_id, f"Язык расшифровки: {name}.")
        else:
            await send_message(chat_id, "Языки: " + ", ".join(sorted(LANGS)) + "\nПример: /lang ru")
        return
    if text.startswith("/stats"):
        row = db_one("SELECT COUNT(*), COALESCE(SUM(duration),0) FROM jobs WHERE user_id=?", (user_id,))
        cnt, mins = row[0], row[1] / 60
        await send_message(chat_id, f"📊 Твои расшифровки: {cnt}, всего {mins:.1f} мин аудио.")
        return
    if text:
        await send_message(chat_id, HELP)
        return

    # медиа
    kind, file_id = None, None
    if "voice" in msg:
        kind, file_id = "голосовое", msg["voice"]["file_id"]
        dur = msg["voice"].get("duration", 0)
    elif "video_note" in msg:
        kind, file_id = "кружок", msg["video_note"]["file_id"]
        dur = msg["video_note"].get("duration", 0)
    elif "audio" in msg:
        kind, file_id = "аудио", msg["audio"]["file_id"]
        dur = msg["audio"].get("duration", 0)
    elif "video" in msg:
        kind, file_id = "видео", msg["video"]["file_id"]
        dur = msg["video"].get("duration", 0)
    elif "document" in msg:
        d = msg["document"]
        if (d.get("mime_type") or "").startswith(("audio/", "video/")):
            kind, file_id, dur = "файл", d["file_id"], d.get("duration", 0) or 0
        else:
            await send_message(chat_id, "Это не аудио/видео — пришли голосовое, кружок, аудио или видео.")
            return
    if not file_id:
        return
    if dur and dur > MAX_DUR_SEC:
        await send_message(chat_id, f"Запись длиннее {MAX_DUR_SEC // 60} мин — пока не потяну.")
        return
    if queue.qsize() >= queue.maxsize:
        await send_message(chat_id, "⚠️ Очередь заполнена, попробуй через пару минут.")
        return
    await send_chat_action(chat_id, "typing")
    task = {"chat_id": chat_id, "user_id": user_id, "kind": kind,
            "file_id": file_id, "lang": user_lang(user_id)}
    await queue.put(task)
    pos = queue.qsize()
    if pos > 1:
        await send_message(chat_id, f"Встал в очередь ({pos - 1} перед тобой), скоро возьмусь.")


async def webhook_handler(request: aiohttp.web.Request) -> aiohttp.web.Response:
    # Принимаем ЛЮБОЙ путь с секретом: и /webhook, и /webhook/webhook —
    # чтобы расхождение адреса вебхука и маршрута больше никогда не давало 404.
    token_part = request.path.strip("/").split("/")[-1]
    if token_part != SECRET:
        return aiohttp.web.Response(status=404, text="not found")
    try:
        update = await request.json()
    except Exception:
        return aiohttp.web.Response(status=400)
    asyncio.create_task(safe_handle(update))
    return aiohttp.web.Response(text="OK")


async def safe_handle(update: dict) -> None:
    try:
        await handle_update(update)
    except Exception:
        log.exception("Ошибка обработки апдейта")


async def health(request: aiohttp.web.Request) -> aiohttp.web.Response:
    return aiohttp.web.Response(text="OK")


async def main() -> None:
    global session
    if not TOKEN:
        raise SystemExit("BOT_TOKEN не задан! Добавь переменную окружения BOT_TOKEN в панели Bothost.")

    session = aiohttp.ClientSession()
    me = await tg("getMe")
    username = me["result"]["username"]
    log.info("Бот @%s запущен", username)

    base = os.getenv("BASE_WEBHOOK_URL", "").rstrip("/")
    webhook_url = f"{base}/{SECRET}" if base else ""
    if webhook_url:
        # сначала дропаем старый, затем ставим точный адрес на наш маршрут
        await tg("deleteWebhook", {"drop_pending_updates": False})
        ok = await tg("setWebhook", {"url": webhook_url,
                                     "allowed_updates": ["message", "edited_message"],
                                     "secret_token": SECRET[:64] if len(SECRET) >= 8 else None,
                                     "max_connections": 20})
        log.info("Вебхук: %s", webhook_url if ok.get("ok") else ok.get("description"))
    else:
        # Bothost требует вебхук — если переменной нет, строим из известного шаблона
        log.warning("BASE_WEBHOOK_URL не задан — вебхук не ставится, работаю по логам панели")
        # как fallback попробуем bothost-шаблон, если он известен
        bothost_tpl = os.getenv("BOT_HOST_URL") or ""
        if bothost_tpl:
            webhook_url = f"{bothost_tpl.rstrip('/')}/{SECRET}"
            await tg("setWebhook", {"url": webhook_url})
            log.info("Вебхук (fallback): %s", webhook_url)

    app = aiohttp.web.Application()
    # регистрируем и точный путь, и вариант с суффиксом — 404 больше не будет
    app.router.add_get("/health", health)
    app.router.add_post("/webhook", webhook_handler)
    app.router.add_post("/webhook/{tail:.*}", webhook_handler)
    app.router.add_post("/{secret}", webhook_handler)

    for _ in range(2):
        asyncio.create_task(worker())

    runner = aiohttp.web.AppRunner(app)
    await runner.setup()
    site = aiohttp.web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", "8080")))
    await site.start()
    log.info("Веб-сервер слушает порт %s", os.getenv("PORT", "8080"))

    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main())
