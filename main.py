# -*- coding: utf-8 -*-
"""
Post Builder — бот + веб-сервер (Mini App).
Логика: сначала пользователь подключает своего бота (токен от @BotFather),
затем добавляет канал, затем работает с постами.
"""
import os, sys, json, re, hmac, hashlib, sqlite3, urllib.parse, asyncio, logging

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# ---------- Конфиг (.env рядом с main.py) ----------
def load_env():
    for name in (".env", "env.txt", ".env.txt"):
        path = os.path.join(BASE_DIR, name)
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8-sig") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
            return path
    return None

env_path = load_env()

MAIN_BOT_TOKEN = os.getenv("MAIN_BOT_TOKEN", "").strip()
WEBAPP_URL     = os.getenv("WEBAPP_URL", "").strip()
# На Bot-Hosting порт назначается через SERVER_PORT — он в приоритете
WEB_PORT       = int(os.getenv("SERVER_PORT") or os.getenv("WEB_PORT") or "8080")

# ---------- Логи ----------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[
        logging.FileHandler(os.path.join(BASE_DIR, "bot.log"), encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger("post-builder")

# ---------- База данных ----------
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

# ---------- Telegram API ----------
import aiohttp

async def tg(method: str, token: str, payload: dict | None = None):
    """Вызов метода Bot API с корректным таймаутом."""
    url = f"https://api.telegram.org/bot{token}/{method}"
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(url, json=payload or {},
                              timeout=aiohttp.ClientTimeout(total=30)) as r:
                return await r.json(content_type=None)
    except asyncio.TimeoutError:
        return {"ok": False, "description": "Таймаут соединения с Telegram"}
    except Exception as e:
        return {"ok": False, "description": f"Ошибка сети: {e}"}

# ---------- Проверка подписи Mini App ----------
def verify_init_data(init_data: str):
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
        raise aiohttp.web.HTTPUnauthorized(text="unauthorized")
    with conn() as c:
        row = c.execute("SELECT * FROM users WHERE tg_id=?", (user["id"],)).fetchone()
    return user, row

# ---------- Чат-бот ----------
from aiogram import Bot, Dispatcher, F
from aiogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo
from aiogram.filters import Command, CommandStart

bot = Bot(MAIN_BOT_TOKEN)
dp = Dispatcher()

def menu_kb():
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Главное меню", web_app=WebAppInfo(url=WEBAPP_URL))
    ]])

@dp.message(CommandStart())
async def start(m: Message):
    await m.answer(
        "Привет! Это конструктор постов для каналов.\n\n"
        "Шаг 1. Открой BotFather, отправь команду /newbot,\n"
        "придумай имя и username — BotFather выдаст токен.\n"
        "Шаг 2. Пришли токен сюда в чат (вида 123456:AA...).\n"
        "Шаг 3. Добавь своего нового бота администратором в канал.\n"
        "Шаг 4. Открой главное меню и работай!",
        reply_markup=menu_kb()
    )

@dp.message(Command("menu"))
async def menu(m: Message):
    await m.answer("Главное меню:", reply_markup=menu_kb())

TOKEN_RE = re.compile(r"^\d{6,}:[A-Za-z0-9_-]{30,}$")

@dp.message(F.text.regexp(r"^\d{6,}:[A-Za-z0-9_-]{30,}$"))
async def save_token(m: Message):
    token = m.text.strip()
    info = await tg("getMe", token)
    if not info.get("ok"):
        await m.answer("Токен не работает. Проверь его в BotFather и пришли заново.")
        return
    uname = info["result"]["username"]
    with conn() as c:
        c.execute(
            "INSERT INTO users(tg_id, bot_token, token_username) VALUES(?,?,?) "
            "ON CONFLICT(tg_id) DO UPDATE SET bot_token=excluded.bot_token, token_username=excluded.token_username",
            (m.from_user.id, token, uname),
        )
    await m.answer(
        f"Бот @{uname} подключён!\n\n"
        "Теперь добавь его администратором в канал и добавь канал в главном меню.",
        reply_markup=menu_kb()
    )

@dp.message()
async def fallback(m: Message):
    with conn() as c:
        row = c.execute("SELECT token_username FROM users WHERE tg_id=?", (m.from_user.id,)).fetchone()
    if row and row["token_username"]:
        await m.answer("Бот уже подключён. Открой главное меню:", reply_markup=menu_kb())
    else:
        await m.answer("Пришли токен бота от BotFather (вида 123456:AA...) или открой меню: /menu",
                       reply_markup=menu_kb())

# ---------- Веб-сервер ----------
from aiohttp import web

async def h_index(request):
    return web.FileResponse(os.path.join(BASE_DIR, "index.html"))

async def h_health(request):
    return web.json_response({"ok": True})

async def h_state(request):
    user, urow = get_user(request)
    has_token = bool(urow and urow["bot_token"])
    channels, posts = [], []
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
        return web.json_response({"error": "Сначала подключите бота — пришлите токен в чат"}, status=400)
    data = await request.json()
    chat = (data.get("channel") or "").strip()
    if not chat:
        return web.json_response({"error": "Укажите @username или ID канала"}, status=400)
    res = await tg("getChat", urow["bot_token"], {"chat_id": chat})
    if not res.get("ok"):
        return web.json_response(
            {"error": "Канал не найден. Убедитесь, что бот добавлен администратором, и проверьте адрес."}, status=400)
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

def build_payload(post, ch, for_edit=False):
    payload = {"chat_id": ch["channel_id"], "text": post["text"], "parse_mode": "HTML"}
    if for_edit:
        payload["message_id"] = post["message_id"]
    buttons = json.loads(post["buttons"] or "[]")
    if buttons:
        payload["reply_markup"] = {"inline_keyboard": [[{"text": t, "url": u}] for t, u in buttons]}
    return payload

async def h_publish(request):
    user, urow = get_user(request)
    pid = int(request.match_info["pid"])
    with conn() as c:
        post = c.execute("SELECT * FROM posts WHERE id=? AND owner=?", (pid, user["id"])).fetchone()
        if not post:
            return web.json_response({"error": "Пост не найден"}, status=404)
        ch = c.execute("SELECT * FROM channels WHERE id=?", (post["channel_ref"],)).fetchone()
        if not ch:
            return web.json_response({"error": "Канал не найден"}, status=400)
    res = await tg("sendMessage", urow["bot_token"], build_payload(post, ch))
    if not res.get("ok"):
        return web.json_response({"error": res.get("description", "ошибка Telegram")}, status=400)
    with conn() as c:
        c.execute("UPDATE posts SET message_id=?, status='published' WHERE id=?",
                  (res["result"]["message_id"], pid))
    return web.json_response({"ok": True})

async def h_apply(request):
    user, urow = get_user(request)
    pid = int(request.match_info["pid"])
    with conn() as c:
        post = c.execute("SELECT * FROM posts WHERE id=? AND owner=?", (pid, user["id"])).fetchone()
        if not post:
            return web.json_response({"error": "Пост не найден"}, status=404)
        if post["status"] != "published" or not post["message_id"]:
            return web.json_response({"error": "Пост ещё не опубликован"}, status=400)
        ch = c.execute("SELECT * FROM channels WHERE id=?", (post["channel_ref"],)).fetchone()
        if not ch:
            return web.json_response({"error": "Канал не найден"}, status=400)
    res = await tg("editMessageText", urow["bot_token"], build_payload(post, ch, for_edit=True))
    if not res.get("ok"):
        return web.json_response({"error": res.get("description", "ошибка Telegram")}, status=400)
    return web.json_response({"ok": True})

# ---------- Запуск ----------
async def check_main_token() -> bool:
    info = await tg("getMe", MAIN_BOT_TOKEN)
    if info.get("ok"):
        log.info("Главный бот @%s готов", info["result"]["username"])
        return True
    log.error("Токен главного бота не работает: %s", info.get("description"))
    return False

async def main():
    init_db()

    if not MAIN_BOT_TOKEN or not WEBAPP_URL:
        log.error(
            "Ошибка: задайте MAIN_BOT_TOKEN и WEBAPP_URL в файле .env рядом с main.py\n"
            "Пример:\n"
            "  MAIN_BOT_TOKEN=123456789:AA...\n"
            "  WEBAPP_URL=https://ваш-домен\n"
            "  WEB_PORT=8080"
        )
        sys.exit(1)

    if not os.path.isfile(os.path.join(BASE_DIR, "index.html")):
        log.error("Файл index.html не найден рядом с main.py: %s", BASE_DIR)
        sys.exit(1)

    log.info("Конфиг: %s | порт %s | WEBAPP_URL=%s", env_path or ".env не найден", WEB_PORT, WEBAPP_URL)

    if not await check_main_token():
        log.error("Остановка: исправьте MAIN_BOT_TOKEN")
        sys.exit(1)

    app = web.Application()
    app.router.add_get("/", h_index)
    app.router.add_get("/health", h_health)
    app.router.add_get("/api/state", h_state)
    app.router.add_post("/api/channels", h_add_channel)
    app.router.add_delete("/api/channels/{cid}", h_del_channel)
    app.router.add_post("/api/posts", h_add_post)
    app.router.add_put("/api/posts/{pid}", h_edit_post)
    app.router.add_post("/api/posts/{pid}/publish", h_publish)
    app.router.add_post("/api/posts/{pid}/apply", h_apply)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", WEB_PORT)
    try:
        await site.start()
        log.info("Веб-сервер слушает 0.0.0.0:%s", WEB_PORT)
    except OSError as e:
        log.error("Не удалось занять порт %s: %s", WEB_PORT, e)
        sys.exit(1)

    try:
        await bot.delete_webhook(drop_pending_updates=True)
        await dp.start_polling(bot)
    finally:
        await runner.cleanup()

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("Остановлено вручную")
