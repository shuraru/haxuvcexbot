import aiohttp
import asyncio
import hashlib
import hmac
import json
import logging
import os
import sqlite3
import urllib.parse
from contextlib import contextmanager
from pathlib import Path

from aiohttp import web, ClientSession
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, Message, WebAppInfo

# ================== КОНФИГ ==================
BASE_DIR = Path(__file__).resolve().parent

MAIN_BOT_TOKEN = os.getenv("MAIN_BOT_TOKEN", "9037772685:AAG26wZJoo5LaD7IzNdgLuo-UcNKnl7HTPk")
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://bot-1797616597-7395-haxuvcex.bothost.tech")
PORT = int(os.getenv("PORT", "8080"))
# ============================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler(BASE_DIR / "bot.log", encoding="utf-8"),
    ],
)
log = logging.getLogger("post-builder")


# ---------- База данных ----------
@contextmanager
def conn():
    c = sqlite3.connect(BASE_DIR / "builder.db")
    c.row_factory = sqlite3.Row
    try:
        yield c
        c.commit()
    finally:
        c.close()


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
async def tg(method: str, token: str, payload: dict | None = None):
    """Вызов метода Bot API."""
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



class aiohttp_timeout:
    def __enter__(self):
        import aiohttp
        return aiohttp.ClientTimeout(total=30)
    def __exit__(self, *a):
        pass


def verify_init_data(init_data: str):
    """Проверка подписи Mini App. Возвращает dict пользователя или None."""
    if not init_data:
        return None
    try:
        parsed = dict(urllib.parse.parse_qsl(init_data, keep_blank_values=True))
        received_hash = parsed.pop("hash", "")
        data_check = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
        secret = hmac.new(b"WebAppData", MAIN_BOT_TOKEN.encode(), hashlib.sha256).digest()
        calc = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc, received_hash):
            log.warning("InitData signature mismatch")
            return None
        return json.loads(parsed["user"])
    except Exception:
        log.exception("InitData parse error")
        return None


def get_user(request):
    """Возвращает (user_dict, строка_users_из_бд) или кидает 401."""
    user = verify_init_data(request.headers.get("X-Telegram-Init-Data", ""))
    if not user:
        raise web.HTTPUnauthorized(
            text="unauthorized: откройте меню через кнопку в Telegram, а не в браузере"
        )
    with conn() as c:
        row = c.execute("SELECT * FROM users WHERE tg_id=?", (user["id"],)).fetchone()
    return user, row


# ---------- Чат-бот ----------
bot = Bot(MAIN_BOT_TOKEN)
dp = Dispatcher()

MENU = InlineKeyboardMarkup(inline_keyboard=[[
    InlineKeyboardButton(text="🖥 Главное меню", web_app=WebAppInfo(url=WEBAPP_URL))
]])

TOKEN_RE = r"^\d{6,}:[A-Za-z0-9_-]{30,}$"


@dp.message(CommandStart())
async def start(m: Message):
    await m.answer(
        "👋 Привет! Это конструктор постов.\n\n"
        "1️⃣ Открой @BotFather → /newbot → придумай имя и username.\n"
        "2️⃣ Скопируй токен (вида 123456:AA...) и пришли его мне.\n"
        "3️⃣ Добавь своего нового бота <b>администратором</b> в канал.\n"
        "4️⃣ Открой «Главное меню» — и работай с постами!",
        reply_markup=MENU,
    )


@dp.message(Command("menu"))
async def menu(m: Message):
    await m.answer("Главное меню:", reply_markup=MENU)


@dp.message(F.text.regexp(TOKEN_RE))
async def save_token(m: Message):
    token = m.text.strip()
    info = await tg("getMe", token)
    if not info.get("ok"):
        await m.answer("❌ Токен не работает. Проверь в @BotFather (/mybots) и пришли заново.")
        return
    uname = info["result"]["username"]
    with conn() as c:
        c.execute(
            "INSERT INTO users(tg_id, bot_token, token_username) VALUES(?,?,?) "
            "ON CONFLICT(tg_id) DO UPDATE SET bot_token=excluded.bot_token, "
            "token_username=excluded.token_username",
            (m.from_user.id, token, uname),
        )
    await m.answer(
        f"✅ Бот @{uname} подключён!\n\n"
        "Теперь добавь его админом в канал и открой меню:",
        reply_markup=MENU,
    )


@dp.message()
async def fallback(m: Message):
    with conn() as c:
        row = c.execute(
            "SELECT token_username FROM users WHERE tg_id=?", (m.from_user.id,)
        ).fetchone()
    if row and row["token_username"]:
        await m.answer("Токен уже подключён ✅ Открой главное меню:", reply_markup=MENU)
    else:
        await m.answer(
            "Пришли токен бота от @BotFather (вида 123456:AA...) или открой меню: /menu"
        )


# ---------- Веб-API ----------
@web.middleware
async def error_middleware(request, handler):
    try:
        return await handler(request)
    except web.HTTPException:
        raise
    except Exception:
        log.exception("Ошибка в обработчике %s", request.path)
        return web.json_response({"error": "Внутренняя ошибка сервера"}, status=500)


async def h_index(request):
    path = BASE_DIR / "index.html"
    if not path.exists():
        return web.Response(
            text="index.html не найден рядом с main.py", status=500, content_type="text/plain"
        )
    return web.FileResponse(path)


async def h_health(request):
    return web.json_response({"ok": True, "webapp_url": WEBAPP_URL})


async def h_state(request):
    user, urow = get_user(request)
    channels, posts = [], []
    with conn() as c:
        if urow and urow["bot_token"]:
            channels = [
                dict(r)
                for r in c.execute("SELECT * FROM channels WHERE owner=?", (user["id"],))
            ]
            posts = [
                dict(r)
                for r in c.execute(
                    "SELECT * FROM posts WHERE owner=? ORDER BY id DESC", (user["id"],)
                )
            ]
    for p in posts:
        p["buttons"] = json.loads(p["buttons"] or "[]")
    return web.json_response(
        {
            "has_token": bool(urow and urow["bot_token"]),
            "token_username": urow["token_username"] if urow else None,
            "channels": channels,
            "posts": posts,
        }
    )


async def h_add_channel(request):
    user, urow = get_user(request)
    if not (urow and urow["bot_token"]):
        return web.json_response({"error": "Сначала привяжите токен бота"}, status=400)
    data = await request.json()
    chat = (data.get("channel") or "").strip()
    res = await tg("getChat", urow["bot_token"], {"chat_id": chat})
    if not res.get("ok"):
        return web.json_response(
            {"error": "Канал не найден. Убедитесь, что ваш бот добавлен АДМИНИСТРАТОРОМ "
                      "в канал, а username/ID введены верно."}, status=400)
    title = res["result"].get("title") or res["result"].get("username") or chat
    with conn() as c:
        c.execute(
            "INSERT INTO channels(owner, channel_id, title) VALUES(?,?,?)",
            (user["id"], chat, title),
        )
    return web.json_response({"ok": True, "title": title})


async def h_del_channel(request):
    user, _ = get_user(request)
    cid = int(request.match_info["cid"])
    with conn() as c:
        c.execute("DELETE FROM channels WHERE id=? AND owner=?", (cid, user["id"]))
        c.execute(
            "DELETE FROM posts WHERE channel_ref=? AND owner=?", (cid, user["id"])
        )
    return web.json_response({"ok": True})


async def h_add_post(request):
    user, _ = get_user(request)
    data = await request.json()
    with conn() as c:
        c.execute(
            "INSERT INTO posts(owner, channel_ref, text, buttons) VALUES(?,?,?,?)",
            (user["id"], data.get("channel_ref"), data.get("text", ""),
             json.dumps(data.get("buttons", []), ensure_ascii=False)),
        )
    return web.json_response({"ok": True})


async def h_edit_post(request):
    user, _ = get_user(request)
    pid = int(request.match_info["pid"])
    data = await request.json()
    with conn() as c:
        c.execute(
            "UPDATE posts SET channel_ref=?, text=?, buttons=? WHERE id=? AND owner=?",
            (data.get("channel_ref"), data.get("text", ""),
             json.dumps(data.get("buttons", []), ensure_ascii=False), pid, user["id"]),
        )
    return web.json_response({"ok": True})


def build_payload(post, ch, edit: bool):
    payload = {"chat_id": ch["channel_id"], "text": post["text"], "parse_mode": "HTML"}
    if edit:
        payload["message_id"] = post["message_id"]
    buttons = json.loads(post["buttons"] or "[]")
    if buttons:
        payload["reply_markup"] = {
            "inline_keyboard": [[{"text": t, "url": u}] for t, u in buttons]
        }
    return payload


async def h_publish(request):
    user, urow = get_user(request)
    pid = int(request.match_info["pid"])
    with conn() as c:
        post = c.execute(
            "SELECT * FROM posts WHERE id=? AND owner=?", (pid, user["id"])
        ).fetchone()
        if not post:
            return web.json_response({"error": "Пост не найден"}, status=404)
        ch = c.execute("SELECT * FROM channels WHERE id=?", (post["channel_ref"],)).fetchone()
        if not ch:
            return web.json_response({"error": "Канал не найден"}, status=400)
    res = await tg("sendMessage", urow["bot_token"], build_payload(post, ch, edit=False))
    if not res.get("ok"):
        return web.json_response({"error": res.get("description", "ошибка Telegram")}, status=400)
    with conn() as c:
        c.execute(
            "UPDATE posts SET message_id=?, status='published' WHERE id=?",
            (res["result"]["message_id"], pid),
        )
    return web.json_response({"ok": True})


async def h_apply(request):
    user, urow = get_user(request)
    pid = int(request.match_info["pid"])
    with conn() as c:
        post = c.execute(
            "SELECT * FROM posts WHERE id=? AND owner=?", (pid, user["id"])
        ).fetchone()
        if not post:
            return web.json_response({"error": "Пост не найден"}, status=404)
        if post["status"] != "published" or not post["message_id"]:
            return web.json_response({"error": "Пост ещё не опубликован"}, status=400)
        ch = c.execute("SELECT * FROM channels WHERE id=?", (post["channel_ref"],)).fetchone()
        if not ch:
            return web.json_response({"error": "Канал не найден"}, status=400)
    res = await tg("editMessageText", urow["bot_token"], build_payload(post, ch, edit=True))
    if not res.get("ok"):
        return web.json_response({"error": res.get("description", "ошибка Telegram")}, status=400)
    return web.json_response({"ok": True})


async def h_delete_post(request):
    user, urow = get_user(request)
    pid = int(request.match_info["pid"])
    with conn() as c:
        post = c.execute(
            "SELECT * FROM posts WHERE id=? AND owner=?", (pid, user["id"])
        ).fetchone()
        if not post:
            return web.json_response({"error": "Пост не найден"}, status=404)
        ch = c.execute("SELECT * FROM channels WHERE id=?", (post["channel_ref"],)).fetchone()
        if ch and post["status"] == "published" and post["message_id"]:
            await tg(
                "deleteMessage", urow["bot_token"],
                {"chat_id": ch["channel_id"], "message_id": post["message_id"]},
            )
        c.execute("DELETE FROM posts WHERE id=? AND owner=?", (pid, user["id"]))
    return web.json_response({"ok": True})


# ---------- Запуск ----------
def build_app():
    app = web.Application(middlewares=[error_middleware])
    app.router.add_get("/", h_index)
    app.router.add_get("/health", h_health)
    app.router.add_get("/api/state", h_state)
    app.router.add_post("/api/channels", h_add_channel)
    app.router.add_delete("/api/channels/{cid}", h_del_channel)
    app.router.add_post("/api/posts", h_add_post)
    app.router.add_put("/api/posts/{pid}", h_edit_post)
    app.router.add_delete("/api/posts/{pid}", h_delete_post)
    app.router.add_post("/api/posts/{pid}/publish", h_publish)
    app.router.add_post("/api/posts/{pid}/apply", h_apply)
    return app


async def main():
    if MAIN_BOT_TOKEN.startswith("ВСТАВЬТЕ") or ":" not in MAIN_BOT_TOKEN:
        log.error("МАЙН БОТ ТОКЕН не задан! Впиши токен в main.py или переменную MAIN_BOT_TOKEN.")
        print("=" * 60)
        print("ОШИБКА: не задан MAIN_BOT_TOKEN — впиши токен в main.py")
        print("=" * 60)
        return

    init_db()

    me = await tg("getMe", MAIN_BOT_TOKEN)
    if me.get("ok"):
        log.info("Главный бот @%s готов", me["result"]["username"])
    else:
        log.error("Токен главного бота НЕ работает: %s", me.get("description"))
        print("=" * 60)
        print("ОШИБКА: токен главного бота неверный:", me.get("description"))
        print("=" * 60)
        return

    log.info("WEBAPP_URL = %s (должен быть HTTPS!)", WEBAPP_URL)
    log.info("index.html найден: %s", (BASE_DIR / "index.html").exists())

    runner = web.AppRunner(build_app())
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    log.info("Веб-сервер слушает порт %d", PORT)

    try:
        await dp.start_polling(bot)
    finally:
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
