# -*- coding: utf-8 -*-
"""
Telegram-бот для скачивания видео из TikTok, Instagram и YouTube.
Качество на выбор (inline-кнопки), извлечение аудио в mp3.
Без aiogram — только aiohttp + yt-dlp.
"""

import asyncio
import logging
import os
import sys
import tempfile
import re
import time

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

# Лимиты, МБ
LIMIT_VIDEO = 50
LIMIT_VIDEO_1080 = 100
LIMIT_AUDIO = 30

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


async def send_message(chat_id: int, text: str, reply_to: int | None = None,
                       reply_markup: dict | None = None) -> dict:
    payload = {"chat_id": chat_id, "text": text}
    if reply_to:
        payload["reply_to_message_id"] = reply_to
    if reply_markup:
        payload["reply_markup"] = reply_markup
    return await tg("sendMessage", payload)


async def send_chat_action(chat_id: int, action: str = "typing") -> None:
    await tg("sendChatAction", {"chat_id": chat_id, "action": action})


def inline_kb(rows: list[list[tuple[str, str]]]) -> dict:
    return {"inline_keyboard": [
        [{"text": t, "callback_data": d} for t, d in row] for row in rows
    ]}


QUALITIES = {
    "1080": ("🎬 1080p", "bestvideo[height<=1080]+bestaudio/best[height<=1080]", LIMIT_VIDEO_1080, "1080p"),
    "720":  ("🎬 720p",  "bestvideo[height<=720]+bestaudio/best[height<=720]",   LIMIT_VIDEO,      "720p"),
    "480":  ("🎬 480p",  "bestvideo[height<=480]+bestaudio/best[height<=480]",   LIMIT_VIDEO,      "480p"),
    "360":  ("🎬 360p",  "bestvideo[height<=360]+bestaudio/best[height<=360]",   LIMIT_VIDEO,      "360p"),
    "best": ("⚡️ Лучшее", "bestvideo+bestaudio/best",                             LIMIT_VIDEO_1080, "HD"),
}

# chat_id -> последняя ссылка (для кнопок под файлом)
stored_url: dict[int, str] = {}


def quality_keyboard(url: str) -> dict:
    rows: list[list[tuple[str, str]]] = []
    row = []
    for qid, (label, _, _, _) in QUALITIES.items():
        row.append((label, f"q|{qid}|{url}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([("🎵 Аудио (mp3)", f"audio|{url}")])
    return inline_kb(rows)


async def send_file(chat_id: int, path: str, kind: str, url: str,
                    reply_to: int | None = None) -> dict:
    """Отправляет видео или аудио с кнопками смены решения. kind: 'video' | 'audio'."""
    method = "sendVideo" if kind == "video" else "sendAudio"
    ctype = "video/mp4" if kind == "video" else "audio/mpeg"
    form = aiohttp.FormData()
    form.add_field("chat_id", str(chat_id))
    if kind == "video":
        form.add_field("supports_streaming", "true")
    if reply_to:
        form.add_field("reply_to_message_id", str(reply_to))
    form.add_field(
        "reply_markup",
        inline_kb([
            [("🔄 Другое качество", f"menu|{url}")],
            [("🎵 Аудио (mp3)", f"audio|{url}")],
        ]),
    )
    with open(path, "rb") as f:
        form.add_field(kind, f, filename=os.path.basename(path), content_type=ctype)
        async with session.post(
            f"{API}/{method}",
            data=form,
            timeout=aiohttp.ClientTimeout(total=600),
        ) as r:
            return await r.json(content_type=None)


# ---------- Скачивание ----------

TMP_ROOT = os.path.join(tempfile.gettempdir(), "dl_bot_files")
os.makedirs(TMP_ROOT, exist_ok=True)

URL_RE = re.compile(r"(https?://\S+|www\.\S+)", re.I)


def extract_url(text: str) -> str | None:
    m = URL_RE.search(text)
    if not m:
        return None
    u = m.group(1)
    if u.startswith("www."):
        u = "https://" + u
    return u


def platform(url: str) -> str:
    u = url.lower()
    if "tiktok" in u:
        return "TikTok"
    if "instagram" in u:
        return "Instagram"
    if "youtu" in u:
        return "YouTube"
    return "этой платформе"


def build_cmd(url: str, workdir: str, quality_id: str, audio: bool) -> list[str]:
    cmd = [
        "yt-dlp",
        "--no-warnings",
        "--no-playlist",
        "--windows-filenames",
        "-o", os.path.join(workdir, "%(title).60s.%(ext)s"),
    ]
    if audio:
        cmd += [
            "-f", "bestaudio/best",
            "--extract-audio",
            "--audio-format", "mp3",
            "--audio-quality", "0",
        ]
    else:
        cmd += ["-f", QUALITIES[quality_id][1]]
    if COOKIES_FILE and os.path.isfile(COOKIES_FILE):
        cmd += ["--cookies", COOKIES_FILE]
    cmd.append(url)
    return cmd


async def run_ytdlp(cmd: list[str], workdir: str, timeout: int = 600) -> str | None:
    """Запускает yt-dlp, возвращает путь к скачанному файлу или None."""
    log.info(f"Запуск: {' '.join(cmd)}")
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError:
        raise
    try:
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        log.error("yt-dlp превысил таймаут, процесс убит")
        return None
    if proc.returncode != 0:
        err = stderr.decode(errors="ignore")
        log.error(f"yt-dlp ошибка: {err}")
        return None
    files = [os.path.join(workdir, f) for f in os.listdir(workdir)]
    files = [f for f in files if os.path.isfile(f)]
    if not files:
        return None
    return max(files, key=os.path.getmtime)


# ---------- Обработка ----------


async def process_download(chat_id: int, url: str, quality_id: str | None,
                           audio: bool, reply_to: int | None = None) -> None:
    plat = platform(url)
    if audio:
        await send_message(chat_id, f"🎵 Извлекаю аудио из {plat}…")
    else:
        label = QUALITIES[quality_id][0] if quality_id in QUALITIES else "⚡️ Лучшее"
        await send_message(chat_id, f"⬇️ Скачиваю {label} с {plat}…")
    action = "record_voice" if audio else "upload_video"
    await send_chat_action(chat_id, action)

    async def keep_alive():
        try:
            while True:
                await asyncio.sleep(5)
                await send_chat_action(chat_id, action)
        except asyncio.CancelledError:
            pass

    ka = asyncio.create_task(keep_alive())
    workdir = tempfile.mkdtemp(prefix="job_", dir=TMP_ROOT)
    try:
        cmd = build_cmd(url, workdir, quality_id or "best", audio)
        try:
            path = await run_ytdlp(cmd, workdir)
        except FileNotFoundError:
            await send_message(
                chat_id,
                "На сервере не установлена программа yt-dlp.\n"
                "Установи: pip install yt-dlp\n"
                "Для извлечения аудио также нужен ffmpeg.",
            )
            return
        finally:
            ka.cancel()

        if path is None:
            await send_message(
                chat_id,
                f"Не получилось скачать с {plat}. Возможные причины:\n"
                "— ссылка приватная или удалена;\n"
                "— платформа просит авторизацию "
                "(иногда нужен файл cookies, переменная COOKIES_FILE);\n"
                "— выбранное качество недоступно для этого видео.\n\n"
                "Попробуй ещё раз или другое качество.",
            )
            return

        size_mb = os.path.getsize(path) / (1024 * 1024)
        limit = (LIMIT_AUDIO if audio
                 else QUALITIES.get(quality_id, (None, None, LIMIT_VIDEO_1080))[2])
        if size_mb > limit:
            await send_message(
                chat_id,
                f"Файл весит {size_mb:.0f} МБ — больше лимита {limit} МБ "
                "для отправки ботом. Скачай напрямую на компьютере:\n"
                f"yt-dlp -f mp4 \"{url}\"\n"
                "(для аудио добавь ключ -x --audio-format mp3)",
            )
            return

        result = await send_file(chat_id, path, "audio" if audio else "video", url,
                                 reply_to=reply_to)
        if not result.get("ok"):
            desc = result.get("description", "")
            log.warning(f"send{('Audio' if audio else 'Video')} не удался: {desc}")
            await send_message(
                chat_id,
                "Файл не отправился (скорее всего, превышен лимит Telegram). "
                "Скачай напрямую на компьютере:\n"
                f"yt-dlp -f mp4 \"{url}\"",
            )
        else:
            what = "аудио (mp3)" if audio else "видео"
            await send_message(chat_id, f"Готово! {what.capitalize()} из {plat}.")
    finally:
        try:
            for f in os.listdir(workdir):
                try:
                    os.remove(os.path.join(workdir, f))
                except OSError:
                    pass
            os.rmdir(workdir)
        except OSError:
            pass


async def handle_message(msg: dict) -> None:
    chat_id = msg["chat"]["id"]
    text = (msg.get("text") or "").strip()

    if text.startswith("/start"):
        await send_message(
            chat_id,
            "👋 Привет! Пришли ссылку на видео из TikTok, Instagram или YouTube.\n\n"
            "После ссылки выбери качество кнопками:\n"
            "🎬 1080p / 720p / 480p / 360p / ⚡️ Лучшее\n"
            "🎵 Аудио (mp3) — достанет звук из видео\n\n"
            "Если ничего не выбрать — можно кинуть ссылку ещё раз: "
            "по умолчанию жми ⚡️ Лучшее.",
        )
        return

    if text.startswith("/help"):
        await send_message(
            chat_id,
            "Как пользоваться:\n"
            "1. Пришли ссылку на видео.\n"
            "2. Выбери качество или «Аудио (mp3)» кнопками под сообщением.\n\n"
            "Под отправленным файлом тоже есть кнопки — можно перекачать "
            "в другом качестве или достать аудио без повторной ссылки.",
        )
        return

    url = extract_url(text)
    if not url:
        await send_message(chat_id, "Пришли, пожалуйста, ссылку на видео 🙂")
        return

    if not any(d in url.lower() for d in ("tiktok.com", "instagram.com", "youtu")):
        await send_message(
            chat_id,
            "Поддерживаю только TikTok, Instagram и YouTube. "
            "Пришли ссылку на видео оттуда.",
        )
        return

    stored_url[chat_id] = url
    await send_message(
        chat_id,
        f"🔗 Видео с {platform(url)} принято. Что скачиваем?",
        reply_markup=quality_keyboard(url),
    )


async def handle_callback(cb: dict) -> None:
    data = cb.get("data", "")
    chat_id = cb["message"]["chat"]["id"]
    msg_id = cb["message"]["message_id"]
    await tg("answerCallbackQuery", {"callback_query_id": cb["id"]})

    # Убираем кнопки из сообщения с выбором — выбор зафиксирован
    try:
        await tg("editMessageReplyMarkup", {
            "chat_id": chat_id, "message_id": msg_id, "reply_markup": None})
    except Exception:
        pass

    parts = data.split("|", 2)
    if parts[0] == "q" and len(parts) == 3:
        _, quality_id, url = parts
        await process_download(chat_id, url, quality_id, audio=False)
    elif parts[0] == "audio" and len(parts) == 2:
        await process_download(chat_id, parts[1], None, audio=True)
    elif parts[0] == "menu":
        url = parts[1] if len(parts) > 1 else stored_url.get(chat_id, "")
        if url:
            await send_message(chat_id, "Выбери формат:", reply_markup=quality_keyboard(url))
        else:
            await send_message(chat_id, "Сначала пришли ссылку на видео 🙂")


# ---------- Поллер ----------


async def handle_update(update: dict) -> None:
    if "message" in update:
        await handle_message(update["message"])
    elif "callback_query" in update:
        await handle_callback(update["callback_query"])


async def poller() -> None:
    offset = 0
    log.info("Начинаю long polling")
    while True:
        try:
            data = await tg(
                "getUpdates",
                {"offset": offset, "timeout": 30,
                 "allowed_updates": ["message", "callback_query"]},
                timeout=40,
            )
            if not data.get("ok"):
                log.error(f"getUpdates: {data.get('description')}")
                await asyncio.sleep(3)
                continue
            for update in data.get("result", []):
                offset = max(offset, update["update_id"] + 1)
                # Каждое событие — в отдельной задаче: бот не блокируется
                asyncio.create_task(handle_update(update))
        except Exception as e:
            log.exception(f"Ошибка в поллере: {e}")
            await asyncio.sleep(3)


# ---------- Уборка временных файлов ----------


async def cleanup_loop() -> None:
    while True:
        try:
            now = time.time()
            for d in os.listdir(TMP_ROOT):
                p = os.path.join(TMP_ROOT, d)
                if os.path.isdir(p) and now - os.path.getmtime(p) > 2 * 3600:
                    for f in os.listdir(p):
                        try:
                            os.remove(os.path.join(p, f))
                        except OSError:
                            pass
                    try:
                        os.rmdir(p)
                    except OSError:
                        pass
        except Exception as e:
            log.warning(f"cleanup: {e}")
        await asyncio.sleep(3600)


# ---------- Веб-сервер ----------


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

    await tg("setMyCommands", {"commands": [
        {"command": "start", "description": "Начать работу"},
        {"command": "help", "description": "Как пользоваться"},
    ]})

    await tg("deleteWebhook", {"drop_pending_updates": False})

    port = int(os.getenv("SERVER_PORT") or os.getenv("WEB_PORT") or "8080")
    app = web.Application()
    app.router.add_get("/health", health)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    log.info(f"Веб-сервер слушает порт {port}")

    asyncio.create_task(cleanup_loop())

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
