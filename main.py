#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Post Builder: конструктор постов для Telegram-каналов.
Главный бот: только приветствие + кнопка меню (Mini App).
Вся логика (токен, каналы, посты) - через веб-API из Mini App.
"""

import asyncio
import json
import os
import sqlite3
import sys
import hmac
import hashlib
import logging
import urllib.parse

import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo
from aiogram.filters import Command

# ================== КОНФИГ ==================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_FILE = os.path.join(BASE_DIR, "bot.log")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[logging.FileHandler(LOG_FILE, encoding="utf-8"), logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("post-builder")


def load_env():
    for name in (".env", "env.txt", ".env.txt"):
        path = os.path.join(BASE_DIR, name)
        if os.path.isfile(path):
            log.info("Конфиг найден: %s", path)
            with open(path, "r", encoding="utf-8-sig") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
            return True
    return False


load_env()

MAIN_BOT_TOKEN = os.getenv("MAIN_BOT_TOKEN", "").strip()
WEBAPP_URL = os.getenv("WEBAPP_URL", "").strip()
WEB_PORT = int(os.getenv("SERVER_PORT") or os.getenv("WEB_PORT") or "8080")

if not MAIN_BOT_TOKEN or not WEBAPP_URL:
    log.error(
        "Задайте MAIN_BOT_TOKEN и WEBAPP_URL в файле .env рядом с main.py\n"
        "Пример:\n"
        "  MAIN_BOT_TOKEN=123456789:AA...\n"
        "  WEBAPP_URL=https://ваш-адрес\n"
        "  WEB_PORT=8080"
    )
    sys.exit(1)

# ================== БАЗА ==================
def conn():
    c = sqlite3.connect(os.path.join(BASE_DIR, "builder.db"))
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


# ================== TELEGRAM API ==================
async def tg(method: str, token: str, payload: dict | None = None):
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
        raise web.HTTPUnauthorized(text="unauthorized")
    with conn() as c:
        urow = c.execute("SELECT * FROM users WHERE tg_id=?", (user["id"],)).fetchone()
    return user, urow


# ================== ЧАТ-БОТ ==================
bot = Bot(MAIN_BOT_TOKEN)
dp = Dispatcher()

MENU = InlineKeyboardMarkup(inline_keyboard=[[
    InlineKeyboardButton(text="🖥 Главное меню", web_app=WebAppInfo(url=WEBAPP_URL))
]])


@dp.message(Command("start"))
async def start(m: Message):
    await m.answer("Привет! Нажми кнопку ниже, чтобы открыть меню.", reply_markup=MENU)


@dp.message()
async def fallback(m: Message):
    await m.answer("Меню здесь:", reply_markup=MENU)


# ================== ВЕБ-API ==================
async def h_index(request):
    return web.FileResponse(os.path.join(BASE_DIR, "index.html"))


async def h_health(request):
    return web.json_response({"ok": True})


async def h_state(request):
    user, urow = get_user(request)
    has_token = bool(urow and urow["bot_token"])
    channels, posts = [], []
    with conn() as c:
        if has_token:
            channels = [dict(r) for r in c.execute(
                "SELECT * FROM channels WHERE owner=?", (user["id"],))]
            posts = [dict(r) for r in c.execute(
                "SELECT * FROM posts WHERE owner=? ORDER BY id DESC", (user["id"],))]
    for p in posts:
        p["buttons"] = json.loads(p["buttons"] or "[]")
    return web.json_response({
        "has_token": has_token,
        "bot_username": (urow["token_username"] if urow and has_token else None),
        "channels": channels,
        "posts": posts,
    })


async def h_check_token(request):
    user, _ = get_user(request)
    with conn() as c:
        urow = c.execute("SELECT * FROM users WHERE tg_id=?", (user["id"],)).fetchone()
    has_token = bool(urow and urow["bot_token"])
    return web.json_response({"has_token": has_token,
                              "bot_username": urow["token_username"] if urow and has_token else None})


async def h_save_token(request):
    user, _ = get_user(request)
    data = await request.json()
    token = (data.get("token") or "").strip()
    if not token:
        return web.json_response({"error": "Введите токен"}, status=400)
    info = await tg("getMe", token)
    if not info.get("ok"):
        desc = info.get("description", "Telegram отклонил токен")
        return web.json_response(
            {"error": f"Токен не работает ({desc}). Проверьте его в @BotFather."},
            status=400)
    uname = info["result"]["username"]
    with conn() as c:
        c.execute(
            "INSERT INTO users(tg_id, bot_token, token_username) VALUES(?,?,?) "
            "ON CONFLICT(tg_id) DO UPDATE SET bot_token=excluded.bot_token, "
            "token_username=excluded.token_username",
            (user["id"], token, uname))
    log.info("Пользователь %s подключил бота @%s", user["id"], uname)
    return web.json_response({"ok": True, "bot_username": uname})


async def h_add_channel(request):
    user, urow = get_user(request)
    if not (urow and urow["bot_token"]):
        return web.json_response({"error": "Сначала подключите бота (шаг 1)"}, status=400)
    data = await request.json()
    chat = (data.get("channel") or "").strip()
    if not chat:
        return web.json_response({"error": "Введите @username или ID канала"}, status=400)
    res = await tg("getChat", urow["bot_token"], {"chat_id": chat})
    if not res.get("ok"):
        return web.json_response(
            {"error": "Канал не найден. Убедитесь, что бот @"
                      + (urow["token_username"] or "")
                      + " добавлен администратором в канал, а username или ID верны."},
            status=400)
    title = res["result"].get("title") or res["result"].get("username") or chat
    with conn() as c:
        exists = c.execute(
            "SELECT id FROM channels WHERE owner=? AND channel_id=?",
            (user["id"], chat)).fetchone()
        if exists:
            return web.json_response({"error": "Этот канал уже добавлен"}, status=400)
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
    ch_ref = data.get("channel_ref")
    with conn() as c:
        ch = c.execute("SELECT id FROM channels WHERE id=? AND owner=?",
                       (ch_ref, user["id"])).fetchone()
        if not ch:
            return web.json_response({"error": "Сначала добавьте канал"}, status=400)
        c.execute("INSERT INTO posts(owner, channel_ref, text, buttons) VALUES(?,?,?,?)",
                  (user["id"], ch_ref, data.get("text", ""),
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


async def h_del_post(request):
    user, _ = get_user(request)
    pid = int(request.match_info["pid"])
    with conn() as c:
        c.execute("DELETE FROM posts WHERE id=? AND owner=?", (pid, user["id"]))
    return web.json_response({"ok": True})


def _get_post(user_id, pid):
    with conn() as c:
        post = c.execute("SELECT * FROM posts WHERE id=? AND owner=?",
                         (pid, user_id)).fetchone()
        if not post:
            return None, None
        ch = c.execute("SELECT * FROM channels WHERE id=?", (post["channel_ref"],)).fetchone()
        return post, ch


def _build_payload(post, ch, with_message_id=False):
    buttons = json.loads(post["buttons"] or "[]")
    payload = {"chat_id": ch["channel_id"], "text": post["text"], "parse_mode": "HTML"}
    if with_message_id:
        payload["message_id"] = post["message_id"]
    if buttons:
        payload["reply_markup"] = {"inline_keyboard": [[{"text": t, "url": u}] for t, u in buttons]}
    return payload


async def h_publish(request):
    user, urow = get_user(request)
    pid = int(request.match_info["pid"])
    post, ch = _get_post(user["id"], pid)
    if not post or not ch:
        return web.json_response({"error": "Пост или канал не найдены"}, status=404)
    res = await tg("sendMessage", urow["bot_token"], _build_payload(post, ch))
    if not res.get("ok"):
        return web.json_response({"error": res.get("description", "ошибка Telegram")}, status=400)
    with conn() as c:
        c.execute("UPDATE posts SET message_id=?, status='published' WHERE id=?",
                  (res["result"]["message_id"], pid))
    return web.json_response({"ok": True})


async def h_apply(request):
    user, urow = get_user(request)
    pid = int(request.match_info["pid"])
    post, ch = _get_post(user["id"], pid)
    if not post or not ch:
        return web.json_response({"error": "Пост или канал не найдены"}, status=404)
    if post["status"] != "published" or not post["message_id"]:
        return web.json_response({"error": "Пост ещё не опубликован"}, status=400)
    res = await tg("editMessageText", urow["bot_token"], _build_payload(post, ch, True))
    if not res.get("ok"):
        return web.json_response({"error": res.get("description", "ошибка Telegram")}, status=400)
    return web.json_response({"ok": True})


# ================== ЗАПУСК ==================
async def main():
    init_db()
    if not os.path.isfile(os.path.join(BASE_DIR, "index.html")):
        log.error("index.html не найден рядом с main.py!")
        sys.exit(1)

    info = await tg("getMe", MAIN_BOT_TOKEN)
    if not info.get("ok"):
        log.error("Токен главного бота не работает: %s", info.get("description"))
        sys.exit(1)
    log.info("Главный бот @%s готов", info["result"]["username"])

    app = web.Application()
    app.router.add_get("/", h_index)
    app.router.add_get("/health", h_health)
    app.router.add_get("/api/state", h_state)
    app.router.add_get("/api/token/check", h_check_token)
    app.router.add_post("/api/token", h_save_token)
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

    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
