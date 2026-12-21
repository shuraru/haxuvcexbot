#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
dl-bot — скачивание видео и звука из TikTok, YouTube, Instagram.

Работает на Bothost: точка входа main.py, зависимости ставятся
из requirements.txt автоматически. Docker не нужен.
Токен читается из переменной окружения BOT_TOKEN.
"""

import asyncio
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import time
import uuid
from collections import deque
from pathlib import Path

import aiohttp
from aiohttp import web

try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

# ----------------------------- НАСТРОЙКИ -----------------------------------

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
API = "https://api.telegram.org/bot" + BOT_TOKEN
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip() or "webhook"
PORT = int(os.getenv("PORT", "8080"))
MAX_LINKS = int(os.getenv("MAX_LINKS", "5"))
MAX_HEIGHT = int(os.getenv("MAX_HEIGHT", "1080"))
MAX_SEND_BYTES = 49 * 1024 * 1024          # лимит Bot API на отправку файла
MAX_PLAYLIST_ITEMS = 10
MAX_PER_HOUR = int(os.getenv("MAX_PER_HOUR", "10"))
JOB_TTL = 6 * 3600
TMP_ROOT = Path(tempfile.gettempdir()) / "dlbot"

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
log = logging.getLogger("dl-bot")


def find_ytdlp():
    p = shutil.which("yt-dlp")
    if p:
        return [p]
    return [sys.executable, "-m", "yt_dlp"]


def find_ffmpeg():
    try:
        import imageio_ffmpeg
        p = imageio_ffmpeg.get_ffmpeg_exe()
        if p:
            return p
    except Exception:
        pass
    return shutil.which("ffmpeg") or "ffmpeg"


YTDLP_CMD = find_ytdlp()
FFMPEG = find_ffmpeg()

ALLOWED_HOSTS = ("youtube.com", "youtu.be", "tiktok.com", "instagram.com")

# ----------------------------- СОСТОЯНИЕ -----------------------------------

PENDING = {}      # job_id -> {url, item, frag, chat_id, title, ts}
RUNNING = {}      # chat_id -> asyncio.Task
USAGE = {}        # user_id -> deque таймстампов за час
TOTAL = {"jobs": 0, "bytes": 0}

# ----------------------------- TELEGRAM API --------------------------------

_session = None


def get_session():
    """Ленивая сессия: создаётся при первом вызове, никогда не None."""
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=300))
    return _session


class TgError(RuntimeError):
    pass


async def tg(method, payload=None):
    """Вызов Telegram Bot API. payload можно не передавать."""
    body = dict(payload or {})
    async with get_session().post(API + "/" + method, json=body) as r:
        data = await r.json(content_type=None)
    if not isinstance(data, dict) or not data.get("ok"):
        desc = (data or {}).get("description", "?") if isinstance(data, dict) else "?"
        raise TgError(method + ": " + str(desc))
    return data.get("result")


async def tg_send_file(method, chat_id, path, caption=""):
    form = aiohttp.FormData()
    form.add_field("chat_id", str(chat_id))
    if caption:
        form.add_field("caption", caption[:1000])
    form.add_field("file" if method == "sendDocument" else
                   ("video" if method == "sendVideo" else "audio"),
                   open(path, "rb"), filename=path.name)
    async with get_session().post(API + "/" + method, data=form) as r:
        data = await r.json(content_type=None)
    if not isinstance(data, dict) or not data.get("ok"):
        raise TgError(method + ": " + str(data.get("description", "?")))
    return data.get("result")

# ----------------------------- ПАРСИНГ -------------------------------------


def extract_urls(text):
    return re.findall(r"https?://\S+", text or "")


def host_ok(url):
    m = re.match(r"^https?://([^/?#]+)", url.strip(), re.I)
    if not m:
        return False
    host = m.group(1).lower()
    if host.startswith("www."):
        host = host[4:]
    return any(host == a or host.endswith("." + a) for a in ALLOWED_HOSTS)


def is_playlist(url):
    u = url.lower()
    return ("list=" in u) or ("/playlist" in u)


def parse_playlist(text):
    """'#3' -> '3', '#3-5' -> '3:5'. Возвращает None, если нет."""
    m = re.search(r"(?:^|\s)#(\d{1,3})(?:-(\d{1,3}))?(?=\s|$)", text or "")
    if not m:
        return None
    a = int(m.group(1))
    if m.group(2):
        b = int(m.group(2))
        if b < a:
            a, b = b, a
        return "%d:%d" % (a, min(b, a + MAX_PLAYLIST_ITEMS - 1))
    return str(a)


def ts_to_sec(ts):
    parts = ts.split(":")
    if len(parts) == 3:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
    if len(parts) == 2:
        return int(parts[0]) * 60 + int(parts[1])
    return int(ts)


def parse_fragment(text):
    """'1:20-2:05' -> (80, 125); '2:00-' -> (120, None); иначе None."""
    m = re.search(
        r"(?:^|\s)((?:\d{1,2}:)?\d{1,2}:\d{2})-"
        r"((?:\d{1,2}:)?\d{1,2}:\d{2})?(?=\s|$)",
        text or "")
    if not m:
        return None
    start = ts_to_sec(m.group(1))
    end = ts_to_sec(m.group(2)) if m.group(2) else None
    if end is not None and end <= start:
        return None
    return (start, end)

def fmt_time(sec):
    sec = int(sec)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return ("%d:%02d:%02d" % (h, m, s)) if h else ("%d:%02d" % (m, s))


# ----------------------------- YT-DLP --------------------------------------


def build_cmd(spec, url, outdir, item=None, frag=None):
    """Команда yt-dlp: URL всегда последний, после --, и не пустой."""
    if not url or not url.strip():
        raise ValueError("пустая ссылка")
    cmd = list(YTDLP_CMD) + [
        "--no-warnings", "--newline", "--windows-filenames",
        "--restrict-filenames", "--ffmpeg-location", FFMPEG,
        "-P", str(outdir), "-o", "%(title).80s.%(ext)s",
        "--progress-template",
        "PROG:%(progress._percent_str)s|%(progress._speed_str)s|%(progress._eta_str)s",
    ]
    if item:
        cmd += ["--playlist-items", item]
    else:
        cmd += ["--no-playlist"]

    if spec.startswith("v"):
        h = int(spec[1:])
        f = ("bv*[height<=%d][ext=mp4]+ba[ext=m4a]/"
             "bv*[height<=%d]+ba/b[height<=%d]/b" % (h, h, h))
        cmd += ["-f", f, "--merge-output-format", "mp4"]
    elif spec == "m4a":
        cmd += ["-f", "ba/b", "-x", "--audio-format", "m4a"]
    elif spec.startswith("mp3"):
        q = spec[3:]
        cmd += ["-f", "ba/b", "-x", "--audio-format", "mp3",
                "--audio-quality", q + "K"]
    else:
        cmd += ["-f", "bv*+ba/b", "--merge-output-format", "mp4"]

    if frag:
        a, b = frag
        sections = "*" + str(a) + "-" + (str(b) if b is not None else "inf")
        cmd += ["--download-sections", sections]

    cmd += ["--", url]
    return cmd


async def probe_info(url, item=None):
    cmd = list(YTDLP_CMD) + ["-J", "--no-warnings", "--skip-download"]
    if item:
        cmd += ["--playlist-items", item]
    else:
        cmd += ["--no-playlist"]
    cmd += ["--", url]
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=90)
    except asyncio.TimeoutError:
        proc.kill()
        raise RuntimeError("yt-dlp не ответил за 90 секунд")
    if proc.returncode != 0:
        raise RuntimeError((err or out).decode("utf-8", "ignore")[-400:])
    info = json.loads(out.decode("utf-8", "ignore"))
    if info.get("_type") == "playlist" and info.get("entries"):
        return info["entries"][0], info
    return info, info


def quality_buttons(job_id, info):
    heights = set()
    for f in info.get("formats") or []:
        if f.get("vcodec") not in (None, "none"):
            h = f.get("height")
            if h and h <= MAX_HEIGHT:
                heights.add(h)
    heights = sorted(heights, reverse=True)[:5] or [720]
    rows = [[{"text": str(h) + "p", "callback_data": "q:%s:v%d" % (job_id, h)}
             for h in heights]]
    rows.append([
        {"text": "MP3 320", "callback_data": "q:%s:mp3320" % job_id},
        {"text": "MP3 192", "callback_data": "q:%s:mp3192" % job_id},
        {"text": "M4A", "callback_data": "q:%s:m4a" % job_id},
    ])
    return rows

# ----------------------------- СКАЧИВАНИЕ ----------------------------------


async def run_download(cmd, status_msg):
    """Запускает yt-dlp, показывает прогресс. При отмене убивает процесс."""
    chat_id = status_msg["chat_id"]
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE)
    last_edit = 0.0
    try:
        async for raw in proc.stdout:
            line = raw.decode("utf-8", "ignore").strip()
            if line.startswith("PROG:") and time.time() - last_edit > 3:
                parts = line[5:].split("|")
                pct = parts[0].strip() if parts else "?"
                speed = parts[1].strip() if len(parts) > 1 else ""
                eta = parts[2].strip() if len(parts) > 2 else ""
                try:
                    await tg("editMessageText", {
                        "chat_id": chat_id,
                        "message_id": status_msg["message_id"],
                        "text": "Скачиваю… " + pct + "  " + speed + "  " + eta,
                    })
                    last_edit = time.time()
                except Exception:
                    pass
        stderr = b""
        try:
            stderr = await asyncio.wait_for(proc.stderr.read(), timeout=10)
        except Exception:
            pass
        code = await proc.wait()
    except asyncio.CancelledError:
        proc.kill()
        raise
    if code != 0:
        msg = (stderr or b"").decode("utf-8", "ignore")[-400:]
        raise RuntimeError("yt-dlp: " + (msg or "код " + str(code)))


def pick_file(outdir):
    files = [p for p in Path(outdir).iterdir() if p.is_file() and p.stat().st_size > 0]
    if not files:
        raise RuntimeError("файл не найден после скачивания")
    return max(files, key=lambda p: p.stat().st_size)


async def catbox_upload(path):
    form = aiohttp.FormData()
    form.add_field("reqtype", "fileupload")
    form.add_field("fileToUpload", open(path, "rb"), filename=path.name,
                   content_type="application/octet-stream")
    async with get_session().post("https://catbox.moe/user/api.php",
                                  data=form) as r:
        t = (await r.text()).strip()
    return t if t.startswith("http") else None


async def deliver(chat_id, path, title, status_msg):
    size = path.stat().st_size
    TOTAL["bytes"] += size
    cap = (title or "Готово")[:200]
    if size <= MAX_SEND_BYTES:
        method = "sendAudio" if path.suffix.lower() in (".mp3", ".m4a", ".opus") \
            else "sendVideo"
        await tg_send_file(method, chat_id, path, caption=cap)
    else:
        link = await catbox_upload(path)
        if link:
            await tg("sendMessage", {"chat_id": chat_id,
                                     "text": "Файл больше 50 МБ, поэтому прямой ссылкой (работает всегда):\n" + link})
        else:
            await tg("sendMessage", {"chat_id": chat_id,
                                     "text": "Файл получился больше 50 МБ, и загрузить наружу не вышло."})


async def download_job(job_id, spec, status_msg):
    job = PENDING.pop(job_id, None)
    chat_id = status_msg["chat_id"]
    try:
        outdir = TMP_ROOT / ("job_" + job_id)
        outdir.mkdir(parents=True, exist_ok=True)
        item = job.get("item")
        items = None
        if item and ":" in item:
            a, b = item.split(":")
            items = [str(n) for n in range(int(a), int(b) + 1)]
        for it in (items or [item]):
            cmd = build_cmd(spec, job["url"], outdir, item=it, frag=job.get("frag"))
            log.info("Запуск: " + " ".join(cmd))
            await run_download(cmd, status_msg)
            path = pick_file(outdir)
            await deliver(chat_id, path, job.get("title", ""), status_msg)
            TOTAL["jobs"] += 1
            try:
                path.unlink()
            except Exception:
                pass
        try:
            await tg("editMessageReplyMarkup", {
                "chat_id": chat_id,
                "message_id": status_msg["message_id"],
                "reply_markup": {"inline_keyboard": []},
            })
        except Exception:
            pass
    except asyncio.CancelledError:
        try:
            await tg("sendMessage", {"chat_id": chat_id, "text": "Отменено."})
        except Exception:
            pass
        raise
    except Exception as e:
        log.error("Ошибка скачивания: %s", e)
        try:
            await tg("sendMessage", {"chat_id": chat_id,
                                     "text": "Не получилось: " + str(e)[:300]})
        except Exception:
            pass
    finally:
        RUNNING.pop(chat_id, None)

# ----------------------------- ХЕНДЛЕРЫ ------------------------------------


async def send(chat_id, text, keyboard=None, reply_to=None):
    payload = {"chat_id": chat_id, "text": text}
    if keyboard:
        payload["reply_markup"] = {"inline_keyboard": keyboard}
    if reply_to:
        payload["reply_to_message_id"] = reply_to
    return await tg("sendMessage", payload)


HELP_TEXT = (
    "Пришли ссылку на видео из TikTok, YouTube или Instagram — я предложу "
    "качество и скачаю.\n\n"
    "Команды:\n"
    "/stats — статистика\n"
    "/cancel — отменить текущее скачивание\n\n"
    "Фишки:\n"
    "• #3 — скачать 3-е видео из плейлиста, #3-5 — с 3-го по 5-е\n"
    "• 1:20-2:05 в конце сообщения — скачать только фрагмент\n"
    "• MP3 320/192 и M4A — только звук\n"
    "• До %d ссылок в одном сообщении" % MAX_LINKS)


async def handle_command(chat_id, user_id, text):
    cmd = text.split()[0].split("@")[0].lower()
    if cmd in ("/start", "/help"):
        await send(chat_id, HELP_TEXT)
    elif cmd == "/stats":
        used = len(USAGE.get(user_id, ()))
        await send(chat_id, "Скачано за всё время: %d (%.1f МБ).\n"
                            "Твой лимит: %d в час, использовано %d."
                   % (TOTAL["jobs"], TOTAL["bytes"] / 1048576,
                      MAX_PER_HOUR, used))
    elif cmd == "/cancel":
        task = RUNNING.pop(chat_id, None)
        if task:
            task.cancel()
        else:
            await send(chat_id, "Сейчас ничего не качается.")


async def process_link(chat_id, message_id, url, item, frag):
    if not host_ok(url):
        await send(chat_id, "Поддерживаю только TikTok, YouTube и Instagram. "
                            "Ссылка не из них — проверь её.")
        return
    if is_playlist(url) and not item:
        await send(chat_id, "Это плейлист. Напиши, какой эпизод нужен: "
                            "добавь к сообщению #3 (третий) или #3-5.")
        return
    wait = await send(chat_id, "Смотрю доступные форматы…")
    try:
        info, _ = await probe_info(url, item=item)
    except Exception as e:
        await send(chat_id, "Не смог получить информацию о видео:\n"
                            + str(e)[:300])
        return
    title = info.get("title") or "видео"
    job_id = uuid.uuid4().hex[:12]
    PENDING[job_id] = {"url": url, "item": item, "frag": frag,
                       "chat_id": chat_id, "title": title,
                       "ts": time.time()}
    note = ""
    if frag:
        a, b = frag
        note = "\nФрагмент: с %s%s" % (
            fmt_time(a), " по " + fmt_time(b) if b else "")
    kb = quality_buttons(job_id, info)
    await tg("editMessageText", {
        "chat_id": chat_id, "message_id": wait["message_id"],
        "text": title[:200] + note + "\n\nВыбери формат:",
        "reply_markup": {"inline_keyboard": kb}})


async def handle_callback(cb):
    data = cb.get("data") or ""
    msg = cb.get("message") or {}
    chat_id = msg.get("chat", {}).get("id")
    if not chat_id:
        return
    try:
        await tg("answerCallbackQuery", {"callback_query_id": cb["id"]})
    except Exception:
        pass
    if not data.startswith("q:"):
        return
    _, job_id, spec = data.split(":", 2)
    job = PENDING.get(job_id)
    if not job or job["chat_id"] != chat_id:
        await send(chat_id, "Эта кнопка устарела — пришли ссылку заново.")
        return
    if chat_id in RUNNING:
        await send(chat_id, "Дождись завершения текущего скачивания или /cancel.")
        return
    task = asyncio.create_task(download_job(
        job_id, spec,
        {"chat_id": chat_id, "message_id": msg.get("message_id")}))
    RUNNING[chat_id] = task


def allowed(user_id):
    now = time.time()
    dq = USAGE.setdefault(user_id, deque())
    while dq and now - dq[0] > 3600:
        dq.popleft()
    if len(dq) >= MAX_PER_HOUR:
        return False
    dq.append(now)
    return True


async def handle_update(update):
    try:
        if "callback_query" in update:
            await handle_callback(update["callback_query"])
            return
        msg = update.get("message") or update.get("edited_message")
        if not msg:
            return
        chat_id = msg["chat"]["id"]
        user_id = (msg.get("from") or {}).get("id", 0)
        text = msg.get("text") or msg.get("caption") or ""
        if text.startswith("/"):
            await handle_command(chat_id, user_id, text)
            return
        urls = extract_urls(text)
        if not urls:
            return
        if not allowed(user_id):
            await send(chat_id, "Слишком много запросов — не больше %d в час." % MAX_PER_HOUR)
            return
        frag = parse_fragment(text)
        item = parse_playlist(text)
        for url in urls[:MAX_LINKS]:
            await process_link(chat_id, msg.get("message_id"), url, item, frag)
    except Exception as e:
        log.error("Ошибка обработки апдейта: %s", e, exc_info=True)

# ----------------------------- ВЕБ-СЕРВЕР ----------------------------------


def build_app():
    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_post("/{tail:.*}", webhook_handler)
    return app


async def health(request):
    return web.Response(text="ok")


async def webhook_handler(request):
    path = request.path.rstrip("/")
    if not path.endswith("/" + WEBHOOK_SECRET):
        return web.Response(status=404, text="not found")
    if request.headers.get("X-Telegram-Bot-Api-Secret-Token") != WEBHOOK_SECRET:
        return web.Response(status=403, text="forbidden")
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": True})
    asyncio.create_task(handle_update(data))
    return web.json_response({"ok": True})


async def cleanup_loop():
    while True:
        await asyncio.sleep(600)
        now = time.time()
        for d in TMP_ROOT.glob("job_*"):
            try:
                if now - d.stat().st_mtime > JOB_TTL:
                    shutil.rmtree(d, ignore_errors=True)
            except Exception:
                pass

# ----------------------------- LONG POLLING --------------------------------


async def run_polling():
    offset = 0
    while True:
        try:
            updates = await tg("getUpdates", {
                "offset": offset, "timeout": 25,
                "allowed_updates": ["message", "callback_query"]})
            for u in updates or []:
                offset = u["update_id"] + 1
                await handle_update(u)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.error("polling: %s", e)
            await asyncio.sleep(5)

# ----------------------------- ЗАПУСК --------------------------------------


async def main():
    if not BOT_TOKEN:
        log.error("BOT_TOKEN не задан — добавь переменную окружения BOT_TOKEN в настройках бота")
        return
    log.info("ffmpeg: %s", FFMPEG)
    base = None
    for var in ("WEBHOOK_URL", "PUBLIC_URL", "BASE_URL", "BOT_URL", "APP_URL"):
        v = (os.getenv(var) or "").strip().rstrip("/")
        if v:
            base = v
            break
    if base:
        wh = base + "/webhook/" + WEBHOOK_SECRET
        try:
            await tg("deleteWebhook", {"drop_pending_updates": True})
            await tg("setWebhook", {"url": wh, "secret_token": WEBHOOK_SECRET,
                                    "allowed_updates": ["message", "callback_query"]})
            log.info("Вебхук: " + wh)
        except Exception as e:
            log.warning("Вебхук не установился (%s) — перехожу на long polling" % e)
            base = None
    if base:
        runner = web.AppRunner(build_app())
        await runner.setup()
        site = web.TCPSite(runner, "0.0.0.0", PORT)
        await site.start()
        log.info("Веб-сервер слушает порт %d" % PORT)
    me = await tg("getMe")
    if base:
        log.info("Бот @%s запущен" % me["username"])
        asyncio.create_task(cleanup_loop())
        await asyncio.Event().wait()
    else:
        log.info("Бот @%s запущен (long polling)" % me["username"])
        await run_polling()


if __name__ == "__main__":
    asyncio.run(main())
