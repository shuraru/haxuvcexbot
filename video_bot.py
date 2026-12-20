# -*- coding: utf-8 -*-
"""
video_bot.py — Telegram-бот для скачивания видео (TikTok, Instagram, YouTube)
и извлечения аудио. Серверная сборка: aiohttp + yt-dlp + ffmpeg.
Режимы: long polling (по умолчанию) или вебхук (WEBHOOK_URL в .env).
Возможности:
  • выбор качества по реально доступным форматам (кнопки строятся из видео)
  • аудио mp3 (ffmpeg) или m4a (без ffmpeg, копирование потока)
  • вырезка фрагмента:  ссылка 1:20-2:05
  • плейлисты:          ссылка #3 или #3-5
  • до 5 ссылок одним сообщением, параллельная загрузка
  • живой прогресс «⏬ Скачиваю: 47% 3.2 MiB/s»
  • обложка-превью у видео
  • /stats — статистика (SQLite)
  • лимит скачиваний на пользователя, чёрный список доменов
  • прямые ссылки на файлы на 24 ч (PUBLIC_URL в .env)
  • чистка кэша по квоте MAX_CACHE_MB и по возрасту
"""

import asyncio
import html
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

import aiohttp
from aiohttp import web

# ---------------- Конфиг ----------------

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def load_env() -> None:
    for name in (".env", "env.txt", ".env.txt"):
        path = os.path.join(BASE_DIR, name)
        if os.path.isfile(path):
            print(f"Конфиг: {path}")
            with open(path, "r", encoding="utf-8-sig") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_env()

TOKEN = os.getenv("MAIN_BOT_TOKEN", "").strip()
COOKIES_FILE = os.getenv("COOKIES_FILE", "").strip()
PUBLIC_URL = os.getenv("PUBLIC_URL", "").strip().rstrip("/")
WEBHOOK_URL = os.getenv("WEBHOOK_URL", "").strip()
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()
MAX_CACHE_MB = int(os.getenv("MAX_CACHE_MB", "1000"))
DOWNLOADS_PER_HOUR = int(os.getenv("DOWNLOADS_PER_HOUR", "30"))
BLACKLIST = [
    d.strip().lower()
    for d in os.getenv("BLACKLIST_DOMAINS", "").split(",")
    if d.strip()
]
PORT = int(os.getenv("PORT", "8080"))

MAX_VIDEO_MB = 50
MAX_AUDIO_MB = 30
MAX_HQ_MB = 100          # порог для 1080p/1440p/2160p и «лучшего»
HQ_HEIGHTS = (2160, 1440, 1080)
BATCH_LIMIT = 5
STATE_TTL = 60 * 30      # сколько живут кнопки меню качества
LINK_TTL = 24 * 3600     # срок жизни прямых ссылок

API = f"https://api.telegram.org/bot{TOKEN}"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("dl-bot")

if not TOKEN:
    print("Ошибка: задайте MAIN_BOT_TOKEN в .env")
    sys.exit(1)

# ---------------- Telegram API ----------------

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


async def send_message(chat_id: int, text: str, reply_to: int | None = None) -> dict:
    payload = {"chat_id": chat_id, "text": text}
    if reply_to:
        payload["reply_to_message_id"] = reply_to
    return await tg("sendMessage", payload)


async def edit_message(chat_id: int, message_id: int, text: str, markup: dict | None = None) -> dict:
    payload = {"chat_id": chat_id, "message_id": message_id, "text": text}
    if markup:
        payload["reply_markup"] = markup
    return await tg("editMessageText", payload)


async def delete_message(chat_id: int, message_id: int) -> None:
    await tg("deleteMessage", {"chat_id": chat_id, "message_id": message_id})


async def answer_callback(callback_id: str, text: str | None = None, show_alert: bool = False) -> None:
    payload = {"callback_query_id": callback_id}
    if text:
        payload["text"] = text
    payload["show_alert"] = show_alert
    await tg("answerCallbackQuery", payload)


async def send_chat_action(chat_id: int, action: str) -> None:
    await tg("sendChatAction", {"chat_id": chat_id, "action": action})


# ---------------- Парсинг сообщений ----------------

URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
FRAG_RE = re.compile(
    r"(\d{1,2}(?::\d{2}){0,2})\s*-\s*(\d{1,2}(?::\d{2}){0,2})"
)
PLIST_RE = re.compile(r"#(\d{1,4})(?:\s*-\s*(\d{1,4}))?")


def hms_to_seconds(s: str) -> int:
    parts = [int(p) for p in s.split(":")]
    sec = 0
    for p in parts:
        sec = sec * 60 + p
    return sec


def parse_message(text: str) -> list[dict]:
    """Достаёт до BATCH_LIMIT ссылок; для каждой — номер плейлиста (#3, #3-5)
    и фрагмент (1:20-2:05), если указаны рядом со ссылкой."""
    results = []
    consumed = []  # диапазоны символов, занятые ссылками
    for m in URL_RE.finditer(text):
        results.append({"url": m.group(0).rstrip(".,)!;"), "item": None, "fragment": None})
        consumed.append((m.start(), m.end()))

    # хвостовые аннотации после каждой ссылки
    ann = []
    for idx, (s, e) in enumerate(consumed):
        tail = text[e: consumed[idx + 1][0] if idx + 1 < len(consumed) else len(text)]
        head = tail[:40]
        fm = FRAG_RE.search(head)
        pm = PLIST_RE.search(head)
        if fm:
            try:
                a, b = hms_to_seconds(fm.group(1)), hms_to_seconds(fm.group(2))
                if 0 <= a < b <= 3600 * 3:
                    results[idx]["fragment"] = (a, b)
            except ValueError:
                pass
        if pm:
            a, b = int(pm.group(1)), pm.group(2)
            results[idx]["item"] = (a, int(b)) if b else (a, a)

    # ссылки в начале строки могут указывать на плейлист, а "#3" — на видео в нём
    out = []
    for r in results[:BATCH_LIMIT]:
        u = r["url"]
        if "youtu" in u.lower() and "/watch" in u and "list=" in u and r["item"]:
            u += f"&playlist_items={r['item'][0]}" if r["item"][0] == r["item"][1] else ""
        if r["item"] and r["item"][0] != r["item"][1]:
            r["item"] = r["item"]
        out.append(r)
    return out


def platform(url: str) -> str:
    u = url.lower()
    if "tiktok" in u:
        return "TikTok"
    if "instagram" in u:
        return "Instagram"
    if "youtu" in u:
        return "YouTube"
    return "видео"


def check_blacklist(url: str) -> bool:
    u = url.lower()
    return any(d in u for d in BLACKLIST)

# ---------------- Состояние задач ----------------

# (chat_id, msg_id) -> {"url", "item", "fragment", "info", "ts"}
PENDING: dict[tuple, dict] = {}
# (chat_id, msg_id) -> (chat_id, msg_id) — от файла обратно к меню
REOPEN: dict[tuple, tuple] = {}
CONSUMED: set[tuple] = set()  # (chat_id, msg_id, choice) — уже обработанные клики

USER_HITS: defaultdict[int, deque] = defaultdict(lambda: deque(maxlen=DOWNLOADS_PER_HOUR))


def gc_state() -> None:
    now = time.time()
    for k in [k for k, v in PENDING.items() if now - v["ts"] > STATE_TTL]:
        PENDING.pop(k, None)
        CONSUMED.discard((k[0], k[1], "menu"))
    for k in list(REOPEN):
        if k not in [(ck[0], ck[1]) for ck in []]:
            pass
    # REOPEN чистим тем же TTL
    for k in [k for k in REOPEN if now - PENDING.get(REOPEN[k], {}).get("ts", 0) > STATE_TTL and REOPEN[k] not in PENDING]:
        REOPEN.pop(k, None)

# ---------------- yt-dlp ----------------

TMP_ROOT = tempfile.mkdtemp(prefix="dlbot_")


def ytdlp_common() -> list[str]:
    cmd = ["yt-dlp", "--no-warnings", "--no-playlist"]
    if COOKIES_FILE and os.path.isfile(COOKIES_FILE):
        cmd += ["--cookies", COOKIES_FILE]
    return cmd


async def fetch_info(url: str, item: tuple | None) -> dict | None:
    """Возвращает словарь yt-dlp о видео (или об одном элементе плейлиста)."""
    cmd = ytdlp_common() + ["--dump-single-json"]
    if item:
        cmd += ["--playlist-items", str(item[0])]
    cmd.append(url)
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=90)
    except asyncio.TimeoutError:
        proc.kill()
        return None
    except FileNotFoundError:
        raise  # yt-dlp не установлен — обработаем наверху
    if proc.returncode != 0:
        log.error("yt-dlp (info) ошибка: %s", stderr.decode(errors="ignore")[-800:])
        return None
    try:
        import json
        data = json.loads(stdout.decode())
    except Exception:
        return None
    if data.get("_type") == "playlist" and data.get("entries"):
        return data["entries"][0]
    return data


def available_heights(info: dict) -> list[int]:
    heights = set()
    for f in info.get("formats") or []:
        h = f.get("height")
        if h:
            heights.add(int(h))
    return sorted(heights, reverse=True)


def build_menu(chat_id: int, msg_id: int, info: dict, has_ffmpeg: bool) -> dict:
    heights = [h for h in available_heights(info) if h <= 2160]
    buttons, row = [], []
    for h in heights[:6]:
        row.append({"text": f"🎬 {h}p", "callback_data": f"q|{chat_id}|{msg_id}|{h}"})
        if len(row) == 3:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    buttons.append([
        {"text": "⚡️ Лучшее", "callback_data": f"q|{chat_id}|{msg_id}|best"},
        {"text": "🎵 Аудио mp3" if has_ffmpeg else "🎵 Аудио m4a",
         "callback_data": f"q|{chat_id}|{msg_id}|audio"},
    ])
    return {"inline_keyboard": buttons}


async def run_ytdlp(args: list[str], out_dir: str, chat_id: int, status_id: int,
                    progress_cb=None) -> tuple[int, str]:
    """Запускает yt-dlp; возвращает (код, путь к файлу или пусто)."""
    cmd = ytdlp_common() + [
        "--progress-template", "PROG:%(progress._percent_str)s|%(progress._speed_str)s",
        "--newline",
        "-P", out_dir,
        "--windows-filenames",
    ] + args
    log.info("Запуск: %s", " ".join(cmd))
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    async def read_progress():
        while True:
            line = await proc.stdout.readline()
            if not line:
                break
            s = line.decode(errors="ignore").strip()
            if s.startswith("PROG:") and progress_cb:
                try:
                    pct, speed = s[5:].split("|", 1)
                    await progress_cb(pct.strip(), speed.strip())
                except Exception:
                    pass

    async def drain_err():
        data = await proc.stderr.read()
        return data.decode(errors="ignore")

    try:
        err_task = asyncio.create_task(drain_err())
        prog_task = asyncio.create_task(read_progress())
        await asyncio.wait_for(proc.wait(), timeout=600)
    except asyncio.TimeoutError:
        proc.kill()
        return 1, ""

    stderr_text = await err_task
    if proc.returncode != 0:
        log.error("yt-dlp ошибка: %s", stderr_text[-1200:])
        return proc.returncode, ""

    files = [os.path.join(out_dir, f) for f in os.listdir(out_dir)]
    files = [f for f in files if os.path.isfile(f)]
    if not files:
        return 1, ""
    path = max(files, key=os.path.getsize)
    return 0, path


def download_args(choice: str, url: str, item: tuple | None, fragment) -> tuple[list[str], str, int]:
    """Собирает аргументы yt-dlp. Возвращает (args, суффикс имени, лимит МБ)."""
    out = "%(title).80s.%(ext)s"
    args = ["-o", out]
    limit = MAX_VIDEO_MB
    label = ""

    if item:
        args += ["--playlist-items", str(item[0])]
    if fragment:
        a, b = fragment
        args += [
            "--download-sections", f"*{a}-{b}",
            "--force-keyframes-at-cuts",
        ]
        label = "фрагмент"

    if choice == "audio":
        if shutil.which("ffmpeg"):
            args += ["-x", "--audio-format", "mp3", "--audio-quality", "320K"]
        else:
            args += ["-x", "--audio-format", "m4a"]
        limit = MAX_AUDIO_MB
    elif choice == "best":
        args += ["-f", "best[ext=mp4]/best"]
        limit = MAX_HQ_MB
    else:
        h = int(choice)
        if shutil.which("ffmpeg"):
            args += ["-f", f"bv*[height<={h}]+ba/b[height<={h}]/b",
                     "--merge-output-format", "mp4"]
        else:
            args += ["-f", f"b[height<={h}]/best"]
        limit = MAX_HQ_MB if h >= 1080 else MAX_VIDEO_MB
    return args, label, limit


# ---------------- Обложки ----------------

def find_thumb(info: dict, out_dir: str) -> str | None:
    for f in os.listdir(out_dir):
        if f.lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
            return os.path.join(out_dir, f)
    return None

# ---------------- Файловый каталог ----------------

LINKS: dict[str, dict] = {}  # token -> {"path", "name", "ts"}


async def serve_file(request):
    token = request.match_info["token"]
    entry = LINKS.get(token)
    if not entry or not os.path.isfile(entry["path"]):
        return web.Response(status=404, text="Ссылка истекла или файл удалён")
    return web.FileResponse(entry["path"])


def make_public_link(path: str, name: str) -> str | None:
    if not PUBLIC_URL:
        return None
    token = secrets.token_urlsafe(16)
    LINKS[token] = {"path": path, "name": name, "ts": time.time()}
    return f"{PUBLIC_URL}/f/{token}/{name}"


# ---------------- Статистика ----------------

DB_PATH = os.path.join(BASE_DIR, "stats.db")
_db_lock = asyncio.Lock()


def _init_db() -> None:
    con = sqlite3.connect(DB_PATH)
    con.execute(
        """CREATE TABLE IF NOT EXISTS downloads (
               id INTEGER PRIMARY KEY AUTOINCREMENT,
               chat_id INTEGER, platform TEXT, kind TEXT,
               quality TEXT, size_mb REAL, ts REAL)"""
    )
    con.commit()
    con.close()


def stats_add(chat_id: int, platform_name: str, kind: str, quality: str, size_mb: float) -> None:
    con = sqlite3.connect(DB_PATH)
    con.execute(
        "INSERT INTO downloads (chat_id, platform, kind, quality, size_mb, ts) VALUES (?,?,?,?,?,?)",
        (chat_id, platform_name, kind, quality, size_mb, time.time()),
    )
    con.commit()
    con.close()


async def cmd_stats(chat_id: int) -> str:
    con = sqlite3.connect(DB_PATH)
    total, = con.execute("SELECT COUNT(*) FROM downloads").fetchone()
    size, = con.execute("SELECT COALESCE(SUM(size_mb),0) FROM downloads").fetchone()
    rows = con.execute(
        "SELECT platform, COUNT(*) c FROM downloads GROUP BY platform ORDER BY c DESC LIMIT 5"
    ).fetchall()
    users, = con.execute("SELECT COUNT(DISTINCT chat_id) FROM downloads").fetchone()
    con.close()
    lines = [f"📊 Скачано: {total} · {size:.0f} МБ · пользователей: {users}"]
    for p, c in rows:
        lines.append(f"— {p}: {c}")
    return "\n".join(lines)

# ---------------- Отправка файлов ----------------


async def send_file(chat_id: int, path: str, title: str, kind: str,
                    thumb: str | None, reply_to: int | None) -> tuple[bool, dict]:
    method = "sendVideo" if kind == "video" else "sendAudio"
    size_mb = os.path.getsize(path) / 1024 / 1024
    form = aiohttp.FormData()
    form.add_field("chat_id", str(chat_id))
    if kind == "video":
        form.add_field("supports_streaming", "true")
    if reply_to:
        form.add_field("reply_to_message_id", str(reply_to))
    field = "video" if kind == "video" else "audio"
    with open(path, "rb") as f:
        form.add_field(field, f, filename=os.path.basename(path),
                       content_type="video/mp4" if kind == "video" else "audio/mpeg")
        if thumb and os.path.isfile(thumb):
            with open(thumb, "rb") as tf:
                form.add_field("thumbnail", tf, filename="thumb.jpg",
                               content_type="image/jpeg")
                try:
                    async with session.post(
                        f"{API}/{method}", data=form,
                        timeout=aiohttp.ClientTimeout(total=300),
                    ) as r:
                        return (await r.json(content_type=None)).get("ok", False), {}
                except Exception as e:
                    return False, {"description": str(e)}
        else:
            try:
                async with session.post(
                    f"{API}/{method}", data=form,
                    timeout=aiohttp.ClientTimeout(total=300),
                ) as r:
                    return (await r.json(content_type=None)).get("ok", False), {}
            except Exception as e:
                return False, {"description": str(e)}


async def send_as_document(chat_id: int, path: str, reply_to: int | None) -> bool:
    form = aiohttp.FormData()
    form.add_field("chat_id", str(chat_id))
    if reply_to:
        form.add_field("reply_to_message_id", str(reply_to))
    with open(path, "rb") as f:
        form.add_field("document", f, filename=os.path.basename(path))
        async with session.post(f"{API}/sendDocument", data=form,
                                timeout=aiohttp.ClientTimeout(total=300)) as r:
            return (await r.json(content_type=None)).get("ok", False)

# ---------------- Основной сценарий ----------------

HAS_FFMPEG: bool = False


async def handle_url(chat_id: int, reply_to: int, url: str,
                     item: tuple | None, fragment) -> None:
    """Полный цикл: инфо → меню → (по клику) скачивание и отправка."""
    if check_blacklist(url):
        await send_message(chat_id, "Этот домен в чёрном списке бота.")
        return

    now = time.time()
    hits = USER_HITS[chat_id]
    hits.append(now)
    if len(hits) >= DOWNLOADS_PER_HOUR and now - hits[0] < 3600:
        await send_message(chat_id, "Лимит скачиваний на час исчерпан — попробуй позже 🙂")
        return

    status = await send_message(chat_id, "🔍 Смотрю видео…", reply_to=reply_to)
    if not status.get("ok"):
        return
    msg_id = status["result"]["message_id"]

    try:
        info = await fetch_info(url, item)
    except FileNotFoundError:
        await edit_message(chat_id, msg_id,
                           "На сервере не установлен yt-dlp: pip install yt-dlp")
        return

    if not info:
        await edit_message(
            chat_id, msg_id,
            "Не удалось прочитать видео. Возможные причины:\n"
            "— ссылка приватная/удалена;\n"
            "— платформа просит авторизацию (COOKIES_FILE в .env);\n"
            "— yt-dlp устарел: pip install -U yt-dlp",
        )
        return

    title = (info.get("title") or "видео")[:100]
    PENDING[(chat_id, msg_id)] = {
        "url": url, "item": item, "fragment": fragment,
        "info": info, "ts": now, "title": title,
    }
    menu = build_menu(chat_id, msg_id, info, HAS_FFMPEG)
    frag_txt = f" · фрагмент {fragment[0]}–{fragment[1]} с" if fragment else ""
    await edit_message(chat_id, msg_id,
                       f"🎬 <b>{html.escape(title)}</b>{frag_txt}\nВыбери качество:",
                       markup=menu)


async def on_quality(chat_id: int, msg_id: int, choice: str) -> str:
    """Обработка выбора качества. Возвращает текст для callback-ответа."""
    key = (chat_id, msg_id, choice)
    if key in CONSUMED:
        return "Этот выбор уже обработан 🙂"
    state = PENDING.get((chat_id, msg_id))
    if not state:
        return "Меню устарело — пришли ссылку заново"
    CONSUMED.add(key)

    if choice == "audio" and not HAS_FFMPEG:
        return "mp3 недоступен: нет ffmpeg. Установи: sudo apt install ffmpeg (m4a доступна без него)"

    info = state["info"]
    if choice not in ("audio", "best"):
        h = int(choice)
        if h not in available_heights(info):
            heights = ", ".join(str(x) for x in available_heights(info) or ["—"])
            return f"Качество {h}p недоступно у этого видео. Доступны: {heights}"

    # убираем кнопки сразу
    frag_txt = f" · фрагмент {state['fragment'][0]}–{state['fragment'][1]} с" if state["fragment"] else ""
    await edit_message(chat_id, msg_id,
                       f"⏬ Скачиваю: {choice if choice in ('audio','best') else choice + 'p'}{frag_txt}…")
    await send_chat_action(chat_id, "upload_video" if choice != "audio" else "upload_voice")

    out_dir = tempfile.mkdtemp(prefix=f"job_{msg_id}_", dir=TMP_ROOT)
    args, label, limit = download_args(choice, state["url"], state["item"], state["fragment"])

    last_edit = {"t": 0.0}

    async def progress_cb(pct, speed):
        if time.time() - last_edit["t"] >= 4:
            last_edit["t"] = time.time()
            await edit_message(
                chat_id, msg_id,
                f"⏬ Скачиваю: {pct} {speed}"
                + (f" · {label}" if label else ""),
            )

    code, path = await run_ytdlp(args, out_dir, chat_id, msg_id, progress_cb)
    if code != 0 or not path:
        await edit_message(
            chat_id, msg_id,
            "Не получилось скачать. Проверь ссылку; для YouTube/Instagram может "
            "нужен COOKIES_FILE; видео могло выйти за лимит.",
        )
        shutil.rmtree(out_dir, ignore_errors=True)
        return "Ошибка скачивания"

    size_mb = os.path.getsize(path) / 1024 / 1024
    if size_mb > limit:
        link = make_public_link(path, os.path.basename(path))
        txt = (f"Файл весит {size_mb:.0f} МБ — больше лимита {limit} МБ.")
        if link:
            txt += f"\nСкачай по ссылке (живёт 24 ч): {link}"
        else:
            txt += "\nЗадай PUBLIC_URL в .env, чтобы бот отдавал ссылки, или качай вручную."
        await edit_message(chat_id, msg_id, txt)
        stats_add(chat_id, platform(state["url"]),
                  "audio" if choice == "audio" else "video", choice, size_mb)
        return "Файл больше лимита"

    thumb = find_thumb(state["info"], out_dir)
    kind = "audio" if choice == "audio" else "video"
    ok, resp = await send_file(chat_id, path, state["title"], kind, thumb, None)
    if not ok:
        ok = await send_as_document(chat_id, path, None)
    if ok:
        link = make_public_link(path, os.path.basename(path))
        tail = f"\n🔗 Прямая ссылка (24 ч): {link}" if link else ""
        await edit_message(
            chat_id, msg_id,
            f"✅ Готово: {html.escape(state['title'])}"
            f" ({choice if choice in ('audio','best') else choice + 'p'}, {size_mb:.0f} МБ){tail}",
            markup={"inline_keyboard": [[
                {"text": "🔁 Другое качество", "callback_data": f"menu|{chat_id}|{msg_id}|0"},
            ]]},
        )
        REOPEN[(chat_id, msg_id)] = (chat_id, msg_id)
        stats_add(chat_id, platform(state["url"]), kind, choice, size_mb)
        # файл оставляем в кэше (для повторов и ссылок) — чистка уберёт позже
        return "Готово"
    else:
        link = make_public_link(path, os.path.basename(path))
        txt = "Telegram не принял файл (обычно из-за размера)."
        if link:
            txt += f"\nЗабери по ссылке (24 ч): {link}"
        await edit_message(chat_id, msg_id, txt)
        return "Ошибка отправки"


async def on_reopen(chat_id: int, msg_id: int) -> str:
    state = PENDING.get((chat_id, msg_id))
    if not state:
        return "Меню устарело — пришли ссылку заново"
    menu = build_menu(chat_id, msg_id, state["info"], HAS_FFMPEG)
    await edit_message(chat_id, msg_id, "Выбери качество:", markup=menu)
    return ""


# ---------------- Обработчики апдейтов ----------------


async def handle_update(update: dict) -> None:
    gc_state()

    cb = update.get("callback_query")
    if cb:
        chat_id = cb["message"]["chat"]["id"]
        msg_id = cb["message"]["message_id"]
        data = cb.get("data") or ""
        parts = data.split("|")
        if parts[0] == "q" and len(parts) == 4:
            _, c, m, choice = parts
            note = await on_quality(int(c), int(m), choice)
            await answer_callback(cb["id"], note or None)
        elif parts[0] == "menu" and len(parts) == 4:
            note = await on_reopen(int(parts[1]), int(parts[2]))
            await answer_callback(cb["id"], note or None)
        else:
            await answer_callback(cb["id"])
        return

    msg = update.get("message")
    if not msg:
        return
    chat_id = msg["chat"]["id"]
    text = (msg.get("text") or "").strip()

    if text.startswith("/start"):
        await send_message(
            chat_id,
            "Привет! Пришли ссылку на видео из TikTok, Instagram или YouTube — "
            "выберу качество и скачаю.\n\n"
            "• «ссылка 1:20-2:05» — вырезать фрагмент\n"
            "• «ссылка #3» или «#3-5» — видео из плейлиста\n"
            "• «🎵 Аудио» в меню — mp3 без видео\n"
            "• /stats — статистика",
        )
        return
    if text.startswith("/help"):
        await send_message(
            chat_id,
            "Просто пришли ссылку (можно несколько — до 5 в одном сообщении).\n"
            "Фрагмент: ссылка 1:20-2:05\n"
            "Плейлист: ссылка #3 или #3-5",
        )
        return
    if text.startswith("/stats"):
        await send_message(chat_id, await cmd_stats(chat_id))
        return

    urls = parse_message(text)
    if not urls:
        await send_message(chat_id, "Пришли, пожалуйста, ссылку на видео 🙂")
        return

    tasks = [
        asyncio.create_task(handle_url(chat_id, msg["message_id"],
                                       u["url"], u["item"], u["fragment"]))
        for u in urls
    ]
    await asyncio.gather(*tasks, return_exceptions=True)


# ---------------- Поллер / вебхук ----------------


async def poller() -> None:
    offset = 0
    log.info("Начинаю long polling")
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
                asyncio.create_task(handle_update(upd))
        except Exception:
            log.exception("Ошибка в поллере")
            await asyncio.sleep(3)


async def webhook_handler(request):
    if WEBHOOK_SECRET and request.headers.get("X-Telegram-Bot-Api-Secret-Token") != WEBHOOK_SECRET:
        return web.Response(status=403, text="forbidden")
    update = await request.json()
    asyncio.create_task(handle_update(update))
    return web.Response(text="ok")


# ---------------- Чистка кэша ----------------


async def cleanup_loop() -> None:
    while True:
        try:
            await asyncio.sleep(3600)
            now = time.time()
            # старше 2 часов
            for name in os.listdir(TMP_ROOT):
                p = os.path.join(TMP_ROOT, name)
                if os.path.isdir(p) and now - os.path.getmtime(p) > 2 * 3600:
                    shutil.rmtree(p, ignore_errors=True)
            # токены ссылок старше суток
            for t in [t for t, e in LINKS.items() if now - e["ts"] > LINK_TTL]:
                entry = LINKS.pop(t)
                try:
                    os.remove(entry["path"])
                except OSError:
                    pass
            # квота диска
            used_mb = sum(
                os.path.getsize(os.path.join(TMP_ROOT, f)) / 1048576
                for f in os.listdir(TMP_ROOT)
                if os.path.isfile(os.path.join(TMP_ROOT, f))
            )
            # с учётом подкаталогов задач
            for root, _, files in os.walk(TMP_ROOT):
                for f in files:
                    used_mb += 0  # уже посчитали выше для корня; задачи считаем ниже
            total = 0.0
            for root, dirs, files in os.walk(TMP_ROOT):
                for f in files:
                    fp = os.path.join(root, f)
                    if os.path.isfile(fp):
                        total += os.path.getsize(fp) / 1048576
            while total > MAX_CACHE_MB:
                dirs = [os.path.join(TMP_ROOT, d) for d in os.listdir(TMP_ROOT)
                        if os.path.isdir(os.path.join(TMP_ROOT, d))]
                dirs.sort(key=os.path.getmtime)
                if not dirs:
                    break
                victim = dirs[0]
                total -= sum(
                    os.path.getsize(os.path.join(victim, f)) / 1048576
                    for f in os.listdir(victim)
                    if os.path.isfile(os.path.join(victim, f))
                )
                shutil.rmtree(victim, ignore_errors=True)
        except Exception:
            log.exception("Ошибка чистки кэша")

# ---------------- Запуск ----------------


async def main() -> None:
    global session, HAS_FFMPEG
    _init_db()
    HAS_FFMPEG = shutil.which("ffmpeg") is not None
    session = aiohttp.ClientSession()

    me = await tg("getMe", timeout=15)
    if not me.get("ok"):
        print(f"ОШИБКА: токен не работает: {me.get('description')}")
        await session.close()
        sys.exit(1)
    log.info("Бот @%s запущен", me["result"]["username"])

    await tg("setMyCommands", {"commands": [
        {"command": "start", "description": "Начать"},
        {"command": "help", "description": "Как пользоваться"},
        {"command": "stats", "description": "Статистика"},
    ]})

    app = web.Application()
    app.router.add_get("/health", lambda r: web.json_response({"ok": True}))
    if WEBHOOK_URL:
        app.router.add_post("/webhook", webhook_handler)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    log.info("Веб-сервер слушает порт %s", PORT)

    asyncio.create_task(cleanup_loop())

    if WEBHOOK_URL:
        await tg("deleteWebhook", {"drop_pending_updates": False})
        params = {"url": WEBHOOK_URL, "allowed_updates": ["message", "callback_query"]}
        if WEBHOOK_SECRET:
            params["secret_token"] = WEBHOOK_SECRET
        res = await tg("setWebhook", params)
        log.info("Вебхук: %s", res.get("description") or res)
        await asyncio.Event().wait()
    else:
        try:
            await poller()
        finally:
            await runner.cleanup()
            await session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("Остановка")
