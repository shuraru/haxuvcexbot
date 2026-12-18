"""
Post Builder — конструктор постов для Telegram-каналов.
Главный бот + Mini App (HTML-меню) + веб-API + SQLite.
"""
import os
import sys
import json
import hmac
import hashlib
import sqlite3
import urllib.parse
import asyncio
import logging

import aiohttp
from aiohttp import web, ClientSession
from aiogram import Bot, Dispatcher
from aiogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo
from aiogram.filters import CommandStart

# ================== КОНФИГ ==================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

def load_env():
    """Ищет .env рядом со скриптом (и варианты с .txt)."""
    for name in (".env", "env.txt", ".env.txt"):
        path = os.path.join(BASE_DIR, name)
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8-sig") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    k, v = k.strip(), v.strip().strip('"').strip("'")
                    os.environ.setdefault(k, v)
            return True
    return False

load_env()

MAIN_BOT_TOKEN = os.getenv("MAIN_BOT_TOKEN", "").strip()
WEBAPP_URL     = os.getenv("WEBAPP_URL", "").strip()
# На Bot-Hosting порт назначает панель через SERVER_PORT
WEB_PORT = int(os.getenv("SERVER_PORT") or os.getenv("WEB_PORT") or "8080")

if not MAIN_BOT_TOKEN or not WEBAPP_URL:
    print(
        "Ошибка: не найден или неполон файл .env рядом с main.py\n"
        f"Искал в папке: {BASE_DIR}\n"
        "Содержимое:\n"
        "  MAIN_BOT_TOKEN=123456789:AA...\n"
        "  WEBAPP_URL=https://ваш-адрес\n"
        "  WEB_PORT=8080"
    )
    sys.exit(1)

# ================== ЛОГИ ==================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[logging.StreamHandler(),
              logging.FileHandler(os.path.join(BASE_DIR, "bot.log"), encoding="utf-8")],
)
log = logging.getLogger("post-builder")

INDEX_PATH = os.path.join(BASE_DIR, "index.html")
if not os.path.isfile(INDEX_PATH):
    log.error("Не найден index.html в папке %s", BASE_DIR)
    sys.exit(1)

# ================== БАЗА ==================
DB_PATH = os.path.join(BASE_DIR, "builder.db")

def conn():
    c = sqlite3.connect(DB_PATH)
    c.row_factory = sqlite3.Row
    return c

def init_db():
    with conn() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS users(
            tg_id INTEGER PRIMARY KEY,
            bot_token TEXT,
            token_username TEXT
        );
        CREATE TABLE IF NOT EXISTS channels(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            owner INTEGER,
            channel_id TEXT,
            title TEXT
        );
        CREATE TABLE IF NOT EXISTS posts(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            owner INTEGER,
            channel_ref INTEGER,
            text TEXT,
            buttons TEXT,
            message_id INTEGER,
            status TEXT DEFAULT 'draft'
        );
        """)

# ================== TG HELPERS ==================
async def tg(method: str, token: str, payload: dict | None = None):
    """Вызов метода Bot API с корректным таймаутом."""
    url = f"https://api.telegram.org/bot{token}/{method}"
    try:
        async with ClientSession() as s:
            async with s.post(url, json=payload or {},
                              timeout=aiohttp.ClientTimeout(total=30)) as r:
                return await r.json(content_type=None)
    except asyncio.TimeoutError:
        return {"ok": False, "description": "Таймаут соединения с Telegram"}
    except Exception as e:
        return {"ok": False, "description": f"Ошибка сети: {e}"}

def verify_init_data(init_data: str):
    """Проверка подписи Mini App."""
    if not init_data:
        return None
    try:
        parsed = dict(urllib.parse.parse_qsl(init_data, keep_blank_values=True))
        h = parsed.pop("hash", "")
        dcs = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
        secret = hmac.new(b"WebAppData", MAIN_BOT_TOKEN.encode(), hashlib.sha256).digest()
        calc = hmac.new(secret, dcs.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc, h):
            return None
        return json.loads(parsed["user"])
    except Exception:
        return None

def get_user(request):
    user = verify_init_data(request.headers.get("X-Telegram-Init-Data", ""))
    if not user:
        raise web.HTTPUnauthorized(text="unauthorized")
    with conn() as c:
        row = c.execute("SELECT * FROM users WHERE tg_id=?", (user["id"],)).fetchone()
    return user, row

# ================== ЧАТ-БОТ ==================
bot = Bot(MAIN_BOT_TOKEN)
dp = Dispatcher()

MENU = InlineKeyboardMarkup(inline_keyboard=[[
    InlineKeyboardButton(text="Главное меню", web_app=WebAppInfo(url=WEBAPP_URL))
]])

@dp.message(CommandStart())
async def start(m: Message):
    await m.answer("Привет! Это конструктор постов. Нажми кнопку ниже, чтобы открыть меню.",
                   reply_markup=MENU)

@dp.message()
async def fallback(m: Message):
    await m.answer("Открой главное меню кнопкой ниже:", reply_markup=MENU)

# ================== ВЕБ-API ==================
async def h_index(request):
    return web.FileResponse(INDEX_PATH)

async def h_health(request):
    return web.json_response({"ok": True})

async def h_state(request):
    user, urow = get_user(request)
    has_token = bool(urow and urow["bot_token"])
    channels, posts = [], []
    with conn() as c:
        channels = [dict(r) for r in c.execute(
            "SELECT * FROM channels WHERE owner=?", (user["id"],))]
        posts = [dict(r) for r in c.execute(
            "SELECT * FROM posts WHERE owner=? ORDER BY id DESC", (user["id"],))]
    for p in posts:
        p["buttons"] = json.loads(p["buttons"] or "[]")
    return web.json_response({
        "has_token": has_token,
        "token_username": (urow["token_username"] if urow else None),
        "channels": channels,
        "posts": posts,
    })

async def h_connect_token(request):
    """Приём токена из Mini App, проверка через getMe."""
    user, _ = get_user(request)
    data = await request.json()
    token = (data.get("token") or "").strip()
    if not token:
        return web.json_response({"error": "Введите токен"}, status=400)
    info = await tg("getMe", token)
    if not info.get("ok"):
        return web.json_response(
            {"error": "Токен не работает. Проверьте его в @BotFather и введите заново."},
            status=400)
    uname = info["result"]["username"]
    with conn() as c:
        c.execute(
            "INSERT INTO users(tg_id, bot_token, token_username) VALUES(?,?,?) "
            "ON CONFLICT(tg_id) DO UPDATE SET bot_token=excluded.bot_token, "
            "token_username=excluded.token_username",
            (user["id"], token, uname),
        )
    return web.json_response({"ok": True, "username": uname})

async def h_disconnect_token(request):
    user, _ = get_user(request)
    with conn() as c:
        c.execute("UPDATE users SET bot_token=NULL, token_username=NULL WHERE tg_id=?",
                  (user["id"],))
    return web.json_response({"ok": True})

async def h_add_channel(request):
    user, urow = get_user(request)
    if not (urow and urow["bot_token"]):
        return web.json_response({"error": "Сначала подключите бота"}, status=400)
    data = await request.json()
    chat = (data.get("channel") or "").strip()
    if not chat:
        return web.json_response({"error": "Введите @username или ID канала"}, status=400)
    res = await tg("getChat", urow["bot_token"], {"chat_id": chat})
    if not res.get("ok"):
        return web.json_response(
            {"error": "Канал не найден. Убедитесь, что бот добавлен администратором, "
                      "и @username/ID верны."},
            status=400)
    title = res["result"].get("title") or res["result"].get("username") or chat
    with conn() as c:
        c.execute("INSERT INTO channels(owner, channel_id, title) VALUES(?,?,?)",
                  (user["id"], chat, title))
    return web.json_response({"ok": True, "title": title})

async def h_del_channel(request):
    user, _ = get_user(request)
    cid = int(request.match_info["cid"])
    with conn() as c:
        c.execute("DELETE FROM channels WHERE id=? AND owner=?", (cid, user["id"]))
        c.execute("DELETE FROM posts WHERE channel_ref=? AND owner=?", (cid, user["id"]))
    return web.json_response({"ok": True})

async def h_add_post(request):
    user, _ = get_user(request)
    data = await request.json()
    with conn() as c:
        c.execute("INSERT INTO posts(owner, channel_ref, text, buttons) VALUES(?,?,?,?)",
                  (user["id"], data.get("channel_ref"), data.get("text", ""),
                   json.dumps(data.get("buttons", []), ensure_ascii=False)))
    return web.json_response({"ok": True})

async def h_edit_post(request):
    user, _ = get_user(request)
    pid = int(request.match_info["pid"])
    data = await request.json()
    with conn() as c:
        c.execute("UPDATE posts SET channel_ref=?, text=?, buttons=? WHERE id=? AND owner=?",
                  (data.get("channel_ref"), data.get("text", ""),
                   json.dumps(data.get("buttons", []), ensure_ascii=False),
                   pid, user["id"]))
    return web.json_response({"ok": True})

async def h_del_post(request):
    user, _ = get_user(request)
    pid = int(request.match_info["pid"])
    with conn() as c:
        c.execute("DELETE FROM posts WHERE id=? AND owner=?", (pid, user["id"]))
    return web.json_response({"ok": True})

async def _send_payload(post, ch, urow, edit=False):
    buttons = json.loads(post["buttons"] or "[]")
    payload = {"text": post["text"], "parse_mode": "HTML"}
    if buttons:
        payload["reply_markup"] = {"inline_keyboard": [
            [{"text": t, "url": u}] for t, u in buttons]}
    if edit:
        payload["chat_id"] = ch["channel_id"]
        payload["message_id"] = post["message_id"]
        return await tg("editMessageText", urow["bot_token"], payload)
    payload["chat_id"] = ch["channel_id"]
    return await tg("sendMessage", urow["bot_token"], payload)

async def h_publish(request):
    user, urow = get_user(request)
    pid = int(request.match_info["pid"])
    with conn() as c:
        post = c.execute("SELECT * FROM posts WHERE id=? AND owner=?",
                         (pid, user["id"])).fetchone()
        if not post:
            return web.json_response({"error": "Пост не найден"}, status=404)
        ch = c.execute("SELECT * FROM channels WHERE id=?",
                       (post["channel_ref"],)).fetchone()
    if not ch:
        return web.json_response({"error": "Канал поста не найден"}, status=400)
    res = await _send_payload(post, ch, urow, edit=False)
    if not res.get("ok"):
        return web.json_response(
            {"error": res.get("description", "ошибка Telegram")}, status=400)
    with conn() as c:
        c.execute("UPDATE posts SET message_id=?, status='published' WHERE id=?",
                  (res["result"]["message_id"], pid))
    return web.json_response({"ok": True})

async def h_apply(request):
    """Правка уже опубликованного поста."""
    user, urow = get_user(request)
    pid = int(request.match_info["pid"])
    with conn() as c:
        post = c.execute("SELECT * FROM posts WHERE id=? AND owner=?",
                         (pid, user["id"])).fetchone()
        if not post:
            return web.json_response({"error": "Пост не найден"}, status=404)
        ch = c.execute("SELECT * FROM channels WHERE id=?",
                       (post["channel_ref"],)).fetchone()
    if post["status"] != "published" or not post["message_id"]:
        return web.json_response({"error": "Пост ещё не опубликован"}, status=400)
    res = await _send_payload(post, ch, urow, edit=True)
    if not res.get("ok"):
        return web.json_response(
            {"error": res.get("description", "ошибка Telegram")}, status=400)
    return web.json_response({"ok": True})

# ================== ЗАПУСК ==================
async def main():
    init_db()
    app = web.Application()
    app.router.add_get("/", h_index)
    app.router.add_get("/health", h_health)
    app.router.add_get("/api/state", h_state)
    app.router.add_post("/api/connect", h_connect_token)
    app.router.add_post("/api/disconnect", h_disconnect_token)
    app.router.add_post("/api/channels", h_add_channel)
    app.router.add_delete("/api/channels/{cid}", h_del_channel)
    app.router.add_post("/api/posts", h_add_post)
    app.router.add_put("/api/posts/{pid}", h_edit_post)
    app.router.add_delete("/api/posts/{pid}", h_del_post)
    app.router.add_post("/api/posts/{pid}/publish", h_publish)
    app.router.add_post("/api/posts/{pid}/apply", h_apply)

    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", WEB_PORT).start()
    log.info("Веб-сервер слушает порт %s", WEB_PORT)
    log.info("Mini App адрес: %s", WEBAPP_URL)

    me = await tg("getMe", MAIN_BOT_TOKEN)
    if not me.get("ok"):
        log.error("Токен главного бота не работает: %s", me.get("description"))
        sys.exit(1)
    log.info("Главный бот @%s готов", me["result"]["username"])

    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        log.info("Остановка")
