# -*- coding: utf-8 -*-
"""
Telegram-бот для скачивания видео из TikTok, Instagram и YouTube.
Без aiogram — только aiohttp + yt-dlp.
"""

import asyncio
import logging
import os
import sys
import tempfile

import aiohttp
from aiohttp import web

# ---------- Конфиг ----------

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def load_env():
    for name in (".env", "env.txt", ".env.txt"):
        path = os.path.join(BASE_DIR, name)
        if os.path.isfile(path):
            print(f"Найден конфиг: {path}")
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

TOKEN = os.getenv("MAIN_BOT_TOKEN", "").strip()
COOKIES_FILE = os.getenv("COOKIES_FILE", "").strip()
MAX_SIZE_MB = 50

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("dl-bot")

if not TOKEN:
    print("Ошибка: задайте MAIN_BOT_TOKEN в файле .env рядом с main.py")
    sys.exit(1)

API = f"https://api.telegram.org/bot{TOKEN}"

# ---------- Telegram API ----------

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


async def send_chat_action(chat_id: int, action: str = "typing") -> None:
    await tg("sendChatAction", {"chat_id": chat_id, "action": action})


# ---------- Скачивание ----------

TMP_DIR = tempfile.mkdtemp(prefix="dl_")

YTDLP_COMMON = [
    "yt-dlp",
    "--no-warnings",
    "--no-playlist",
    "--max-filesize", f"{MAX_SIZE_MB}M",
    "-o", f"{TMP_DIR}/%(id)s.%(ext)s",
]


def build_cmd(url: str) -> list[str]:
    cmd = YTDLP_COMMON + [
        "-f", "mp4/best[ext=mp4]/best",
        url,
    ]
    if COOKIES_FILE and os.path.isfile(COOKIES_FILE):
        cmd += ["--cookies", COOKIES_FILE]
    return cmd


async def run_ytdlp(url: str) -> str | None:
    """Запускает yt-dlp, возвращает путь к скачанному файлу или None."""
    cmd = build_cmd(url)
    log.info(f"Запуск: {' '.join(cmd)}")
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await proc.communicate()
    if proc.returncode != 0:
        log.error(f"yt-dlp ошибка: {stderr.decode(errors='ignore')[-800:]}")
        return None
    # Ищем самый свежий файл в TMP_DIR
    files = [os.path.join(TMP_DIR, f) for f in os.listdir(TMP_DIR)]
    if not files:
        return None
    return max(files, key=os.path.getmtime)


async def send_video(chat_id: int, path: str, reply_to: int | None = None) -> dict:
    """Отправляет видео через multipart-запрос."""
    form = aiohttp.FormData()
    form.add_field("chat_id", str(chat_id))
    form.add_field("supports_streaming", "true")
    if reply_to:
        form.add_field("reply_to_message_id", str(reply_to))
    with open(path, "rb") as f:
        form.add_field(
            "video",
            f,
            filename=os.path.basename(path),
            content_type="video/mp4",
        )
        async with session.post(
            f"{API}/sendVideo",
            data=form,
            timeout=aiohttp.ClientTimeout(total=300),
        ) as r:
            return await r.json(content_type=None)


def platform(url: str) -> str:
    u = url.lower()
    if "tiktok" in u:
        return "TikTok"
    if "instagram" in u:
        return "Instagram"
    if "youtu" in u:
        return "YouTube"
    return "ссылку"


# ---------- Обработка апдейтов ----------


async def handle_update(update: dict) -> None:
    msg = update.get("message")
    if not msg:
        return
    chat_id = msg["chat"]["id"]
    text = (msg.get("text") or "").strip()

    if text.startswith("/start"):
        await send_message(
            chat_id,
            "Привет! Пришли ссылку на видео из TikTok, Instagram или YouTube — "
            "скачаю его без водяного знака и отправлю файлом.",
        )
        return

    if not text.startswith(("http://", "https://", "www.")):
        await send_message(chat_id, "Пришли, пожалуйста, ссылку на видео 🙂")
        return

    if "tiktok.com" not in text and "instagram.com" not in text and "youtu" not in text:
        await send_message(
            chat_id,
            "Поддерживаю только TikTok, Instagram и YouTube. "
            "Пришли ссылку на видео оттуда.",
        )
        return

    await send_chat_action(chat_id, "upload_video")
    status = await send_message(chat_id, "Скачиваю…")

    try:
        path = await run_ytdlp(text)
    except FileNotFoundError:
        await send_message(
            chat_id,
            "На сервере не установлена программа yt-dlp. "
            "Добавьте в команду запуска: pip install yt-dlp",
        )
        await tg("deleteMessage", {"chat_id": chat_id, "message_id": status["result"]["message_id"]})
        return

    if path is None:
        await send_message(
            chat_id,
            "Не получилось скачать видео. Возможные причины:\n"
            "— ссылка приватная или удалена;\n"
            "— платформа просит авторизацию (для YouTube и Instagram "
            "иногда нужен файл cookies, переменная COOKIES_FILE);\n"
            "— видео больше 50 МБ.\n\n"
            "Попробуй ещё раз или другую ссылку.",
        )
        await tg("deleteMessage", {"chat_id": chat_id, "message_id": status["result"]["message_id"]})
        return

    result = await send_video(chat_id, path, reply_to=msg["message_id"])
    if not result.get("ok"):
        # Скорее всего файл больше лимита или не читается — даём ссылку
        desc = result.get("description", "")
        log.warning(f"sendVideo не удался: {desc}")
        await send_message(
            chat_id,
            "Файл не поместился в лимит Telegram (50 МБ) или отправка не удалась. "
            "Скачай напрямую командой на компьютере:\n"
            f"yt-dlp -f mp4 {text}",
        )
    else:
        await send_message(chat_id, f"Готово! Видео из {platform(text)} скачано без водяного знака.")

    await tg("deleteMessage", {"chat_id": chat_id, "message_id": status["result"]["message_id"]})
    try:
        os.remove(path)
    except OSError:
        pass


async def poller() -> None:
    offset = 0
    log.info("Начинаю long polling")
    while True:
        try:
            data = await tg(
                "getUpdates",
                {"offset": offset, "timeout": 30, "allowed_updates": ["message"]},
                timeout=40,
            )
            if not data.get("ok"):
                log.error(f"getUpdates: {data.get('description')}")
                await asyncio.sleep(3)
                continue
            for update in data.get("result", []):
                offset = max(offset, update["update_id"] + 1)
                await handle_update(update)
        except Exception as e:
            log.exception(f"Ошибка в поллере: {e}")
            await asyncio.sleep(3)


# ---------- Веб-сервер (для платформ, требующих порт) ----------


async def health(request):
    return web.json_response({"ok": True})


# ---------- Запуск ----------


async def main() -> None:
    global session
    session = aiohttp.ClientSession()

    me = await tg("getMe", timeout=15)
    if not me.get("ok"):
        print(f"ОШИБКА: токен не работает: {me.get('description')}")
        await session.close()
        sys.exit(1)
    username = me["result"]["username"]
    log.info(f"Бот @{username} запущен")

    await tg("deleteWebhook", {"drop_pending_updates": False})

    port = int(os.getenv("SERVER_PORT") or os.getenv("WEB_PORT") or "8080")
    app = web.Application()
    app.router.add_get("/health", health)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    log.info(f"Веб-сервер слушает порт {port}")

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
