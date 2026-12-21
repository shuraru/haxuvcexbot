
#!/usr/bin/env python3
"""Транскрибатор: голосовые, аудио, видео -> текст.
Запуск на Bothost: main.py + requirements.txt, токен из переменных окружения."""
import os, sys, json, time, asyncio, sqlite3, tempfile, logging, re, shutil, uuid

from aiohttp import web, ClientSession, ClientTimeout

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

# ---------- конфиг ----------
BOT_TOKEN = os.getenv("BOT_TOKEN") or os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("API_TOKEN") or ""
DATA_DIR = os.getenv("DATA_DIR", "/app/data")
os.makedirs(DATA_DIR, exist_ok=True)
os.environ.setdefault("XDG_CACHE_HOME", os.path.join(DATA_DIR, "cache"))  # кэш моделей в постоянное хранилище

MODEL_SIZE = os.getenv("WHISPER_MODEL", "base")
DEFAULT_LANG = os.getenv("DEFAULT_LANG", "").strip().lower()
MAX_WORKERS = int(os.getenv("MAX_WORKERS", "1"))
CPU_THREADS = int(os.getenv("CPU_THREADS", "4"))
PORT = int(os.getenv("PORT", "8080"))
WEBHOOK_URL = os.getenv("WEBHOOK_URL", "").strip().rstrip("/")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "whsec-" + uuid.uuid4().hex[:16])
MAX_FILE_MB = int(os.getenv("MAX_FILE_MB", "19"))  # лимит Bot API getFile — 20 МБ
CHUNK = 3800

if not BOT_TOKEN:
    sys.exit("Нет BOT_TOKEN: задай переменную окружения в настройках бота на Bothost")

API = f"https://api.telegram.org/bot{BOT_TOKEN}"
LANGS = {"ru","en","uk","be","kk","de","fr","es","it","pt","pl","tr","ar","ja","zh","ko"}
DB = os.path.join(DATA_DIR, "stats.db")

log = logging.getLogger("transcribe")
logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")

session: ClientSession | None = None
_model = None
_model_lock = asyncio.Lock()
exec_pool = None

# ---------- Telegram API ----------
async def tg(method: str, payload: dict | None = None, timeout: int = 60):
    assert session is not None
    async with session.post(f"{API}/{method}", json=payload or {},
                            timeout=ClientTimeout(total=timeout)) as r:
        data = await r.json(content_type=None)
        if not data.get("ok"):
            raise RuntimeError(f"{method}: {data.get('error_code')} {data.get('description')}")
        return data.get("result")

async def send_message(chat_id: int, text: str, **kw):
    return await tg("sendMessage", {"chat_id": chat_id, "text": text[:4000], "parse_mode": "HTML", **kw})

async def edit_message(chat_id: int, message_id: int, text: str):
    try:
        await tg("editMessageText", {"chat_id": chat_id, "message_id": message_id,
                                     "text": text[:4000], "parse_mode": "HTML"})
    except RuntimeError:
        pass

# ---------- модель ----------
def get_model():
    global _model
    if _model is not None:
        return _model
    from faster_whisper import WhisperModel
    t0 = time.time()
    log.info("Загружаю модель %s (первый запуск может качать с сервера)...", MODEL_SIZE)
    _model = WhisperModel(MODEL_SIZE, device="cpu", compute_type="int8",
                          cpu_threads=CPU_THREADS,
                          download_root=os.path.join(DATA_DIR, "models"))
    log.info("Модель готова за %.1f c", time.time() - t0)
    return _model

def transcribe_sync(path: str, lang: str) -> tuple[list[str], float]:
    model = get_model()
    segments, info = model.transcribe(
        path, language=lang or None, vad_filter=True,
        vad_parameters={"min_silence_duration_ms": 700},
    )
    out, used_tc = [], info.duration > 90
    for seg in segments:
        text = seg.text.strip()
        if not text:
            continue
        out.append(f"[{fmt_time(seg.start)}] {text}" if used_tc else text)
    return out, float(info.duration)

def fmt_time(sec: float) -> str:
    sec = int(sec)
    h, m, s = sec // 3600, (sec % 3600) // 60, sec % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"

def split_text(text: str, size: int = CHUNK) -> list[str]:
    parts = []
    while len(text) > size:
        cut = text.rfind("\n", 0, size)
        if cut < size * 0.5:
            cut = text.rfind(". ", 0, size)
        if cut < size * 0.5:
            cut = text.rfind(" ", 0, size)
        if cut <= 0:
            cut = size
        parts.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    if text:
        parts.append(text)
    return parts or [""]

def esc(t: str) -> str:
    return t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

# ---------- статистика ----------
def db_add(user_id: int, dur: float, proc: float, chars: int):
    try:
        con = sqlite3.connect(DB)
        with con:
            con.execute("CREATE TABLE IF NOT EXISTS stats(user_id INTEGER, ts REAL, dur REAL, proc REAL, chars INTEGER)")
            con.execute("INSERT INTO stats VALUES(?,?,?,?,?)", (user_id, time.time(), dur, proc, chars))
        con.close()
    except sqlite3.Error as e:
        log.warning("sqlite: %s", e)

def db_stats(user_id: int | None) -> str:
    try:
        con = sqlite3.connect(DB)
        con.execute("CREATE TABLE IF NOT EXISTS stats(user_id INTEGER, ts REAL, dur REAL, proc REAL, chars INTEGER)")
        if user_id:
            row = con.execute("SELECT COUNT(*), SUM(dur), SUM(proc), SUM(chars) FROM stats WHERE user_id=?", (user_id,)).fetchone()
            label = "у тебя"
        else:
            row = con.execute("SELECT COUNT(*), SUM(dur), SUM(proc), SUM(chars) FROM stats").fetchone()
            label = "всего"
        con.close()
        n, dur, proc, chars = row
        return (f"<b>Статистика ({label})</b>\nЗаписей: {n or 0}\n"
                f"Аудио: {fmt_time(dur or 0)}\nРасшифровано за: {fmt_time(proc or 0)}\nСимволов: {chars or 0}")
    except sqlite3.Error:
        return "Статистика недоступна"

# ---------- обработка ----------
def pick_file(msg: dict) -> tuple[str, float] | None:
    for kind, dur_key in (("voice", "duration"), ("audio", "duration"),
                          ("video_note", "duration"), ("video", "duration"),
                          ("document", None)):
        obj = msg.get(kind)
        if obj:
            if kind == "document" and not (obj.get("mime_type") or "").startswith(("audio", "video")):
                return None
            return obj["file_id"], float(obj.get(dur_key) or 0)
    return None

def parse_lang_arg(arg: str) -> str | None:
    a = arg.strip().lower()
    if a in ("", "auto", "авто"):
        return ""
    return a if a in LANGS else None

async def handle_file(msg: dict):
    chat_id = msg["chat"]["id"]
    picked = pick_file(msg)
    if not picked:
        await send_message(chat_id, "Пришли голосовое, аудио или видео файл — верну текст.")
        return
    file_id, duration = picked
    lang = LANG_PREF.get(chat_id, DEFAULT_LANG)

    tmpdir = tempfile.mkdtemp(prefix="asr_")
    try:
        wait = await send_message(chat_id, "⏳ Беру файл...")
        t0 = time.time()
        f = await tg("getFile", {"file_id": file_id})
        if int(f["file_size"]) > MAX_FILE_MB * 1024 * 1024:
            await edit_message(chat_id, wait["message_id"],
                f"Файл больше {MAX_FILE_MB} МБ — Telegram не даёт ботам качать такие через getFile.")
            return
        url = f"{API.rsplit('/bot', 1)[0]}/file/bot{BOT_TOKEN}/{f['file_path']}"
        ext = os.path.splitext(f["file_path"])[1] or ".bin"
        local = os.path.join(tmpdir, "in" + ext)
        async with session.get(url) as r:
            if r.status != 200:
                raise RuntimeError(f"не удалось скачать файл ({r.status})")
            with open(local, "wb") as fh:
                async for chunk in r.content.iter_chunked(1 << 18):
                    fh.write(chunk)
        await edit_message(chat_id, wait["message_id"],
                           f"🎧 Расшифровываю (модель {MODEL_SIZE})...")
        t1 = time.time()
        try:
            texts, dur = await asyncio.wait_for(
                asyncio.get_running_loop().run_in_executor(exec_pool, transcribe_sync, local, lang),
                timeout=int(os.getenv("TASK_TIMEOUT", "900")))
        except asyncio.TimeoutError:
            await edit_message(chat_id, wait["message_id"], "Не успел за отведённое время — попробуй модель поменьше (/help).")
            return
        proc = time.time() - t1
        full = "\n".join(texts).strip()
        db_add(chat_id, dur, proc, len(full))
        parts = split_text(full) if full else []
        if not parts:
            await edit_message(chat_id, wait["message_id"], "Речь не распознана 🤷")
            return
        if len(parts) == 1:
            await edit_message(chat_id, wait["message_id"], esc(parts[0]) if len(parts[0]) < 3500 else "Пишу файлом...")
            if len(parts[0]) >= 3500:
                await send_file(chat_id, full, "text.txt")
        else:
            await edit_message(chat_id, wait["message_id"], esc(parts[0]))
            for p in parts[1:]:
                await send_message(chat_id, esc(p))
            txt = os.path.join(tmpdir, "transcript.txt")
            open(txt, "w", encoding="utf-8").write(full)
            await send_file(chat_id, txt, "transcript.txt")
        await send_message(chat_id, f"Готово: {fmt_time(dur)} аудио за {proc:.0f} c ({MODEL_SIZE}).")
    except Exception as e:
        log.exception("ошибка расшифровки")
        await send_message(chat_id, f"Ошибка: {esc(str(e))[:300]}")
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

async def send_file(chat_id: int, path: str, name: str):
    with open(path, "rb") as fh:
        form = aiohttp.FormData() if (aiohttp := __import__("aiohttp")) else None
        form.add_field("chat_id", str(chat_id))
        form.add_field("document", fh, filename=name)
        async with session.post(f"{API}/sendDocument", data=form) as r:
            await r.json(content_type=None)

LANG_PREF: dict[int, str] = {}

async def handle_update(msg: dict):
    text = (msg.get("text") or "").strip()
    chat_id = msg["chat"]["id"]
    if text.startswith("/start"):
        await send_message(chat_id,
            "Привет! Я превращаю голосовые, аудио и видео в текст.\n\n"
            f"• Просто пришли файл (до {MAX_FILE_MB} МБ)\n"
            f"• /lang ru — фиксировать язык (или /lang auto)\n"
            f"• /stats — статистика\n\nСейчас модель: <b>{MODEL_SIZE}</b>, язык: <b>{lang_label()}</b>")
    elif text.startswith("/lang"):
        val = parse_lang_arg(text[5:])
        if val is None:
            await send_message(chat_id, "Не понял язык. Пример: /lang ru, /lang en, /lang auto")
        else:
            LANG_PREF[chat_id] = val
            await send_message(chat_id, f"Язык: {val or 'авто'} ✅")
    elif text.startswith("/stats"):
        await send_message(chat_id, db_stats(chat_id))
    elif text.startswith("/help"):
        await send_message(chat_id,
            "<b>Как пользоваться</b>\n"
            "Пришли голосовое/аудио/видео — пришлю текст.\n"
            "У длинных записей ставлю таймкоды [1:23].\n"
            "Длинные тексты приходят кусками + файлом целиком.\n\n"
            f"/lang ru|en|auto — язык (сейчас: {lang_label()})\n/stats — статистика\n"
            f"Модель: {MODEL_SIZE}")
    else:
        await send_message(chat_id, "Пришли голосовое или аудио — расшифрую 🙂")

def lang_label():
    return DEFAULT_LANG or "авто"

# ---------- webhook / polling ----------
async def tg_webhook(request: web.Request):
    if request.headers.get("X-Telegram-Bot-Api-Secret-Token") != WEBHOOK_SECRET:
        return web.Response(status=403)
    try:
        update = await request.json()
    except Exception:
        return web.Response(status=400)
    msg = update.get("message")
    if msg:
        asyncio.create_task(handle_update(msg))
    return web.Response(text="ok")

async def polling():
    offset = 0
    while True:
        try:
            updates = await tg("getUpdates", {"timeout": 25, "offset": offset, "allowed_updates": ["message"]}, timeout=40)
            for u in updates:
                offset = u["update_id"] + 1
                if u.get("message"):
                    asyncio.create_task(handle_update(u["message"]))
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("polling: %s; переподключение через 3 c", e)
            await asyncio.sleep(3)

async def main():
    global session, exec_pool
    exec_pool = __import__("concurrent.futures", fromlist=["ThreadPoolExecutor"]).ThreadPoolExecutor(max_workers=MAX_WORKERS)
    session = ClientSession()
    try:
        me = await tg("getMe")
        log.info("Бот @%s запущен", me["username"])

        if WEBHOOK_URL:
            await tg("setWebhook", {"url": f"{WEBHOOK_URL}/webhook", "secret_token": WEBHOOK_SECRET,
                                   "allowed_updates": ["message"]})
            log.info("Вебхук: %s/webhook", WEBHOOK_URL)
            app = web.Application()
            app.router.add_post("/webhook", tg_webhook)
            runner = web.AppRunner(app)
            await runner.setup()
            await web.TCPSite(runner, "0.0.0.0", PORT).start()
            log.info("Веб-сервер слушает порт %s", PORT)
            await asyncio.Event().wait()
        else:
            log.info("Режим long polling")
            await polling()
    finally:
        await session.close()

if __name__ == "__main__":
    asyncio.run(main())
