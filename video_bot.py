#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# dlbot — Telegram-бот для скачивания видео из TikTok (только TikTok).
# Без Docker: все зависимости ставятся сами из requirements.txt.

import asyncio
import html
import json
import logging
import os
import re
import shutil
import sqlite3
import time
from pathlib import Path

import aiohttp
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = (os.getenv("BOT_TOKEN") or os.getenv("TELEGRAM_TOKEN") or "").strip()
if not BOT_TOKEN:
    raise SystemExit("Не найден BOT_TOKEN (или TELEGRAM_TOKEN) — в переменных окружения или в .env")

DATA_DIR = Path(os.getenv("DATA_DIR") or (Path(__file__).parent / "data"))
TEMP_DIR = DATA_DIR / "tmp"
FILES_DIR = DATA_DIR / "files"
DB_PATH = DATA_DIR / "bot.db"

TMP_TTL = int(os.getenv("TMP_TTL", "3600"))              # жизнь временных файлов, сек
LINK_TTL = int(os.getenv("LINK_TTL", str(24 * 3600)))    # жизнь прямых ссылок, сек
RATE_LIMIT = int(os.getenv("RATE_LIMIT", "10"))          # скачиваний в час на пользователя
MAX_URLS = 5
PORT = int(os.getenv("PORT", "8080"))
WEBHOOK_URL = os.getenv("WEBHOOK_URL", "").strip()
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()
API = "https://api.telegram.org/bot" + BOT_TOKEN

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("dl-bot")


# ---------------- ffmpeg: найдём сами, ставить руками не нужно ----------------

def find_ffmpeg():
    p = shutil.which("ffmpeg")
    if p:
        return p
    try:
        import imageio_ffmpeg  # ставится через requirements.txt, тянет бинарник
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


FFMPEG = find_ffmpeg()
if FFMPEG:
    log.info("ffmpeg найден: %s", FFMPEG)
else:
    log.warning("ffmpeg не найден — слияние видео+звук и MP3 будут недоступны, только M4A")


# ---------------- база ----------------

def db():
    con = sqlite3.connect(DB_PATH)
    con.execute("CREATE TABLE IF NOT EXISTS jobs ("
                "id INTEGER PRIMARY KEY, user_id INTEGER, kind TEXT, "
                "size INTEGER, ts INTEGER, ok INTEGER)")
    con.commit()
    return con


def db_log(user_id, kind, size, ok):
    with db() as con:
        con.execute("INSERT INTO jobs (user_id, kind, size, ts, ok) VALUES (?,?,?,?,?)",
                    (user_id, kind, size, int(time.time()), 1 if ok else 0))


def db_rate(user_id):
    hour_ago = int(time.time()) - 3600
    with db() as con:
        n = con.execute("SELECT COUNT(*) FROM jobs WHERE user_id=? AND ts>? AND ok=1",
                        (user_id, hour_ago)).fetchone()[0]
    return n


def db_stats(user_id=None):
    with db() as con:
        total = con.execute("SELECT COUNT(*), COALESCE(SUM(size),0) FROM jobs WHERE ok=1").fetchone()
        row = None
        if user_id:
            row = con.execute("SELECT COUNT(*), COALESCE(SUM(size),0) FROM jobs "
                              "WHERE ok=1 AND user_id=?", (user_id,)).fetchone()
    return total, row


# ---------------- состояние ----------------

PENDING = {}   # job_id -> {chat_id, user_id, url, frag, item, msg_id}
RUNNING = {}   # chat_id -> subprocess
DIRECT = {}    # token -> (path, ts)


# ---------------- TikTok-фильтр ----------------

def is_tiktok_url(url):
    m = re.match(r"^https?://([^/?#]+)", url, re.I)
    if not m:
        return False
    host = m.group(1).lower().strip(".")
    if host.startswith("www."):
        host = host[4:]
    return host in ("tiktok.com", "vm.tiktok.com", "vt.tiktok.com", "m.tiktok.com")


def find_urls(text):
    return [u for u in re.findall(r"https?://\S+", text) if is_tiktok_url(u.rstrip(").,,"))]


# ---------------- фрагменты и номера ----------------

def parse_time(s):
    parts = s.split(":")
    parts = [int(p) for p in parts]
    if len(parts) == 3:
        return parts[0] * 3600 + parts[1] * 60 + parts[2]
    if len(parts) == 2:
        return parts[0] * 60 + parts[1]
    return None


def parse_fragment(text):
    m = re.search(r"(\d{1,2}:\d{2}(?::\d{2})?)\s*[-—–]\s*(\d{1,2}:\d{2}(?::\d{2})?)", text)
    if not m:
        return None
    a, b = parse_time(m.group(1)), parse_time(m.group(2))
    if a is None or b is None or a >= b:
        return None
    return (a, b)


def parse_item(text):
    m = re.search(r"#(\d+)(?:\s*[-—–]\s*(\d+))?", text)
    if not m:
        return None
    if m.group(2):
        return (int(m.group(1)), int(m.group(2)))
    return (int(m.group(1)), None)


# ---------------- Telegram API ----------------

SESSION = None


async def api(method, payload=None, files=None, timeout=35):
    payload = payload or {}
    kwargs = {"params": payload} if files else {"json": payload}
    async with SESSION.post(API + "/" + method, timeout=aiohttp.ClientTimeout(total=timeout),
                            **kwargs) as r:
        data = await r.json()
    if not data.get("ok"):
        raise RuntimeError("Telegram: %s" % data.get("description"))
    return data.get("result")


async def send(chat_id, text, kb=None, reply_to=None):
    p = {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
         "disable_web_page_preview": True}
    if kb:
        p["reply_markup"] = {"inline_keyboard": kb}
    if reply_to:
        p["reply_to_message_id"] = reply_to
    try:
        return await api("sendMessage", p)
    except Exception as e:
        log.warning("send: %s", e)


async def edit(chat_id, msg_id, text, kb=None):
    p = {"chat_id": chat_id, "message_id": msg_id, "text": text, "parse_mode": "HTML"}
    if kb:
        p["reply_markup"] = {"inline_keyboard": kb}
    else:
        p["reply_markup"] = {"inline_keyboard": []}
    try:
        await api("editMessageText", p)
    except Exception:
        pass


async def answer_cb(cb_id, text=None):
    try:
        await api("answerCallbackQuery", {"callback_query_id": cb_id, "text": text})
    except Exception:
        pass


# ---------------- yt-dlp ----------------

YTDLP = shutil.which("yt-dlp") or "yt-dlp"

BASE_ARGS = ["--no-warnings", "--no-playlist", "--windows-filenames"]
if FFMPEG:
    BASE_ARGS += ["--ffmpeg-location", FFMPEG]


async def fetch_info(url, item):
    cmd = [YTDLP, "--no-warnings", "--no-playlist", "-J"]
    if item:
        a, b = item
        cmd += ["--playlist-items", (str(a) if not b else "%d-%d" % (a, b))]
    if FFMPEG:
        cmd += ["--ffmpeg-location", FFMPEG]
    cmd += ["--", url]
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.PIPE)
    out, err = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError((err or b"").decode("utf-8", "ignore")[-400:] or "не удалось получить информацию")
    data = json.loads(out.decode("utf-8", "ignore"))
    if data.get("_type") == "playlist":
        entries = data.get("entries") or []
        if not entries:
            raise RuntimeError("в плейлисте не нашлось видео")
        data = entries[0]
    return data


def video_heights(info):
    seen = set()
    for f in info.get("formats") or []:
        if f.get("height") and f.get("vcodec", "none") != "none":
            seen.add(int(f["height"]))
    return sorted(seen, reverse=True)[:6]


def build_kb(jid, heights):
    rows, row = [], []
    for h in heights:
        row.append({"text": "%dр" % h, "callback_data": "%s:v:%d" % (jid, h)})
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([{"text": "MP3 320", "callback_data": jid + ":a:320"},
                 {"text": "MP3 192", "callback_data": jid + ":a:192"}])
    rows.append([{"text": "M4A (без ffmpeg)", "callback_data": jid + ":a:m4a"}])
    return rows


async def run_download(cfg, quality):
    job_dir = TEMP_DIR / ("job_" + cfg["jid"])
    job_dir.mkdir(parents=True, exist_ok=True)
    kind = "video" if quality[0] == "v" else "audio"
    if kind == "video":
        fmt = "bv*[height<=%s]+ba/b[height<=%s]/b" % (quality[1], quality[1])
        cmd = [YTDLP] + BASE_ARGS + [
            "--newline",
            "--progress-template", "PROG:%(progress._percent_str)s|%(progress._speed_str)s",
            "-P", str(job_dir), "-o", "%(title).80s.%(ext)s",
            "-f", fmt, "--merge-output-format", "mp4",
            "--", cfg["url"]]
    elif quality[1] == "m4a":
        cmd = [YTDLP] + BASE_ARGS + [
            "--newline",
            "--progress-template", "PROG:%(progress._percent_str)s|%(progress._speed_str)s",
            "-P", str(job_dir), "-o", "%(title).80s.%(ext)s",
            "-f", "ba[ext=m4a]/ba/b", "--", cfg["url"]]
    else:
        cmd = [YTDLP] + BASE_ARGS + [
            "--newline",
            "--progress-template", "PROG:%(progress._percent_str)s|%(progress._speed_str)s",
            "-P", str(job_dir), "-o", "%(title).80s.%(ext)s",
            "-f", "ba/b", "-x", "--audio-format", "mp3", "--audio-quality", quality[1] + "K",
            "--", cfg["url"]]

    log.info("Запуск: %s", " ".join(cmd))
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.STDOUT)
    RUNNING[cfg["chat_id"]] = proc
    last_edit = 0.0
    err_tail = ""
    try:
        async for raw in proc.stdout:
            line = raw.decode("utf-8", "ignore").strip()
            if line.startswith("PROG:"):
                try:
                    pct, speed = line[5:].split("|", 1)
                except ValueError:
                    continue
                now = time.time()
                if now - last_edit > 4:
                    last_edit = now
                    await edit(cfg["chat_id"], cfg["msg_id"],
                               "⬇️ Скачиваю: %s (%s)" % (pct.strip(), speed.strip()))
            elif line:
                err_tail = (err_tail + "\n" + line)[-1500:]
        rc = await proc.wait()
    finally:
        RUNNING.pop(cfg["chat_id"], None)

    if rc != 0:
        raise RuntimeError("yt-dlp завершился с ошибкой: " + (err_tail.strip()[-400:] or "код " + str(rc)))

    files = [p for p in job_dir.iterdir() if p.is_file()] if job_dir.exists() else []
    if not files:
        raise RuntimeError("yt-dlp не оставил файлов")
    path = max(files, key=lambda p: p.stat().st_size)
    return path, kind


async def send_result(cfg, path, kind, info):
    title = (info.get("title") or "TikTok").strip()
    dur = int(info.get("duration") or 0)
    cap = "<b>%s</b>" % html.escape(title[:200])
    if dur:
        cap += "\n⏱ %d:%02d" % (dur // 60, dur % 60)
    cap += "\nby @" + (info.get("uploader") or "unknown")

    size = path.stat().st_size
    if size > 49 * 1024 * 1024:
        await send(cfg["chat_id"], "Файл получился %d МБ — больше 50 МБ Telegram не даёт отправлять ботам 😕" % (size // (1024 * 1024)))
        shutil.rmtree(path.parent, ignore_errors=True)
        db_log(cfg["user_id"], kind, size, False)
        return

    await edit(cfg["chat_id"], cfg["msg_id"], "📤 Отправляю...")
    method = "sendAudio" if kind == "audio" else "sendDocument"
    p = {"chat_id": cfg["chat_id"], "caption": cap, "parse_mode": "HTML"}
    form = aiohttp.FormData()
    for k, v in p.items():
        form.add_field(k, str(v))
    form.add_field("file", open(path, "rb"), filename=path.name)
    async with SESSION.post(API + "/" + method, data=form,
                            timeout=aiohttp.ClientTimeout(total=600)) as r:
        data = await r.json()
    if not data.get("ok"):
        log.warning("send file: %s", data.get("description"))

    if WEBHOOK_URL:
        token = uuid.uuid4().hex
        dest = FILES_DIR / (token + path.suffix)
        shutil.copy2(path, dest)
        DIRECT[token] = (dest, int(time.time()))
        await send(cfg["chat_id"], 'Прямая ссылка (на 24 часа): %s/f/%s' % (WEBHOOK_URL, token))

    shutil.rmtree(path.parent, ignore_errors=True)
    db_log(cfg["user_id"], kind, size, True)


# ---------------- обработчики ----------------

HELP = ("Я качаю видео из TikTok 🎬\n\n"
        "• Просто пришли ссылку — предложу выбор качества\n"
        "• Фрагмент: ссылка и через пробел 1:20-2:05\n"
        "• Из профиля/плейлиста: ссылка #3 (или #3-5)\n"
        "• До %d ссылок в одном сообщении\n"
        "• Аудио: MP3 320/192 или M4A\n"
        "/stats — статистика, /cancel — отмена скачивания") % MAX_URLS


async def cmd_start(msg):
    await send(msg["chat"]["id"],
               "Привет! Кидай ссылку на TikTok — скачаю видео или звук.\n\n" + HELP)


async def cmd_help(msg):
    await send(msg["chat"]["id"], HELP)


async def cmd_stats(msg):
    total, row = db_stats(msg["from"]["id"])
    used = db_rate(msg["from"]["id"])
    t = "Всего скачано: %d (%.1f МБ)" % (total[0], total[1] / 1048576)
    if row:
        t += "\nТвоих: %d (%.1f МБ)" % (row[0], row[1] / 1048576)
    t += "\nЗа час у тебя: %d из %d" % (used, RATE_LIMIT)
    await send(msg["chat"]["id"], t)


async def cmd_cancel(msg):
    proc = RUNNING.get(msg["chat"]["id"])
    if proc and proc.returncode is None:
        proc.kill()
        await send(msg["chat"]["id"], "Скачивание отменено.")
    else:
        await send(msg["chat"]["id"], "Сейчас ничего не качается.")


async def handle_message(msg):
    if msg.get("text") is None:
        return
    text = msg["text"].strip()
    chat_id = msg["chat"]["id"]
    user_id = (msg.get("from") or {}).get("id", 0)

    if text.startswith("/start"):
        return await cmd_start(msg)
    if text.startswith("/help"):
        return await cmd_help(msg)
    if text.startswith("/stats"):
        return await cmd_stats(msg)
    if text.startswith("/cancel"):
        return await cmd_cancel(msg)
    if text.startswith("/"):
        return await send(chat_id, "Не знаю такой команды. /help — что я умею.")

    urls = find_urls(text)
    if not urls:
        return await send(chat_id, "Пришли ссылку на TikTok 🎬 (/help — как пользоваться)")

    if RUNNING.get(chat_id) and RUNNING[chat_id].returncode is None:
        return await send(chat_id, "Дождись окончания текущего скачивания или напиши /cancel.")

    if db_rate(user_id) >= RATE_LIMIT:
        return await send(chat_id, "Лимит: %d скачиваний в час. Попробуй позже." % RATE_LIMIT)

    urls = urls[:MAX_URLS]
    frag = parse_fragment(text)
    item = parse_item(text)

    for url in urls:
        jid = uuid.uuid4().hex[:8]
        m = await send(chat_id, "🔎 Смотрю видео...", reply_to=msg["message_id"])
        if not m:
            return
        msg_id = m["message_id"]
        try:
            info = await asyncio.wait_for(fetch_info(url, item), timeout=60)
        except Exception as e:
            await edit(chat_id, msg_id, "❌ Не получилось: <code>%s</code>" % html.escape(str(e)[:300]))
            continue
        h = video_heights(info)
        PENDING[jid] = {"chat_id": chat_id, "user_id": user_id, "url": url,
                        "frag": frag, "item": item, "msg_id": msg_id,
                        "info": info, "heights": h}
        title = html.escape((info.get("title") or "?")[:120])
        if h:
            await edit(chat_id, msg_id, "<b>%s</b>\nВыбери качество:" % title, build_kb(jid, h))
        else:
            await edit(chat_id, msg_id, "<b>%s</b>\nКачество определить не удалось — качаю исходник или бери аудио:" % title,
                       [[{"text": "Исходник", "callback_data": jid + ":v:src"}]] +
                       [[{"text": "MP3 320", "callback_data": jid + ":a:320"},
                         {"text": "M4A", "callback_data": jid + ":a:m4a"}]])


async def handle_cb(cb):
    data = cb.get("data") or ""
    cb_id = cb["id"]
    msg = cb.get("message") or {}
    chat_id = msg.get("chat", {}).get("id")
    user_id = (cb.get("from") or {}).get("id", 0)
    parts = data.split(":")
    if len(parts) != 3:
        return await answer_cb(cb_id, "Устаревшая кнопка")
    jid, action, value = parts
    cfg = PENDING.pop(jid, None)
    if not cfg or action not in ("v", "a"):
        return await answer_cb(cb_id, "Кнопка уже неактивна")
    if cfg["chat_id"] != chat_id or cfg["user_id"] != user_id:
        return await answer_cb(cb_id, "Это не твои кнопки 🙂")

    await answer_cb(cb_id)
    if action == "v":
        if value == "src":
            quality = ("v", "9999")
        elif int(value) in cfg["heights"]:
            quality = ("v", value)
        else:
            avail = ", ".join("%dр" % h for h in cfg["heights"]) or "исходник"
            await edit(chat_id, cfg["msg_id"], "Такого качества нет. Доступно: %s" % avail)
            return
    else:
        if value not in ("320", "192", "m4a"):
            return
        if value != "m4a" and not FFMPEG:
            await edit(chat_id, cfg["msg_id"], "ffmpeg не установлен — доступно только M4A.")
            return
        quality = ("a", value)

    if RUNNING.get(chat_id) and RUNNING[chat_id].returncode is None:
        await edit(chat_id, cfg["msg_id"], "Сначала дождись текущего скачивания или /cancel.")
        return

    await edit(chat_id, cfg["msg_id"], "⬇️ Скачиваю...")
    try:
        path, kind = await run_download(cfg, quality)
        await send_result(cfg, path, kind, cfg["info"])
    except asyncio.CancelledError:
        await edit(chat_id, cfg["msg_id"], "Скачивание отменено.")
        shutil.rmtree(TEMP_DIR / ("job_" + jid), ignore_errors=True)
    except Exception as e:
        log.exception("download failed")
        await edit(chat_id, cfg["msg_id"], "❌ Ошибка: <code>%s</code>" % html.escape(str(e)[:300]))
        shutil.rmtree(TEMP_DIR / ("job_" + jid), ignore_errors=True)


# ---------------- очистка ----------------

async def cleaner():
    while True:
        try:
            now = time.time()
            for d in (TEMP_DIR, FILES_DIR):
                if not d.exists():
                    continue
                for p in d.iterdir():
                    ttl = LINK_TTL if d is FILES_DIR else TMP_TTL
                    if p.is_dir() and now - p.stat().st_mtime > ttl:
                        shutil.rmtree(p, ignore_errors=True)
                    elif p.is_file() and now - p.stat().st_mtime > ttl:
                        p.unlink(missing_ok=True)
            dead = [t for t, (_, ts) in DIRECT.items() if now - ts > LINK_TTL]
            for t in dead:
                DIRECT.pop(t, None)
        except Exception as e:
            log.warning("cleaner: %s", e)
        await asyncio.sleep(300)


# ---------------- веб-часть (опционально: вебхук + прямые ссылки) ----------------

async def h_webhook(request):
    if WEBHOOK_SECRET and request.headers.get("X-Telegram-Bot-Api-Secret-Token") != WEBHOOK_SECRET:
        return aiohttp.web.Response(status=403)
    try:
        upd = await request.json()
    except Exception:
        return aiohttp.web.Response(status=400)
    asyncio.ensure_future(dispatch(upd))
    return aiohttp.web.Response(text="OK")


async def h_file(request):
    token = request.match_info["token"].split(".")[0]
    entry = DIRECT.get(token)
    if not entry or time.time() - entry[1] > LINK_TTL:
        return aiohttp.web.Response(status=404, text="Ссылка истекла")
    path = entry[0]
    if not path.exists():
        return aiohttp.web.Response(status=404, text="Файл удалён")
    return aiohttp.web.FileResponse(path)


async def dispatch(upd):
    if "message" in upd and upd["message"]:
        await handle_message(upd["message"])
    elif "callback_query" in upd and upd["callback_query"]:
        await handle_cb(upd["callback_query"])


async def polling():
    offset = 0
    log.info("Режим: long polling")
    while True:
        try:
            res = await api("getUpdates", {"offset": offset, "timeout": 25,
                                           "allowed_updates": ["message", "callback_query"]},
                            timeout=35)
            for upd in res or []:
                offset = max(offset, upd["update_id"] + 1)
                await dispatch(upd)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("polling: %s", e)
            await asyncio.sleep(3)


# ---------------- запуск ----------------

async def main():
    global SESSION
    for d in (TEMP_DIR, FILES_DIR):
        d.mkdir(parents=True, exist_ok=True)
    SESSION = aiohttp.ClientSession()

    me = await api("getMe")
    log.info("Бот @%s запущен", me.get("username"))
    if FFMPEG is None:
        log.warning("ffmpeg не найден — часть функций ограничена")

    asyncio.ensure_future(cleaner())

    if WEBHOOK_URL:
        p = {"url": WEBHOOK_URL + "/webhook", "allowed_updates": ["message", "callback_query"]}
        if WEBHOOK_SECRET:
            p["secret_token"] = WEBHOOK_SECRET
        await api("setWebhook", p)
        log.info("Вебхук: %s", WEBHOOK_URL)
        app = aiohttp.web.Application()
        app.router.add_post("/webhook", h_webhook)
        app.router.add_get("/f/{token}", h_file)
        runner = aiohttp.web.AppRunner(app)
        await runner.setup()
        site = aiohttp.web.TCPSite(runner, "0.0.0.0", PORT)
        await site.start()
        log.info("Веб-сервер слушает порт %d", PORT)
    else:
        await api("deleteWebhook", {"drop_pending_updates": False})
        await polling()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
