# -*- coding: utf-8 -*-
"""
Telegram-бот расшифровки голосовых и аудио (Whisper на сервере).
Работает на Bothost: точка входа main.py, зависимости из requirements.txt.
"""
import asyncio
import logging
import os
import re
import shutil
import tempfile
import time
from pathlib import Path

# ВАЖНО: импортируем подмодуль web явно — иначе aiohttp.web недоступен
from aiohttp import web, ClientSession, ClientTimeout

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

try:
    import imageio_ffmpeg
    FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
except Exception:
    FFMPEG = shutil.which("ffmpeg") or "ffmpeg"

from faster_whisper import WhisperModel

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s,%(msecs)03d %(levelname)s %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("transcribe")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
WEBHOOK_URL = os.getenv("WEBHOOK_URL", "").strip()
PORT = int(os.getenv("PORT", "8080"))
WHISPER_MODEL = os.getenv("WHISPER_MODEL", "base").strip().lower()
DATA_DIR = Path(os.getenv("DATA_DIR", "/app/data"))
MAX_FILE_MB = int(os.getenv("MAX_FILE_MB", "19"))
MAX_QUEUE = int(os.getenv("MAX_QUEUE", "3"))

if not WEBHOOK_URL:
    for cand in ("PUBLIC_URL", "BASE_URL", "BOT_URL", "APP_URL"):
        v = os.getenv(cand, "").strip()
        if v:
            WEBHOOK_URL = v.rstrip("/")
            break

WHISPER_SECRET = os.getenv("WEBHOOK_SECRET", "").strip() or "webhook"
LANG_DEFAULT = os.getenv("DEFAULT_LANG", "").strip() or None

DATA_DIR.mkdir(parents=True, exist_ok=True)
MODEL_DIR = DATA_DIR / "models"
MODEL_DIR.mkdir(exist_ok=True)

API = f"https://api.telegram.org/bot{BOT_TOKEN}"
HTTP = ClientTimeout(total=180, connect=30, sock_read=120)
DL_TIMEOUT = ClientTimeout(total=600, connect=30, sock_read=300)

_session = None


async def tg(method: str, payload=None):
    """Вызов метода Bot API. payload можно не передавать."""
    body = payload or {}
    async with _session.post(f"{API}/{method}", json=body) as r:
        data = await r.json(content_type=None)
    if not data.get("ok"):
        desc = data.get("description", "?")
        log.warning("tg %s -> %s", method, desc)
        if "retry_after" in desc.lower():
            try:
                await asyncio.sleep(int(re.search(r"\d+", desc).group()) + 1)
            except Exception:
                await asyncio.sleep(3)
        return None
    return data.get("result")


async def tg_upload_file(method: str, field: str, filename: str, data: bytes, caption: str = None):
    import aiohttp
    form = aiohttp.FormData()
    form.add_field(field, data, filename=filename, content_type="application/octet-stream")
    if caption:
        form.add_field("caption", caption)
    async with _session.post(f"{API}/{method}", data=form) as r:
        resp = await r.json(content_type=None)
    if not resp.get("ok"):
        log.warning("tg %s (file) -> %s", method, resp.get("description", "?"))
        return None
    return resp.get("result")


async def send(chat_id, text, reply_to=None):
    return await tg("sendMessage", {
        "chat_id": chat_id,
        "text": text[:4096],
        **({"reply_to_message_id": reply_to} if reply_to else {}),
    })


_model = None


def load_model():
    global _model
    if _model is None:
        log.info("Загрузка модели Whisper '%s'...", WHISPER_MODEL)
        t0 = time.time()
        _model = WhisperModel(WHISPER_MODEL, device="cpu", compute_type="int8",
                              download_root=str(MODEL_DIR))
        log.info("Модель загружена за %.1f с", time.time() - t0)
    return _model


queue = asyncio.Queue()

KIND = {
    "voice": "Голосовое",
    "audio": "Аудио",
    "video": "Видео",
    "video_note": "Видеокружок",
    "document": "Файл",
}


def pick_media(msg: dict):
    for key in ("voice", "audio", "video", "video_note"):
        if key in msg:
            return key, msg[key]
    doc = msg.get("document") or {}
    if doc.get("mime_type", "").startswith(("audio/", "video/")):
        return "document", doc
    return None, None


def fmt_time(sec: float) -> str:
    sec = int(sec)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def split_text(text: str, limit: int = 3800):
    parts = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = limit
        parts.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    if text:
        parts.append(text)
    return parts


LANG_RE = re.compile(r"^/lang\s+([a-z]{2,3})$", re.I)


def resolve_lang_arg(text: str):
    m = LANG_RE.match((text or "").strip())
    return m.group(1).lower() if m else None


stats = {"jobs": 0, "seconds": 0.0, "chars": 0, "users": {}}


def bump_stats(uid, dur, chars):
    stats["jobs"] += 1
    stats["seconds"] += dur
    stats["chars"] += chars
    stats["users"].setdefault(str(uid), {"jobs": 0})["jobs"] += 1


def stat_text() -> str:
    return (
        f"📊 Статистика\n"
        f"• Расшифровок: {stats['jobs']}\n"
        f"• Аудио всего: {stats['seconds'] / 60:.1f} мин\n"
        f"• Символов текста: {stats['chars']}"
    )


def convert_to_wav(src: Path, dst: Path) -> None:
    import subprocess
    cmd = [FFMPEG, "-y", "-i", str(src), "-ac", "1", "-ar", "16000", "-f", "wav", str(dst)]
    proc = subprocess.run(cmd, capture_output=True, timeout=600)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg: {proc.stderr.decode('utf-8', 'ignore')[-300:]}")


async def download_tg_file(file_id: str, dest: Path):
    f = await tg("getFile", {"file_id": file_id})
    if not f or not f.get("file_path"):
        raise RuntimeError("не удалось получить путь файла у Telegram")
    url = f"https://api.telegram.org/file/bot{BOT_TOKEN}/{f['file_path']}"
    async with _session.get(url, timeout=DL_TIMEOUT) as r:
        if r.status != 200:
            raise RuntimeError(f"скачивание: HTTP {r.status}")
        dest.write_bytes(await r.read())


async def do_job(msg: dict):
    chat_id = msg["chat"]["id"]
    uid = msg.get("from", {}).get("id", chat_id)
    mid = msg["message_id"]
    kind, media = pick_media(msg)
    if media is None:
        await send(chat_id, "Пришли голосовое, аудио- или видеофайл — расшифрую 🎙", reply_to=mid)
        return
    dur = float(media.get("duration", 0))
    size = int(media.get("file_size", 0))
    if dur < 1:
        await send(chat_id, "Слишком короткая запись — нечего расшифровывать.", reply_to=mid)
        return
    if size > MAX_FILE_MB * 1024 * 1024:
        await send(chat_id, f"Файл больше {MAX_FILE_MB} МБ — Telegram не даёт ботам его скачать. "
                            "Разрежь его или пришли меньшую часть.", reply_to=mid)
        return

    status = await send(chat_id, f"{KIND[kind]}: {fmt_time(dur)} — взял в работу ⏳", reply_to=mid)
    status_id = status.get("message_id") if status else None
    t0 = time.time()

    with tempfile.TemporaryDirectory(prefix="trb_") as td:
        tmp = Path(td)
        raw = tmp / f"src_{mid}"
        wav = tmp / "audio.wav"
        try:
            await download_tg_file(media["file_id"], raw)
            await asyncio.get_event_loop().run_in_executor(None, convert_to_wav, raw, wav)
        except Exception as e:
            log.exception("prepare failed")
            await send(chat_id, f"Не смог подготовить аудио: {e}", reply_to=mid)
            return

        try:
            model = load_model()
            loop = asyncio.get_event_loop()
            segments_iter, info = await loop.run_in_executor(
                None,
                lambda: model.transcribe(str(wav), language=LANG_DEFAULT, vad_filter=True, beam_size=1),
            )
            segs = list(segments_iter)
        except Exception as e:
            log.exception("transcribe failed")
            await send(chat_id, f"Ошибка расшифровки: {e}", reply_to=mid)
            return

    text = "\n".join(s.text.strip() for s in segs if s.text.strip())
    if not text:
        await send(chat_id, "Речи не нашёл 🤷", reply_to=mid)
        return

    took = time.time() - t0
    bump_stats(uid, dur, len(text))

    if dur > 90:
        lines, prev_min = [], -1
        for s in segs:
            if int(s.start) // 60 != prev_min or not lines:
                lines.append(f"[{fmt_time(s.start)}]")
                prev_min = int(s.start) // 60
            lines.append(s.text.strip())
        body = "\n".join(lines)
        head = f"🎙 {KIND[kind]} · {fmt_time(dur)}\n🌐 {info.language or '?'} · ⏱ {took:.0f} с\n\n"
    else:
        body = text
        head = f"🎙 {KIND[kind]} · {fmt_time(dur)} · ⏱ {took:.0f} с\n\n"

    full = head + body
    parts = split_text(full)
    for p in parts:
        await send(chat_id, p)
    if len(parts) > 1:
        await tg_upload_file("sendDocument", "document", f"transcript_{mid}.txt",
                             full.encode("utf-8"), caption="Полная расшифровка")
    if status_id:
        await tg("deleteMessage", {"chat_id": chat_id, "message_id": status_id})


async def worker():
    while True:
        msg = await queue.get()
        try:
            await do_job(msg)
        except Exception:
            log.exception("job failed")
        finally:
            queue.task_done()


async def handle_message(msg: dict):
    chat_id = msg["chat"]["id"]
    text = (msg.get("text") or msg.get("caption") or "").strip()
    kind, media = pick_media(msg)

    if text.startswith("/start"):
        await send(chat_id, (
            "Привет! Я расшифровываю голосовые, аудио и видео в текст 🔤\n\n"
            "• Просто пришли голосовое или файл — верну текст\n"
            "• /lang ru — закрепить язык (ru, en, uk, de…), /lang auto — автоопределение\n"
            "• /stats — статистика\n\n"
            "Всё считается на сервере, аудио никуда не отправляется."
        ))
        return
    if text.startswith("/lang"):
        parts_cmd = text.split(maxsplit=1)
        arg = parts_cmd[1] if len(parts_cmd) > 1 else ""
        global LANG_DEFAULT
        if arg.lower() in ("auto", "авто", ""):
            LANG_DEFAULT = None
            await send(chat_id, "Язык: автоопределение 🌍")
        elif re.fullmatch(r"[a-z]{2,3}", arg.lower()):
            LANG_DEFAULT = arg.lower()
            await send(chat_id, f"Язык закреплён: {LANG_DEFAULT}")
        else:
            await send(chat_id, "Формат: /lang ru или /lang auto")
        return
    if text.startswith("/stats"):
        await send(chat_id, stat_text())
        return

    if media is None:
        await send(chat_id, "Пришли голосовое, аудио или видео — расшифрую 🎙")
        return

    if queue.qsize() >= MAX_QUEUE:
        await send(chat_id, f"Очередь заполнена ({queue.qsize()}/{MAX_QUEUE}) — попробуй чуть позже.")
        return
    if queue.qsize() > 0:
        await send(chat_id, f"Встал в очередь (перед тобой {queue.qsize()}). ⏳")
    await queue.put(msg)


async def process_update(update: dict):
    msg = update.get("message") or update.get("edited_message")
    if not msg:
        cb = update.get("callback_query")
        if cb:
            await tg("answerCallbackQuery", {"callback_query_id": cb["id"]})
        return
    try:
        await handle_message(msg)
    except Exception:
        log.exception("handle_message failed")
        try:
            await send(msg["chat"]["id"], "Что-то пошло не так — попробуй ещё раз.")
        except Exception:
            pass


async def webhook_handler(request: web.Request) -> web.Response:
    if not request.path.rstrip("/").endswith(WHISPER_SECRET):
        return web.Response(status=404, text="not found")
    try:
        update = await request.json()
    except Exception:
        return web.Response(status=400, text="bad json")
    asyncio.get_event_loop().create_task(process_update(update))
    return web.Response(status=200, text="OK")


async def health_handler(request: web.Request) -> web.Response:
    return web.Response(status=200, text="ok")


def make_app() -> web.Application:
    app = web.Application()
    app.router.add_route("POST", f"/{{tail:{re.escape(WHISPER_SECRET)}}}", webhook_handler)
    app.router.add_route("POST", f"/webhook/{{tail:{re.escape(WHISPER_SECRET)}}}", webhook_handler)
    app.router.add_route("GET", "/health", health_handler)
    app.router.add_route("GET", "/", health_handler)
    return app


async def polling():
    offset = 0
    log.info("Вебхук не задан — включаю long polling")
    while True:
        try:
            async with _session.get(f"{API}/getUpdates", params={"timeout": 30, "offset": offset},
                                    timeout=ClientTimeout(total=60)) as r:
                data = await r.json(content_type=None)
            if not data.get("ok"):
                await asyncio.sleep(3)
                continue
            for upd in data.get("result", []):
                offset = upd["update_id"] + 1
                await process_update(upd)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("polling error")
            await asyncio.sleep(3)


async def main():
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN не задан (переменные окружения или .env)")

    me = await tg("getMe")
    if not me:
        raise SystemExit("Telegram API недоступен или токен неверный")
    log.info("Бот @%s запущен", me["username"])

    app = make_app()
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    log.info("Веб-сервер слушает порт %s", PORT)

    asyncio.get_event_loop().create_task(worker())

    if WEBHOOK_URL:
        hook = f"{WEBHOOK_URL}/webhook/{WHISPER_SECRET}"
        await tg("deleteWebhook", {"drop_pending_updates": False})
        res = await tg("setWebhook", {"url": hook,
                                      "allowed_updates": ["message", "edited_message", "callback_query"]})
        log.info("Вебхук: %s", hook if res else "не удалось установить — перехожу на long polling")
        if not res:
            asyncio.get_event_loop().create_task(polling())
    else:
        await tg("deleteWebhook", {"drop_pending_updates": False})
        asyncio.get_event_loop().create_task(polling())

    while True:
        await asyncio.sleep(3600)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        log.info("Остановлен")
