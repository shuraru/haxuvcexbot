#!/usr/bin/env python3
"""
Конструктор постов — серверная версия.
Запуск: python main.py  (конфиг из .env)
"""
import asyncio, os, re, json, hmac, hashlib, sqlite3, logging, urllib.parse
from aiohttp import web, ClientSession
from aiogram import Bot, Dispatcher, F
from aiogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo
from aiogram.filters import Command, CommandStart

# ---------- Конфигурация из окружения ----------
MAIN_BOT_TOKEN = os.getenv("MAIN_BOT_TOKEN", "").strip()
WEBAPP_URL     = os.getenv("WEBAPP_URL", "").strip()
WEB_PORT       = int(os.getenv("WEB_PORT", "8080"))

if not MAIN_BOT_TOKEN or not WEBAPP_URL:
    raise SystemExit(
        "Ошибка: задайте MAIN_BOT_TOKEN и WEBAPP_URL в файле .env\n"
        "Пример .env:\n"
        "  MAIN_BOT_TOKEN=123456789:AA...\n"
        "  WEBAPP_URL=https://ваш-домен\n"
        "  WEB_PORT=8080"
    )

# ---------- Логи ----------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler(), logging.FileHandler("bot.log", encoding="utf-8")]
)
log = logging.getLogger("builder")

# ---------- База данных ----------
def conn():
    c = sqlite3.connect("builder.db")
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

# ---------- Помощники ----------
async def tg(method: str, token: str, payload: dict | None = None):
    """Вызов метода Bot API."""
    url = f"https://api.telegram.org/bot{token}/{method}"
    async with ClientSession() as s:
        async with s.post(url, json=payload or {}) as r:
            return await r.json(content_type=None)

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

# ---------- Чат-бот ----------
bot = Bot(MAIN_BOT_TOKEN)
dp = Dispatcher()

MENU = InlineKeyboardMarkup(inline_keyboard=[[
    InlineKeyboardButton(text="🖥 Главное меню", web_app=WebAppInfo(url=WEBAPP_URL))
]])

@dp.message(CommandStart())
async def start(m: Message):
    await m.answer(
        "👋 Привет! Это конструктор постов.\n\n"
        "1️⃣ Зайди в @BotFather → отправь /newbot → придумай имя и username.\n"
        "2️⃣ Скопируй токен (вида 123456:AA...) и пришли его мне сюда.\n"
        "3️⃣ Добавь своего нового бота администратором в канал.\n"
        "4️⃣ Открой главное меню — и создавай посты!",
        reply_markup=MENU
    )

@dp.message(Command("menu"))
async def menu(m: Message):
    await m.answer("Главное меню:", reply_markup=MENU)

@dp.message(F.text.regexp(r"^\d{6,}:[A-Za-z0-9_-]{30,}$"))
async def save_token(m: Message):
    token = m.text.strip()
    info = await tg("getMe", token)
    if not info.get("ok"):
        await m.answer("❌ Токен не работает. Проверь его в @BotFather и пришли заново.")
        return
    uname = info["result"]["username"]
    with conn() as c:
        c.execute(
            "INSERT INTO users(tg_id, bot_token, token_username) VALUES(?,?,?) "
            "ON CONFLICT(tg_id) DO UPDATE SET bot_token=excluded.bot_token, token_username=excluded.token_username",
            (m.from_user.id, token, uname)
        )
    log.info("Подключён пользовательский бот @%s (tg_id=%s)", uname, m.from_user.id)
    await m.answer(f"✅ Бот @{uname} подключён!\n\nТеперь добавь его админом в канал и открой меню:",
                   reply_markup=MENU)

@dp.message()
async def fallback(m: Message):
    with conn() as c:
        row = c.execute("SELECT token_username FROM users WHERE tg_id=?", (m.from_user.id,)).fetchone()
    if row and row["token_username"]:
        await m.answer("Токен уже подключён ✅ Открой главное меню:", reply_markup=MENU)
    else:
        await m.answer("Пришли токен бота от @BotFather (вида 123456:AA...) или открой меню: /menu")

# ---------- Веб-API ----------
async def h_index(request):
    return web.FileResponse("index.html")

async def h_state(request):
    user, urow = get_user(request)
    has_token = bool(urow and urow["bot_token"])
    with conn() as c:
        channels = [dict(r) for r in c.execute("SELECT * FROM channels WHERE owner=?", (user["id"],))]
        posts = [dict(r) for r in c.execute(
            "SELECT * FROM posts WHERE owner=? ORDER BY id DESC", (user["id"],))]
    for p in posts:
        p["buttons"] = json.loads(p["buttons"] or "[]")
    return web.json_response({"has_token": has_token, "channels": channels, "posts": posts})

async def h_add_channel(request):
    user, urow = get_user(request)
    if not (urow and urow["bot_token"]):
        return web.json_response({"error": "Сначала привяжите токен бота"}, status=400)
    data = await request.json()
    chat = (data.get("channel") or "").strip()
    res = await tg("getChat", urow["bot_token"], {"chat_id": chat})
    if not res.get("ok"):
        return web.json_response(
            {"error": "Канал не найден. Проверьте, что бот добавлен админом, и username/ID верны."}, status=400)
    title = res["result"].get("title") or res["result"].get("username") or chat
    with conn() as c:
        c.execute("INSERT INTO channels(owner, channel_id, title) VALUES(?,?,?)", (user["id"], chat, title))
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
                   json.dumps(data.get("buttons", []), ensure_ascii=False), pid, user["id"]))
    return web.json_response({"ok": True})

async def h_publish(request):
    user, urow = get_user(request)
    pid = int(request.match_info["pid"])
    with conn() as c:
        post = c.execute("SELECT * FROM posts WHERE id=? AND owner=?", (pid, user["id"])).fetchone()
        if not post:
            return web.json_response({"error": "Пост не найден"}, status=404)
        ch = c.execute("SELECT * FROM channels WHERE id=?", (post["channel_ref"],)).fetchone()
    buttons = json.loads(post["buttons"] or "[]")
    payload = {"chat_id": ch["channel_id"], "text": post["text"], "parse_mode": "HTML"}
    if buttons:
        payload["reply_markup"] = {"inline_keyboard": [[{"text": t, "url": u}] for t, u in buttons]}
    res = await tg("sendMessage", urow["bot_token"], payload)
    if not res.get("ok"):
        return web.json_response({"error": res.get("description", "ошибка Telegram")}, status=400)
    with conn() as c:
        c.execute("UPDATE posts SET message_id=?, status='published' WHERE id=?",
                  (res["result"]["message_id"], pid))
    log.info("Опубликован пост #%s (tg_id=%s)", pid, user["id"])
    return web.json_response({"ok": True})

async def h_apply(request):
    """Правка уже опубликованного поста."""
    user, urow = get_user(request)
    pid = int(request.match_info["pid"])
    with conn() as c:
        post = c.execute("SELECT * FROM posts WHERE id=? AND owner=?", (pid, user["id"])).fetchone()
        if not post:
            return web.json_response({"error": "Пост не найден"}, status=404)
        ch = c.execute("SELECT * FROM channels WHERE id=?", (post["channel_ref"],)).fetchone()
    if post["status"] != "published" or not post["message_id"]:
        return web.json_response({"error": "Пост ещё не опубликован"}, status=400)
    buttons = json.loads(post["buttons"] or "[]")
    payload = {"chat_id": ch["channel_id"], "message_id": post["message_id"],
               "text": post["text"], "parse_mode": "HTML"}
    if buttons:
        payload["reply_markup"] = {"inline_keyboard": [[{"text": t, "url": u}] for t, u in buttons]}
    res = await tg("editMessageText", urow["bot_token"], payload)
    if not res.get("ok"):
        return web.json_response({"error": res.get("description", "ошибка Telegram")}, status=400)
    return web.json_response({"ok": True})

# ---------- Запуск ----------
async def main():
    init_db()
    app = web.Application()
    app.router.add_get("/", h_index)
    app.router.add_get("/api/state", h_state)
    app.router.add_post("/api/channels", h_add_channel)
    app.router.add_delete("/api/channels/{cid}", h_del_channel)
    app.router.add_post("/api/posts", h_add_post)
    app.router.add_put("/api/posts/{pid}", h_edit_post)
    app.router.add_post("/api/posts/{pid}/publish", h_publish)
    app.router.add_post("/api/posts/{pid}/apply", h_apply)

    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", WEB_PORT).start()
    log.info("Веб-сервер запущен на порту %s", WEB_PORT)

    await bot.delete_webhook(drop_pending_updates=True)
    try:
        await dp.start_polling(bot)
    finally:
        await runner.cleanup()

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        log.info("Остановка")
