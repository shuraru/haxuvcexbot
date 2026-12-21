#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
dlbot — бот для скачивания видео и аудио с TikTok / YouTube / Instagram.
Запуск на Bothost: точка входа main.py, Docker не требуется.
Зависимости ставятся автоматически из requirements.txt.
"""

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

from aiohttp import ClientSession, ClientTimeout, web
import aiohttp
from dotenv import load_dotenv

load_dotenv()

# ---------------------------------------------------------------- конфиг

def _clean(value):
    v = (value or "").strip().strip('"').strip("'").strip("`")
    return v.strip()

BOT_TOKEN = _clean(os.getenv("BOT_TOKEN", ""))
ADMIN_IDS = {int(x) for x in re.findall(r"\d+", _clean(os.getenv("ADMIN_IDS", "")))}
MAX_PER_HOUR = int(_clean(os.getenv("MAX_PER_HOUR", "")) or 10)
MAX_DURATION = int(_clean(os.getenv("MAX_DURATION", "")) or 7200)
PORT = int(_clean(os.getenv("PORT", "")) or 8080)

DATA_DIR = Path(_clean(os.getenv("DATA_DIR", "")) or "/app/data")
DATA_DIR.mkdir(parents=True, exist_ok=True)
TMP_DIR = DATA_DIR / "tmp"
TMP_DIR.mkdir(parents=True, exist_ok=True)
DB_FILE = DATA_DIR / "db.json"

BASE_URL = ""
for key in ("WEBHOOK_URL", "PUBLIC_URL", "BASE_URL", "BOT_URL", "APP_URL"):
    val = _clean(os.getenv(key, ""))
    if val:
        BASE_URL = val.rstrip("/")
        break

API = f"https://api.telegram.org/bot{BOT_TOKEN}"

# ---------------------------------------------------------------- ffmpeg

FFMPEG = None
try:
    import imageio_ffmpeg
    FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
except Exception:
    FFMPEG = shutil.which("ffmpeg")

# ---------------------------------------------------------------- логи

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("dlbot")

def mask_token(token):
    """Маска токена для лога: видно, что он пришёл и как выглядит, но не сам токен."""
    if not token:
        return "НЕ ЗАДАН (пустой)"
    parts = token.split(":", 1)
    if len(parts) == 2 and parts[0].isdigit() and len(parts[1]) >= 20:
        tail = parts[1]
        return f"{parts[0]}:{tail[:3]}...{tail[-2:]} (длина {len(token)})"
    return f"НЕПОХОЖ НА ТОКЕН: {token[:12]}... (длина {len(token)})"

# ---------------------------------------------------------------- база

def db_load():
    try:
        return json.loads(DB_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}

def db_save(db):
    try:
        DB_FILE.write_text(json.dumps(db, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception as e:
        log.error(f"Не удалось сохранить базу: {e}")

DB = db_load()

def get_lang(chat_id):
    return (DB.get("chats", {}).get(str(chat_id), {}) or {}).get("lang", "ru")

def set_lang(chat_id, lang):
    DB.setdefault("chats", {}).setdefault(str(chat_id), {})["lang"] = lang
    db_save(DB)

def check_limit(chat_id):
    now = time.time()
    history = DB.setdefault("rate", {}).setdefault(str(chat_id), [])
    history[:] = [t for t in history if now - t < 3600]
    if len(history) >= MAX_PER_HOUR:
        return False
    history.append(now)
    db_save(DB)
    return True

def bump_stats(chat_id):
    DB["stats"] = DB.get("stats", 0) + 1
    db_save(DB)

# ---------------------------------------------------------------- i18n

L = {
    "ru": {
        "choose_lang": "Выбери язык интерфейса / Choose interface language:",
        "lang_set": "Язык: русский 🇷🇺",
        "welcome": "Привет! Кидай ссылки на видео с TikTok, YouTube или Instagram — до 5 за раз.\n\n"
                   "• Выберу качество из доступных\n• Скачаю аудио (MP3 / M4A)\n• Фрагмент: напиши после ссылки, например 1:20-2:05\n• Плейлист: #3 или #3-5 после ссылки",
        "bad_link": "Не нашёл ни одной поддерживаемой ссылки (TikTok / YouTube / Instagram).",
        "too_many": "Максимум 5 ссылок за раз — лишние отброшены.",
        "limit": f"Лимит: {MAX_PER_HOUR} скачиваний в час. Подожди немного.",
        "getting_info": "Смотрю видео…",
        "too_long": f"Видео длиннее {MAX_DURATION // 60} мин — не потяну.",
        "formats": "Доступные качества:",
        "audio_section": "Аудио:",
        "with_sound": "со звуком",
        "no_sound": "без звука — склею",
        "frag_note": "Фрагмент: {frag}",
        "playlist_note": "Плейлист: №{n}",
        "downloading": "Скачиваю… {pct}",
        "done": "Готово! Файл: {name} ({size} МБ)",
        "too_big": "Файл больше 50 МБ — Telegram не пропустит. Вот прямая ссылка на источник:\n{url}",
        "failed": "Не получилось скачать: {err}",
        "cancelled": "Скачивание отменено.",
        "nothing_to_cancel": "Сейчас ничего не качается.",
        "stats": "Скачано всего: {n}\nЛимит в час: {used}/{max}",
        "only_start": "Работает команда /start и ссылки на видео.",
        "err_report": "Ошибка у пользователя {user}: {err}",
    },
    "en": {
        "choose_lang": "Выбери язык интерфейса / Choose interface language:",
        "lang_set": "Language: English 🇬🇧",
        "welcome": "Hi! Send links to TikTok, YouTube or Instagram videos — up to 5 at once.\n\n"
                   "• I'll pick from available qualities\n• Audio download (MP3 / M4A)\n• Fragment: add e.g. 1:20-2:05 after the link\n• Playlist: #3 or #3-5 after the link",
        "bad_link": "No supported links found (TikTok / YouTube / Instagram).",
        "too_many": "Max 5 links per message — extras dropped.",
        "limit": f"Limit: {MAX_PER_HOUR} downloads per hour. Please wait.",
        "getting_info": "Checking video…",
        "too_long": f"Video is longer than {MAX_DURATION // 60} min — too big for me.",
        "formats": "Available qualities:",
        "audio_section": "Audio:",
        "with_sound": "with sound",
        "no_sound": "no sound — I'll merge",
        "frag_note": "Fragment: {frag}",
        "playlist_note": "Playlist: #{n}",
        "downloading": "Downloading… {pct}",
        "done": "Done! File: {name} ({size} MB)",
        "too_big": "File is over 50 MB — Telegram won't take it. Direct source link:\n{url}",
        "failed": "Download failed: {err}",
        "cancelled": "Download cancelled.",
        "nothing_to_cancel": "Nothing is downloading right now.",
        "stats": "Total downloads: {n}\nHourly limit: {used}/{max}",
        "only_start": "Commands: /start, /lang, /stats, /cancel — plus video links.",
        "err_report": "Error for user {user}: {err}",
    },
}

def t(chat_id, key, **kw):
    text = L[get_lang(chat_id)].get(key) or L["ru"].get(key) or key
    return text.format(**kw) if kw else text

# ---------------------------------------------------------------- TG API

_session = None

async def _get_session():
    global _session
    if _session is None or _session.closed:
        _session = ClientSession(timeout=ClientTimeout(total=180))
    return _session

async def tg(method, payload=None):
    body = payload or {}
    s = await _get_session()
    for attempt in range(3):
        try:
            async with s.post(f"{API}/{method}", json=body) as r:
                data = await r.json(content_type=None)
                if not isinstance(data, dict):
                    data = {"ok": False, "error_code": -1, "description": "bad response"}
                if data.get("ok") or data.get("error_code") != 429:
                    return data
                wait = (data.get("parameters") or {}).get("retry_after", 3)
                await asyncio.sleep(wait)
        except Exception as e:
            if attempt == 2:
                return {"ok": False, "error_code": -1, "description": str(e)}
            await asyncio.sleep(2)
    return {"ok": False, "error_code": -1, "description": "retries exhausted"}

async def send_message(chat_id, text, kb=None):
    payload = {"chat_id": chat_id, "text": text[:4000]}
    if kb:
        payload["reply_markup"] = {"inline_keyboard": kb}
    return await tg("sendMessage", payload)

async def edit_message(chat_id, message_id, text, kb=None):
    payload = {"chat_id": chat_id, "message_id": message_id, "text": text[:4000]}
    if kb:
        payload["reply_markup"] = {"inline_keyboard": kb}
    return await tg("editMessageText", payload)

async def answer_callback(callback_id, text=None):
    return await tg("answerCallbackQuery", {"callback_query_id": callback_id, "text": text or ""})

async def report_error(chat_id, err):
    log.error(f"Ошибка у {chat_id}: {err}")
    for admin in ADMIN_IDS:
        try:
            await send_message(admin, t(admin, "err_report", user=chat_id, err=str(err)[:800]))
        except Exception:
            pass

# ---------------------------------------------------------------- парсинг

URL_RE = re.compile(r"https?://[^\s<>\"]+", re.IGNORECASE)
DOMAIN_RE = re.compile(
    r"https?://(?:[\w-]+\.)*(youtube\.com|youtu\.be|tiktok\.com|instagram\.com|instagr\.am)/\S+",
    re.IGNORECASE,
)
FRAG_RE = re.compile(r"\b(\d{1,2}:)?\d{1,2}:\d{2}\s*-\s*(?:(\d{1,2}:)?\d{1,2}:\d{2})?")
PLAYLIST_RE = re.compile(r"#(\d+)(?:\s*-\s*(\d+))?\b")

def parse_links(text, limit=5):
    urls, skipped = [], 0
    for m in URL_RE.finditer(text or ""):
        if DOMAIN_RE.match(m.group(0)):
            if len(urls) < limit:
                urls.append(m.group(0).rstrip(".,)"))
            else:
                skipped += 1
    return urls, skipped

def _ts(part):
    parts = part.split(":")
    parts = [int(p) for p in parts]
    if len(parts) == 3:
        return parts[0] * 3600 + parts[1] * 60 + parts[2]
    if len(parts) == 2:
        return parts[0] * 60 + parts[1]
    return parts[0]

def parse_fragment(text):
    """'1:20-2:05' -> (80, 125); '2:00-' -> (120, None); None если фрагмента нет."""
    m = FRAG_RE.search(text or "")
    if not m:
        return None
    start = _ts(m.group(0).split("-")[0].strip())
    end_raw = m.group(0).split("-", 1)[1].strip()
    end = _ts(end_raw) if end_raw else None
    if end is not None and end <= start:
        return None
    return (start, end)

def parse_playlist_index(text):
    m = PLAYLIST_RE.search(text or "")
    if not m:
        return None
    a = int(m.group(1))
    b = int(m.group(2)) if m.group(2) else a
    return (a, b) if b >= a >= 1 else None

# ---------------------------------------------------------------- yt-dlp

def _yt_env():
    env = dict(os.environ)
    if FFMPEG:
        env["PATH"] = str(Path(FFMPEG).parent) + os.pathsep + env.get("PATH", "")
    return env

def ytdlp_json(url, playlist_args):
    args = [
        "yt-dlp", "-J", "--no-warnings", "--no-check-certificates",
        *playlist_args, "--", url,
    ]
    log.info(f"yt-dlp INFO: {' '.join(args)}")
    p = subprocess.run(args, capture_output=True, text=True, timeout=120, env=_yt_env())
    if p.returncode != 0:
        raise RuntimeError((p.stderr or "yt-dlp failed").strip()[:400])
    return json.loads(p.stdout)

def _pick_entries(info, rng):
    entries = info.get("entries") or []
    entries = [e for e in entries if e]
    if not rng:
        return entries[0] if entries else None
    a, b = rng
    picked = entries[a - 1:b]
    return picked[0] if picked else (entries[0] if entries else None)

def build_format_menu(info):
    """Из реального списка форматов собирает меню: лучшие варианты на каждое разрешение."""
    formats = [f for f in (info.get("formats") or []) if f]
    best_audio = None
    for f in formats:
        if f.get("vcodec") in (None, "none") and f.get("acodec") not in (None, "none"):
            if best_audio is None or (f.get("abr") or 0) > (best_audio.get("abr") or 0):
                best_audio = f

    def fsize(f):
        return f.get("filesize") or f.get("filesize_approx") or 0

    heights = {}
    for f in formats:
        note = (f.get("format_note") or "").lower()
        ext = (f.get("ext") or "").lower()
        vcodec = f.get("vcodec")
        acodec = f.get("acodec")
        if "storyboard" in note or ext == "mhtml":
            continue
        if vcodec in (None, "none") and acodec in (None, "none"):
            continue
        if vcodec in (None, "none"):
            continue
        h = f.get("height")
        if not h or h > 2160:
            continue
        combined = acodec not in (None, "none")
        cand = heights.get(h)
        score = (1 if combined else 0, f.get("tbr") or 0)
        if cand is None or score > cand[0]:
            size = fsize(f)
            if not combined and best_audio:
                size += fsize(best_audio)
            heights[h] = (score, f, combined, size)

    menu = []
    for h in sorted(heights, reverse=True):
        score, f, combined, size = heights[h]
        if combined:
            selector = str(f["format_id"])
        elif best_audio:
            selector = f"{f['format_id']}+{best_audio['format_id']}"
        else:
            selector = str(f["format_id"])
        mb = round(size / (1024 * 1024)) if size else 0
        note = "🔊 " + ("+" if not combined else "")  # placeholders replaced below
        label = f"{h}p · {mb} МБ · {'со звуком' if combined else 'без звука — склею'}"
        menu.append({"label": label, "selector": selector, "direct_url": f.get("url") or "", "mb": mb})
    return menu[:8]

AUDIO_OPTIONS = [
    ("mp3_320", "🎵 MP3 320 kbps"),
    ("mp3_192", "🎵 MP3 192 kbps"),
    ("m4a", "🎵 M4A (оригинал)"),
]

def ytdlp_download(job, selector=None, audio=None):
    outdir = TMP_DIR / job["id"]
    outdir.mkdir(parents=True, exist_ok=True)
    out = outdir / "%(title).80B.%(ext)s"
    args = ["yt-dlp", "--no-warnings", "--no-check-certificates", "--newline",
            "--ffmpeg-location", FFMPEG or "ffmpeg", "-N", "4",
            "-o", str(out)]
    if audio:
        args += ["-f", "bestaudio/best", "-x", "--audio-format", audio["fmt"]]
        if audio["fmt"] == "mp3":
            args += ["--audio-quality", audio["quality"]]
        if job.get("frag"):
            args += ["--download-sections", f"*{job['frag'][0]}-{job['frag'][1] or ''}",
                     "--force-keyframes-at-cuts"]
    else:
        args += ["-f", selector or "bv*+ba/b"]
        if job.get("frag"):
            args += ["--download-sections", f"*{job['frag'][0]}-{job['frag'][1] or ''}",
                     "--force-keyframes-at-cuts"]
    args += ["--", job["url"]]
    log.info(f"yt-dlp DL: {' '.join(args)}")
    return subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, env=_yt_env())

def find_result_file(outdir):
    files = [p for p in Path(outdir).iterdir() if p.is_file() and not p.name.endswith(".part")]
    return max(files, key=lambda p: p.stat().st_size) if files else None

# ---------------------------------------------------------------- задачи

JOBS = {}
ACTIVE = {}  # chat_id -> job_id

def new_job(chat_id, url, frag, lang):
    jid = uuid.uuid4().hex[:8]
    JOBS[jid] = {
        "id": jid, "chat_id": chat_id, "url": url, "frag": frag,
        "lang": lang, "cancel": False,
    }
    return JOBS[jid]

# ---------------------------------------------------------------- обработчики

def lang_kb():
    return [[{"text": "🇷🇺 Русский", "callback_data": "lang:ru"},
             {"text": "🇬🇧 English", "callback_data": "lang:en"}]]

async def handle_start(chat_id):
    await send_message(chat_id, L[get_lang(chat_id)]["choose_lang"], kb=lang_kb())

async def handle_lang_callback(chat_id, callback_id, value):
    set_lang(chat_id, value)
    await answer_callback(callback_id, t(chat_id, "lang_set"))
    await send_message(chat_id, t(chat_id, "welcome"))

async def handle_message(msg):
    chat_id = msg["chat"]["id"]
    text = msg.get("text") or ""
    if text.startswith("/start"):
        await handle_start(chat_id)
        return
    if text.startswith("/lang"):
        await handle_start(chat_id)
        return
    if text.startswith("/stats"):
        used = len(DB.get("rate", {}).get(str(chat_id), []))
        await send_message(chat_id, t(chat_id, "stats", n=DB.get("stats", 0), used=used, max=MAX_PER_HOUR))
        return
    if text.startswith("/cancel"):
        jid = ACTIVE.get(chat_id)
        if jid and jid in JOBS:
            JOBS[jid]["cancel"] = True
            await send_message(chat_id, t(chat_id, "cancelled"))
        else:
            await send_message(chat_id, t(chat_id, "nothing_to_cancel"))
        return
    if text.startswith("/"):
        await send_message(chat_id, t(chat_id, "only_start"))
        return

    urls, skipped = parse_links(text)
    if not urls:
        await send_message(chat_id, t(chat_id, "bad_link"))
        return
    if skipped:
        await send_message(chat_id, t(chat_id, "too_many"))
    if not check_limit(chat_id):
        await send_message(chat_id, t(chat_id, "limit"))
        return

    frag = parse_fragment(text)
    playlist = parse_playlist_index(text)

    notice = await send_message(chat_id, t(chat_id, "getting_info"))
    for url in urls:
        try:
            playlist_args = ["--yes-playlist"] if playlist else ["--no-playlist"]
            info = ytdlp_json(url, playlist_args)
            if info.get("entries"):
                entry = _pick_entries(info, playlist)
                if not entry:
                    continue
                info = entry
            dur = info.get("duration") or 0
            if dur and dur > MAX_DURATION:
                await send_message(chat_id, t(chat_id, "too_long"))
                continue
            menu = build_format_menu(info)
            if not menu:
                await send_message(chat_id, t(chat_id, "failed", err="нет доступных форматов"))
                continue
            job = new_job(chat_id, info.get("webpage_url") or url, frag, get_lang(chat_id))
            job["info"] = {"title": info.get("title", ""), "duration": dur}
            job["menu_cached"] = menu
            kb = [[{"text": m["label"], "callback_data": f"fmt:{job['id']}:{i}"}]
                  for i, m in enumerate(menu)]
            audio_rows = [[{"text": lbl, "callback_data": f"aud:{job['id']}:{key}"}]
                          for key, lbl in AUDIO_OPTIONS]
            caption = t(chat_id, "formats")
            if frag:
                caption += "\n" + t(chat_id, "frag_note", frag=f"{frag[0]}-{frag[1] or ''}")
            if playlist:
                caption += "\n" + t(chat_id, "playlist_note", n=playlist[0])
            await send_message(chat_id, caption, kb=kb + audio_rows)
        except Exception as e:
            await report_error(chat_id, e)
            await send_message(chat_id, t(chat_id, "failed", err=str(e)[:300]))
    if notice.get("ok"):
        try:
            await tg("deleteMessage", {"chat_id": chat_id, "message_id": notice["result"]["message_id"]})
        except Exception:
            pass

async def run_download(job, selector=None, audio=None):
    chat_id = job["chat_id"]
    ACTIVE[chat_id] = job["id"]
    proc = None
    try:
        proc = ytdlp_download(job, selector, audio)
        outdir = TMP_DIR / job["id"]
        last_edit = 0.0
        last_pct = -1
        for line in proc.stdout:
            if job["cancel"]:
                proc.terminate()
                await send_message(chat_id, t(chat_id, "cancelled"))
                return
            m = re.search(r"\[download\]\s+(\d{1,3}(?:\.\d)?)%", line)
            if m:
                pct = int(float(m.group(1)))
                now = time.time()
                if pct >= last_pct + 5 and now - last_edit >= 4:
                    last_pct, last_edit = pct, now
                    await edit_message(chat_id, job["status_msg"], t(chat_id, "downloading", pct=f"{pct}%"))
        proc.wait(timeout=600)
        if proc.returncode != 0:
            raise RuntimeError("yt-dlp завершился с ошибкой")
        path = find_result_file(outdir)
        if not path:
            raise RuntimeError("файл не найден после скачивания")
        size_mb = path.stat().st_size / (1024 * 1024)
        if size_mb > 50:
            await send_message(chat_id, t(chat_id, "too_big", url=job["url"]))
        else:
            await upload_file(chat_id, path)
        bump_stats(chat_id)
    except Exception as e:
        if not job["cancel"]:
            await report_error(chat_id, e)
            await send_message(chat_id, t(chat_id, "failed", err=str(e)[:300]))
    finally:
        if proc and proc.poll() is None:
            proc.terminate()
        ACTIVE.pop(chat_id, None)
        shutil.rmtree(TMP_DIR / job["id"], ignore_errors=True)

async def upload_file(chat_id, path):
    s = await _get_session()
    kind = "audio" if path.suffix.lower() in (".mp3", ".m4a", ".opus") else "video"
    method = "sendAudio" if kind == "audio" else "sendVideo"
    field = "audio" if kind == "audio" else "video"
    data = {"chat_id": str(chat_id)}
    if kind == "video":
        data["supports_streaming"] = "true"
    fd = aiohttp.FormData()
    for k, v in data.items():
        form.add_field(k, v)
    with open(path, "rb") as f:
        form.add_field(field, f, filename=path.name)
        async with s.post(f"{API}/{method}", data=form) as r:
            resp = await r.json(content_type=None)
    if not (isinstance(resp, dict) and resp.get("ok")):
        # запасной путь — документом
        fd = aiohttp.FormData()
        form2.add_field("chat_id", str(chat_id))
        with open(path, "rb") as f2:
            form2.add_field("document", f2, filename=path.name)
            async with s.post(f"{API}/sendDocument", data=form2) as r2:
                resp2 = await r2.json(content_type=None)
        if not (isinstance(resp2, dict) and resp2.get("ok")):
            raise RuntimeError(f"не удалось отправить файл: {resp2}")

async def handle_callback(cb):
    data = cb.get("data") or ""
    chat_id = cb["message"]["chat"]["id"]
    message_id = cb["message"]["message_id"]
    if data.startswith("lang:"):
        await handle_lang_callback(chat_id, cb["id"], data.split(":", 1)[1])
        return
    parts = data.split(":")
    if len(parts) < 3:
        await answer_callback(cb["id"])
        return
    jid, arg = parts[1], ":".join(parts[2:])
    job = JOBS.get(jid)
    if not job:
        await answer_callback(cb["id"], t(chat_id, "nothing_to_cancel"))
        return
    await answer_callback(cb["id"])
    job["status_msg"] = message_id
    if data.startswith("fmt:"):
        menu = job.get("menu") or []
        try:
            idx = int(arg)
            sel = job["menu_cached"][idx]["selector"]
            direct = job["menu_cached"][idx]["direct_url"]
            job["direct_url"] = direct
        except Exception:
            return
        asyncio.create_task(run_download(job, selector=sel))
    elif data.startswith("aud:"):
        mapping = {"mp3_320": ("mp3", "320K"), "mp3_192": ("mp3", "192K"), "m4a": ("m4a", None)}
        if arg not in mapping:
            return
        fmt, quality = mapping[arg]
        asyncio.create_task(run_download(job, audio={"fmt": fmt, "quality": quality}))

# ---------------------------------------------------------------- веб-сервер

def _check_webhook_path(path):
    secret = BOT_TOKEN.split(":")[0] if ":" in BOT_TOKEN else ""
    p = path.strip("/")
    if secret and p.endswith(secret):
        return True
    return "webhook" in p.lower()

async def webhook_handler(request):
    if not _check_webhook_path(request.path):
        return web.Response(status=404, text="not found")
    try:
        update = await request.json()
    except Exception:
        return web.Response(status=400, text="bad json")
    asyncio.create_task(dispatch_update(update))
    return web.Response(status=200, text="ok")

async def health_handler(request):
    return web.Response(status=200, text="ok")

async def dispatch_update(update):
    try:
        if "message" in update:
            await handle_message(update["message"])
        elif "callback_query" in update:
            await handle_callback(update["callback_query"])
    except Exception as e:
        chat = (update.get("message") or {}).get("chat", {}) or {}
        await report_error(chat.get("id", 0), e)

# ---------------------------------------------------------------- long polling

async def long_polling():
    offset = 0
    while True:
        data = await tg("getUpdates", {"offset": offset, "timeout": 25})
        if data.get("ok"):
            for upd in data.get("result", []):
                offset = upd["update_id"] + 1
                await dispatch_update(upd)
        else:
            await asyncio.sleep(3)

# ---------------------------------------------------------------- main

async def main():
    log.info(f"BOT_TOKEN: {mask_token(BOT_TOKEN)}")
    if not BOT_TOKEN:
        log.critical("BOT_TOKEN не задан! Добавь переменную окружения BOT_TOKEN в панели Bothost.")
        sys.exit(1)

    me = await tg("getMe")
    if not me.get("ok"):
        code = me.get("error_code")
        if code == 401:
            log.critical(
                "Telegram вернул 401 Unauthorized — токен неверный или отозван. "
                "Проверь BOT_TOKEN: возьми свежий токен в @BotFather (/mybots → API Token → Copy) "
                "и впиши его в переменную окружения BOT_TOKEN без кавычек и лишних символов."
            )
            sys.exit(1)
        log.warning(f"getMe не ответил ({me}), пробую продолжить")

    username = (me.get("result") or {}).get("username", "?")
    log.info(f"ffmpeg: {FFMPEG or 'не найден'}")
    log.info(f"Бот @{username} запущен")

    app = web.Application()
    app.router.add_post("/{tail:.*}", webhook_handler)
    app.router.add_get("/", health_handler)
    app.router.add_get("/health", health_handler)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    log.info(f"Веб-сервер слушает порт {PORT}")

    if BASE_URL:
        await tg("deleteWebhook")
        hook = f"{BASE_URL}/webhook/{BOT_TOKEN.split(':')[0]}"
        res = await tg("setWebhook", {"url": hook, "drop_pending_updates": True,
                                      "allowed_updates": ["message", "callback_query"]})
        log.info(f"Вебхук: {hook} -> {res.get('description', 'ok') if not res.get('ok') else 'установлен'}")
        await asyncio.Event().wait()
    else:
        log.info("Базовый URL не найден — включаю long polling")
        await long_polling()

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit) as e:
        if isinstance(e, SystemExit) and e.code not in (0, None):
            raise
        log.info("Остановка")
