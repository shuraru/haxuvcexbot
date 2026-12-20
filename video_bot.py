# -*- coding: utf-8 -*-
# Video Download Bot - server edition
# aiohttp + yt-dlp. Long polling или webhook. systemd-ready.

import asyncio
import logging
import os
import re
import secrets
import shutil
import sqlite3
import sys
import tempfile
import time
from collections import defaultdict, deque
from urllib.parse import urlparse

import aiohttp
from aiohttp import web

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def load_env():
    for name in (".env", "env.txt"):
        path = os.path.join(BASE_DIR, name)
        if os.path.isfile(path):
            print("Конфиг: " + path)
            with open(path, "r", encoding="utf-8-sig") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
            break


load_env()

TOKEN = os.getenv("MAIN_BOT_TOKEN", "").strip()
COOKIES_FILE = os.getenv("COOKIES_FILE", "").strip()
PUBLIC_URL = os.getenv("PUBLIC_URL", "").strip().rstrip("/")
WEBHOOK_URL = os.getenv("WEBHOOK_URL", "").strip()
MAX_FILE_MB = int(os.getenv("MAX_FILE_MB", "50"))
MAX_CACHE_MB = int(os.getenv("MAX_CACHE_MB", "1000"))
DOWNLOADS_PER_HOUR = int(os.getenv("DOWNLOADS_PER_HOUR", "20"))
BLACKLIST = [d.strip().lower() for d in os.getenv("BLACKLIST_DOMAINS", "").split(",") if d.strip()]
LINK_TTL = 24 * 3600
PORT = int(os.getenv("PORT", "8080"))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("videobot")

if not TOKEN:
    print("Ошибка: задайте MAIN_BOT_TOKEN в .env")
    sys.exit(1)

API = "https://api.telegram.org/bot" + TOKEN

try:
    HAS_FFMPEG = shutil.which("ffmpeg") is not None
except Exception:
    HAS_FFMPEG = False
if not HAS_FFMPEG:
    log.warning("ffmpeg не найден: mp3 недоступен, аудио будет только в m4a")

TMP_ROOT = os.path.join(tempfile.gettempdir(), "videobot_jobs")
FILES_DIR = os.path.join(BASE_DIR, "files")
os.makedirs(TMP_ROOT, exist_ok=True)
os.makedirs(FILES_DIR, exist_ok=True)

DB_PATH = os.path.join(BASE_DIR, "stats.sqlite")
db = sqlite3.connect(DB_PATH)
db.execute(
    "CREATE TABLE IF NOT EXISTS downloads ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, platform TEXT,"
    "quality TEXT, size INTEGER, created REAL)"
)
db.commit()

# Состояние в памяти
STATES = {}   # message_id меню -> dict(url, item, section, heights, done, chat_id)
LINKS = {}    # token -> dict(path, name, expires)
USER_HITS = defaultdict(deque)

URL_RE = re.compile(r"https?://\S+|www\.\S+")
ITEM_RE = re.compile(r"#(\d+(?:\s*-\s*\d+)?)")
RANGE_RE = re.compile(r"(\d{1,2}:\d{2}(?::\d{2})?)\s*-\s*(\d{1,2}:\d{2}(?::\d{2})?)")


class DownloadError(Exception):
    pass


# ---------- Telegram API ----------

session: aiohttp.ClientSession = None


async def tg(method, payload=None, timeout=60):
    try:
        async with session.post(
            API + "/" + method,
            json=payload or {},
            timeout=aiohttp.ClientTimeout(total=timeout),
        ) as r:
            return await r.json(content_type=None)
    except asyncio.TimeoutError:
        return {"ok": False, "description": "Таймаут соединения с Telegram"}
    except Exception as e:
        return {"ok": False, "description": "Ошибка сети: " + str(e)}


async def send_message(chat_id, text, reply_markup=None, reply_to=None):
    payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML"}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    if reply_to:
        payload["reply_to_message_id"] = reply_to
    return await tg("sendMessage", payload)


async def edit_message(chat_id, message_id, text, reply_markup="omit"):
    payload = {"chat_id": chat_id, "message_id": message_id, "text": text, "parse_mode": "HTML"}
    if reply_markup != "omit":
        payload["reply_markup"] = reply_markup
    return await tg("editMessageText", payload)


async def delete_message(chat_id, message_id):
    await tg("deleteMessage", {"chat_id": chat_id, "message_id": message_id})


async def answer_query(qid, text=None, alert=False):
    payload = {"callback_query_id": qid}
    if text:
        payload["text"] = text
        payload["show_alert"] = alert
    await tg("answerCallbackQuery", payload)


async def send_chat_action(chat_id, action):
    await tg("sendChatAction", {"chat_id": chat_id, "action": action})


# ---------- Утилиты ----------

def human_size(n):
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if n < 1024 or unit == "ГБ":
            return ("%.1f" % n).rstrip("0").rstrip(".") + " " + unit
        n /= 1024.0


def platform_of(url):
    u = url.lower()
    if "tiktok" in u:
        return "TikTok"
    if "instagram" in u:
        return "Instagram"
    if "youtu" in u:
        return "YouTube"
    host = urlparse(url if "://" in url else "https://" + url).hostname or ""
    return host


def parse_ts(t):
    parts = t.split(":")
    if not all(p.isdigit() for p in parts):
        return None
    sec = 0
    for p in parts:
        sec = sec * 60 + int(p)
    return sec


def fmt_ts(sec):
    h = sec // 3600
    m = (sec % 3600) // 60
    s = sec % 60
    if h:
        return "%d:%02d:%02d" % (h, m, s)
    return "%d:%02d" % (m, s)


def parse_suffix(text):
    # Вытаскивает URL, номер плейлиста (#3 / #3-5) и отрезок времени (1:20-2:05)
    m = URL_RE.search(text)
    if not m:
        return None
    url = m.group(0)
    rest = (text[: m.start()] + text[m.end():])
    if url.startswith("www."):
        url = "https://" + url
    item = None
    section = None
    im = ITEM_RE.search(rest)
    if im:
        item = im.group(1).replace(" ", "")
    rm = RANGE_RE.search(rest)
    if rm:
        a, b = parse_ts(rm.group(1)), parse_ts(rm.group(2))
        if a is not None and b is not None and b > a:
            section = "*" + fmt_ts(a) + "-" + fmt_ts(b)
    return url, item, section


def check_domain(url):
    host = (urlparse(url).hostname or "").lower()
    for bad in BLACKLIST:
        if host == bad or host.endswith("." + bad):
            return bad
    return None


# ---------- Статистика ----------

def record_stat(user_id, platform, quality, size):
    try:
        db.execute(
            "INSERT INTO downloads (user_id, platform, quality, size, created) VALUES (?,?,?,?,?)",
            (user_id, platform, quality, size, time.time()),
        )
        db.commit()
    except Exception as e:
        log.warning("stats: %s", e)


def stats_text():
    total, total_size = db.execute("SELECT COUNT(*), COALESCE(SUM(size),0) FROM downloads").fetchone()
    if not total:
        return "Пока ничего не скачивали 🙂"
    lines = ["📊 Статистика за всё время:", "Всего: " + str(total) + " (" + human_size(total_size) + ")"]
    rows = db.execute("SELECT platform, COUNT(*) c FROM downloads GROUP BY platform ORDER BY c DESC LIMIT 5").fetchall()
    lines.append("Платформы: " + ", ".join(p + " — " + str(c) for p, c in rows))
    rows = db.execute("SELECT quality, COUNT(*) c FROM downloads GROUP BY quality ORDER BY c DESC LIMIT 5").fetchall()
    lines.append("Качество: " + ", ".join(q + " — " + str(c) for q, c in rows))
    return "\n".join(lines)


# ---------- yt-dlp ----------

def add_cookies(cmd):
    if COOKIES_FILE and os.path.isfile(COOKIES_FILE):
        cmd += ["--cookies", COOKIES_FILE]
    return cmd


async def fetch_info(url, item):
    cmd = ["yt-dlp", "-J", "--no-warnings"]
    if item:
        cmd += ["--playlist-items", item]
    else:
        cmd += ["--no-playlist"]
    cmd = add_cookies(cmd)
    cmd.append(url)
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        out, err = await asyncio.wait_for(proc.communicate(), 90)
    except asyncio.TimeoutError:
        raise DownloadError("Слишком долго получаю данные о видео (таймаут)")
    if proc.returncode != 0:
        raise DownloadError(err.decode(errors="ignore")[-500:].strip() or "не удалось прочитать данные видео")
    try:
        data = json.loads(out.decode(errors="ignore"))
    except Exception:
        raise DownloadError("не удалось разобрать ответ yt-dlp")
    if data.get("_type") == "playlist":
        entries = data.get("entries") or []
        if not entries:
            raise DownloadError("плейлист пуст")
        data = entries[0]
    if not data:
        raise DownloadError("пустой ответ")
    return data


def heights_of(info):
    hs = set()
    for f in info.get("formats") or []:
        if f.get("height") and f.get("vcodec") != "none":
            hs.add(int(f["height"]))
    return sorted(hs, reverse=True)


def video_title(info):
    t = info.get("title") or "video"
    return re.sub(r'[\\/:*?"<>|]+', " ", t).strip()[:100] or "video"


OUT_TMPL = "%(title).120B.%(ext)s"


def build_cmd(url, item, section, quality, audio_br, out_dir):
    out = os.path.join(out_dir, OUT_TMPL)
    cmd = ["yt-dlp", "--no-warnings", "--newline", "--windows-filenames"]
    cmd = add_cookies(cmd)
    if item:
        cmd += ["--playlist-items", item]
    else:
        cmd += ["--no-playlist"]
    if section:
        if not HAS_FFMPEG:
            raise DownloadError("для вырезки фрагмента нужен ffmpeg (apt install ffmpeg)")
        cmd += ["--download-sections", section, "--force-keyframes-at-cuts"]
    if audio_br:
        cmd += ["-f", "ba/b", "-o", out]
        if HAS_FFMPEG:
            cmd += ["-x", "--audio-format", "mp3", "--audio-quality", str(audio_br) + "K"]
    elif quality == "best":
        if HAS_FFMPEG:
            cmd += ["-f", "bv*+ba/b", "-o", out]
        else:
            cmd += ["-f", "b[ext=mp4]/b", "-o", out]
    else:
        h = int(quality)
        if HAS_FFMPEG:
            sel = "bv*[height<=%d][ext=mp4]+ba[ext=m4a]/bv*[height<=%d]+ba/b[height<=%d]" % (h, h, h)
        else:
            sel = "b[height<=%d][ext=mp4]/b[height<=%d]/b" % (h, h)
        cmd += ["-f", sel, "-o", out]
    cmd += ["--no-mtime"]
    if HAS_FFMPEG and not audio_br:
        cmd += ["--write-thumbnail", "--convert-thumbnails", "jpg"]
    cmd.append(url)
    return cmd


async def run_download(cmd, out_dir, chat_id, msg_id):
    err_path = os.path.join(out_dir, "err.log")
    with open(err_path, "wb") as errf:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=errf
        )
        percent, speed = "", ""
        last_edit = 0.0
        try:
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                s = line.decode(errors="ignore").strip()
                if s.startswith("PROG|"):
                    parts = s.split("|")
                    if len(parts) >= 3:
                        percent, speed = parts[1].strip(), parts[2].strip()
                        now = time.time()
                        if chat_id and msg_id and now - last_edit >= 3:
                            last_edit = now
                            await edit_message(
                                chat_id, msg_id,
                                "⏬ Скачиваю: " + percent + (" · " + speed if speed else ""),
                            )
            try:
                await asyncio.wait_for(proc.wait(), 900)
            except asyncio.TimeoutError:
                proc.kill()
                raise DownloadError("скачивание заняло слишком много времени (15 мин) — отменил")
        finally:
            if proc.returncode is None:
                proc.kill()
    if proc.returncode != 0:
        with open(err_path, "r", errors="ignore") as f:
            tail = f.read()[-600:].strip()
        raise DownloadError(tail or "yt-dlp завершился с ошибкой")
    files = [
        os.path.join(out_dir, f)
        for f in os.listdir(out_dir)
        if os.path.isfile(os.path.join(out_dir, f)) and not f.endswith(".log")
    ]
    if not files:
        raise DownloadError("файл не появился в папке после скачивания")
    return max(files, key=os.path.getsize)


# ---------- Отправка ----------

async def send_media(chat_id, path, is_audio, title, reply_to=None):
    thumb = _find_thumb(path)
    form = aiohttp.FormData()
    form.add_field("chat_id", str(chat_id))
    if is_audio:
        method = "sendAudio"
        form.add_field("title", title[:64])
    else:
        method = "sendVideo"
        form.add_field("supports_streaming", "true")
    if reply_to:
        form.add_field("reply_to_message_id", str(reply_to))
    with open(path, "rb") as f:
        ct = "audio/mpeg" if is_audio else "video/mp4"
        form.add_field(
            "audio" if is_audio else "video",
            f,
            filename=os.path.basename(path),
            content_type=ct,
        )
        extra = None
        if thumb and not is_audio:
            extra = open(thumb, "rb")
            form.add_field("thumbnail", extra, filename="thumb.jpg", content_type="image/jpeg")
        async with session.post(
            API + "/" + method,
            data=form,
            timeout=aiohttp.ClientTimeout(total=600),
        ) as r:
            res = await r.json(content_type=None)
        if extra:
            extra.close()
    return res


def _find_thumb(path):
    d = os.path.dirname(path)
    for f in os.listdir(d):
        if f.endswith(".jpg"):
            return os.path.join(d, f)
    return None


class _null:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


# ---------- Публичные ссылки ----------

def make_link(path, title):
    if not PUBLIC_URL:
        return None
    tok = secrets.token_hex(16)
    name = re.sub(r'[\\/:*?"<>|]+', " ", title).strip()[:80] or "file"
    name = name + os.path.splitext(path)[1]
    dest = os.path.join(FILES_DIR, tok + os.path.splitext(path)[1])
    try:
        shutil.copyfile(path, dest)
    except OSError as e:
        log.warning("copy for link: %s", e)
        return None
    LINKS[tok] = {"path": dest, "name": name, "expires": time.time() + LINK_TTL}
    return PUBLIC_URL + "/f/" + tok


# ---------- Меню качества ----------

def build_keyboard(heights):
    rows = []
    row = []
    for h in heights[:5]:
        row.append({"text": str(h) + "p", "callback_data": "q:" + str(h)})
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([{"text": "⚡️ Лучшее", "callback_data": "q:best"}])
    if HAS_FFMPEG:
        rows.append([
            {"text": "🎵 MP3 320", "callback_data": "a:320"},
            {"text": "MP3 192", "callback_data": "a:192"},
            {"text": "MP3 128", "callback_data": "a:128"},
        ])
    else:
        rows.append([{"text": "🎵 Аудио (m4a)", "callback_data": "a:m4a"}])
    return {"inline_keyboard": rows}


async def send_menu(chat_id, state):
    kb = build_keyboard(state["heights"])
    msg = await send_message(chat_id, "Выбери качество:", kb)
    if msg.get("ok"):
        mid = msg["result"]["message_id"]
        state["done"].clear()
        STATES[mid] = state
    return msg


# ---------- Скачивание по выбору ----------

def quality_label(quality, audio_br):
    if audio_br:
        if HAS_FFMPEG:
            return "mp3 " + str(audio_br)
        return "m4a"
    if quality == "best":
        return "лучшее"
    return str(quality) + "p"


async def do_download(chat_id, msg_id, state, quality, audio_br, user_id):
    label = quality_label(quality, audio_br)
    out_dir = tempfile.mkdtemp(prefix="job_", dir=TMP_ROOT)
    title = state.get("title", "video")
    try:
        cmd = build_cmd(state["url"], state["item"], state["section"], quality, audio_br, out_dir)
        log.info("Запуск: %s", " ".join(cmd))
        await send_chat_action(chat_id, "upload_video")
        path = await run_download(cmd, out_dir, chat_id, msg_id)
        size = os.path.getsize(path)
        if size > MAX_FILE_MB * 1024 * 1024:
            link = make_link(path, title)
            extra = ""
            if link:
                extra = "\n🔗 Прямая ссылка (24 ч): " + link
            else:
                extra = "\nСкачай напрямую командой:\nyt-dlp -f mp4 " + state["url"]
            await edit_message(chat_id, msg_id, "Файл " + human_size(size) + " больше лимита Telegram (" + str(MAX_FILE_MB) + " МБ)." + extra)
            return
        res = await send_media(chat_id, path, bool(audio_br), title)
        if not res.get("ok"):
            log.warning("%s не удался: %s", "sendAudio" if audio_br else "sendVideo", res.get("description"))
            res = await send_media(chat_id, path, False, title)  # запасной вариант документом
        if res.get("ok"):
            record_stat(user_id, platform_of(state["url"]), label, size)
            link = make_link(path, title)
            kb = {"inline_keyboard": [[{"text": "🎛 Другое качество", "callback_data": "menu:" + str(state["anchor"])}]]}
            text = "✅ Готово! " + human_size(size) + " · " + label
            if link:
                text += "\n🔗 Прямая ссылка (24 ч): " + link
            await send_message(chat_id, text, kb)
        else:
            await edit_message(chat_id, msg_id, "❌ Telegram не принял файл: " + str(res.get("description", ""))[:200])
    except DownloadError as e:
        await edit_message(chat_id, msg_id, "❌ Не получилось скачать (" + label + "): " + str(e)[:400])
    except Exception:
        log.exception("do_download")
        await edit_message(chat_id, msg_id, "❌ Внутренняя ошибка при скачивании. Подробности в логе.")
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)


# ---------- Callbacks ----------

async def handle_callback(cb):
    qid = cb.get("id")
    data = cb.get("data", "")
    msg = cb.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    try:
        await route_callback(qid, data, chat_id, msg.get("message_id"))
    except Exception:
        log.exception("callback")
        await answer_query(qid, "Внутренняя ошибка", alert=True)


async def route_callback(qid, data, chat_id, msg_id):
    if data.startswith("menu:"):
        try:
            mid = int(data[5:])
        except ValueError:
            await answer_query(qid, "Некорректная кнопка")
            return
        state = STATES.get(mid)
        if not state:
            await answer_query(qid, "Сессия устарела — пришли ссылку заново 🙂", alert=True)
            return
        await answer_query(qid)
        state["anchor"] = mid
        await send_menu(chat_id, state)
        return

    parts = data.split("|")
    if len(parts) != 2:
        await answer_query(qid, "Некорректная кнопка")
        return
    kind, val = parts[0], parts[1]
    try:
        mid = int(parts[1])
        kind, val = parts[0].split(":", 1)
    except ValueError:
        await answer_query(qid, "Некорректная кнопка")
        return
    state = STATES.get(mid)
    if not state:
        await answer_query(qid, "Сессия устарела — пришли ссылку заново 🙂", alert=True)
        return
    if kind == "q":
        if val != "best":
            try:
                h = int(val)
            except ValueError:
                await answer_query(qid, "Неизвестное качество", alert=True)
                return
            if h not in state["heights"]:
                avail = ", ".join(str(x) + "p" for x in state["heights"][:5]) or "только «Лучшее»"
                await answer_query(qid, "Качество " + str(h) + "p недоступно у этого видео.\nДоступны: " + avail, alert=True)
                return
    elif kind == "a":
        if val != "m4a" and not HAS_FFMPEG:
            await answer_query(qid, "mp3 недоступен: не установлен ffmpeg", alert=True)
            return
    else:
        await answer_query(qid, "Неизвестная кнопка")
        return
    key = data
    if key in state["done"]:
        await answer_query(qid, "Этот выбор уже обработан 🙂", alert=True)
        return
    state["done"].add(key)
    await answer_query(qid)
    label = "Аудио" if kind == "a" else (val if val == "best" else val + "p")
    await edit_message(chat_id, mid, "⏬ Скачиваю: " + label + "…", None)
    audio_br = None if kind == "q" else (val if val != "m4a" else "0")
    quality = val if kind == "q" else "best"
    if kind == "a" and val == "m4a":
        audio_br = "0"
    asyncio.create_task(do_download(chat_id, mid, state, quality, audio_br, state.get("user_id")))


# ---------- Обработка сообщений ----------

def user_allowed(user_id):
    hits = USER_HITS[user_id]
    now = time.time()
    while hits and hits[0] < now - 3600:
        hits.popleft()
    if len(hits) >= DOWNLOADS_PER_HOUR:
        return False
    hits.append(now)
    return True


async def process_url(chat_id, raw_text, user_id, reply_to):
    parsed = parse_suffix(raw_text)
    if not parsed:
        return
    url, item, section = parsed
    bad = check_domain(url)
    if bad:
        await send_message(chat_id, "⛔ Домен " + bad + " в чёрном списке.")
        return
    if not user_allowed(user_id):
        await send_message(chat_id, "⛔ Лимит: не больше " + str(DOWNLOADS_PER_HOUR) + " скачиваний в час.")
        return
    if "list=" in url and "youtu" in url.lower() and not item:
        await send_message(chat_id, "Это плейлист. Укажи номер: " + url + " #1 — скачаю первое видео.")
        return
    status = await send_message(chat_id, "🔎 Смотрю видео…", reply_to=reply_to)
    try:
        info = await fetch_info(url, item)
    except DownloadError as e:
        if status.get("ok"):
            await edit_message(chat_id, status["result"]["message_id"], "❌ Не удалось прочитать видео: " + str(e)[:400])
        return
    if status.get("ok"):
        await delete_message(chat_id, status["result"]["message_id"])
    title = video_title(info)
    state = {
        "url": url, "item": item, "section": section,
        "heights": heights_of(info), "done": set(),
        "user_id": user_id, "chat_id": chat_id, "title": title,
    }
    state["anchor"] = 0
    msg = await send_message(chat_id, "🎬 " + title + "\nВыбери качество:", build_keyboard(state["heights"]))
    if msg.get("ok"):
        mid = msg["result"]["message_id"]
        state["anchor"] = mid
        STATES[mid] = state


async def handle_update(update):
    msg = update.get("message")
    if msg:
        chat_id = msg["chat"]["id"]
        user_id = msg["from"]["id"] if msg.get("from") else 0
        text = (msg.get("text") or "").strip()
        if text.startswith("/start"):
            await send_message(
                chat_id,
                "Привет! Пришли ссылку на видео из TikTok, Instagram или YouTube.\n"
                "После этого выбери качество кнопками — видео, лучшее или аудио.\n\n"
                "Дополнительно:\n"
                "• ссылка 1:20-2:05 — скачать только фрагмент\n"
                "• ссылка #3 — третье видео из плейлиста\n"
                "• до 5 ссылок одним сообщением\n"
                "• /stats — статистика",
            )
            return
        if text.startswith("/help"):
            await send_message(
                chat_id,
                "Как пользоваться:\n"
                "1. Пришли ссылку (TikTok / Instagram / YouTube)\n"
                "2. Выбери качество кнопками: 1080p, 720p… или Лучшее\n"
                "3. Или аудио: MP3 320 / 192 / 128\n\n"
                "Фрагмент: ссылка 1:20-2:05\nПлейлист: ссылка #3 или #3-5\n"
                "Пакет: до 5 ссылок одним сообщением\n/stats — статистика",
            )
            return
        if text.startswith("/stats"):
            await send_message(chat_id, stats_text())
            return
        urls = URL_RE.findall(text)
        if urls:
            for u in urls[:5]:
                asyncio.create_task(process_url(chat_id, text if len(urls) == 1 else u, user_id, msg.get("message_id")))
            if len(urls) == 1:
                # одиночная ссылка уже обработана
                return
            return
        return


async def poller():
    offset = 0
    log.info("Long polling запущен")
    while True:
        try:
            data = await tg(
                "getUpdates",
                {"offset": offset, "timeout": 30, "allowed_updates": ["message", "callback_query"]},
                timeout=40,
            )
            if not data.get("ok"):
                log.error("getUpdates: %s", data.get("description"))
                await asyncio.sleep(3)
                continue
            for upd in data.get("result", []):
                offset = max(offset, upd["update_id"] + 1)
                if upd.get("message"):
                    await handle_update(upd)
                elif upd.get("callback_query"):
                    await handle_callback(upd["callback_query"])
        except Exception:
            log.exception("poller")
            await asyncio.sleep(3)


# ---------- Чистка ----------

def dir_size_mb(path):
    total = 0
    for root, _, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total / (1024 * 1024)


async def cleaner():
    while True:
        await asyncio.sleep(3600)
        now = time.time()
        for root in (TMP_ROOT, FILES_DIR):
            try:
                for name in os.listdir(root):
                    p = os.path.join(root, name)
                    try:
                        old = now - (os.path.getmtime(p) if os.path.isfile(p) else os.path.getmtime(p))
                        if old > LINK_TTL:
                            if os.path.isdir(p):
                                shutil.rmtree(p, ignore_errors=True)
                            else:
                                os.remove(p)
                    except OSError:
                        pass
            except OSError:
                pass
        for tok in list(LINKS):
            if LINKS[tok]["expires"] < now:
                LINKS.pop(tok, None)
        for mid in list(STATES):
            if len(STATES) > 500:
                STATES.pop(mid, None)
        # лимит кэша
        try:
            files = [(os.path.join(FILES_DIR, f), os.path.getmtime(os.path.join(FILES_DIR, f)))
                     for f in os.listdir(FILES_DIR)]
            files.sort(key=lambda x: x[1])
            while files and dir_size_mb(FILES_DIR) > MAX_CACHE_MB:
                p, _ = files.pop(0)
                try:
                    os.remove(p)
                except OSError:
                    pass
                for tok in list(LINKS):
                    if LINKS[tok]["path"] == p:
                        LINKS.pop(tok, None)
        except OSError:
            pass
        log.info("Чистка: кэш %.1f МБ, ссылок %d", dir_size_mb(FILES_DIR), len(LINKS))


# ---------- Веб-сервер ----------

async def health(request):
    return web.json_response({"ok": True})


WEBHOOK_SECRET = secrets.token_hex(24)


async def webhook_handler(request):
    if request.headers.get("X-Telegram-Bot-Api-Secret-Token", "") != WEBHOOK_SECRET:
        return web.Response(status=403, text="forbidden")
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": True})
    asyncio.create_task(route_update(data))
    return web.json_response({"ok": True})


async def route_update(update):
    try:
        if update.get("message"):
            await handle_update({"message": update["message"]})
        elif update.get("callback_query"):
            await handle_callback(update["callback_query"])
    except Exception:
        log.exception("route_update")


async def serve_file(request):
    tok = request.match_info["token"]
    rec = LINKS.get(tok)
    if not rec or rec["expires"] < time.time():
        return web.Response(status=404, text="Ссылка устарела или не существует")
    if not os.path.isfile(rec["path"]):
        return web.Response(status=404, text="Файл удалён")
    resp = web.FileResponse(rec["path"])
    resp.headers["Content-Disposition"] = 'attachment; filename="' + rec["name"] + '"'
    return resp


# ---------- Запуск ----------

async def main():
    global session
    session = aiohttp.ClientSession()
    me = await tg("getMe", timeout=15)
    if not me.get("ok"):
        print("ОШИБКА: токен не работает: " + str(me.get("description")))
        await session.close()
        sys.exit(1)
    log.info("Бот @%s запущен (ffmpeg: %s)", me["result"]["username"], "есть" if HAS_FFMPEG else "нет")

    await tg(
        "setMyCommands",
        {"commands": [
            {"command": "start", "description": "Начать"},
            {"command": "help", "description": "Как пользоваться"},
            {"command": "stats", "description": "Статистика"},
        ]},
    )

    app = web.Application()
    app.router.add_get("/health", health)
    app.router.add_get("/f/{token}", serve_file)
    app.router.add_post("/webhook", webhook_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    log.info("Веб-сервер слушает порт %d", PORT)

    if WEBHOOK_URL:
        await tg("deleteWebhook")
        res = await tg("setWebhook", {
            "url": WEBHOOK_URL,
            "secret_token": WEBHOOK_SECRET,
            "allowed_updates": ["message", "callback_query"],
        })
        if res.get("ok"):
            log.info("Webhook установлен: %s", WEBHOOK_URL)
        else:
            log.error("setWebhook: %s — перехожу на long polling", res.get("description"))
            await tg("deleteWebhook", {"drop_pending_updates": False})
            asyncio.create_task(poller())
    else:
        await tg("deleteWebhook", {"drop_pending_updates": False})
        asyncio.create_task(poller())

    asyncio.create_task(cleaner())
    try:
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()
        await session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("Остановка")
