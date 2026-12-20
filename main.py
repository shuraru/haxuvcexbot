# -*- coding: utf-8 -*-
"""
Telegram-бот для скачивания видео из TikTok, Instagram и YouTube.
Без aiogram — только aiohttp + yt-dlp.

Возможности:
- меню качества строится из РЕАЛЬНО доступных форматов видео;
- извлечение аудио в mp3 (нужен ffmpeg);
- после нажатия кнопки меню удаляется — повторно нажать нельзя;
- если выбранного качества нет (устарело/сбой) — бот показывает ошибку;
- параллельная обработка нескольких ссылок;
- лимиты размера, таймауты, автоматическая чистка временных файлов.
"""

import asyncio
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import time
import uuid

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

VIDEO_LIMIT_MB = 50    # обычное видео
HD_LIMIT_MB = 100      # 1080p и выше
AUDIO_LIMIT_MB = 30    # извлечённый mp3
DL_TIMEOUT = 600       # секунд на скачивание
INFO_TIMEOUT = 90      # секунд на запрос информации о видео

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

FFMPEG = shutil.which("ffmpeg") is not None
if not FFMPEG:
    log.warning("ffmpeg не найден — извлечение аудио будет недоступно")

# ---------- Качества ----------

QUALITY_ORDER = [2160, 1440, 1080, 720, 480, 360]
QUALITY_LABEL = {
    2160: "2160p (4K)",
    1440: "1440p (2K)",
    1080: "1080p (Full HD)",
    720: "720p",
    480: "480p",
    360: "360p",
}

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


async def send_message(chat_id: int, text: str, reply_markup: dict | None = None) -> dict:
    payload = {"chat_id": chat_id, "text": text[:4000]}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    return await tg("sendMessage", payload)


async def send_chat_action(chat_id: int, action: str = "typing") -> None:
    await tg("sendChatAction", {"chat_id": chat_id, "action": action})


async def answer_cb(cb_id: str, text: str = "", alert: bool = False) -> None:
    await tg("answerCallbackQuery", {
        "callback_query_id": cb_id,
        "text": text[:200],
        "show_alert": alert,
    })


# ---------- Состояние задач ----------

# tid -> {"url":..., "title":..., "heights": set(int), "ts": float}
TASKS: dict[str, dict] = {}
# "tid|choice" — уже обработанные нажатия (защита от двойного клика)
PROCESSED: set[str] = set()


def yt_common_args() -> list[str]:
    args = ["yt-dlp", "--no-warnings", "--no-playlist", "--windows-filenames"]
    if COOKIES_FILE and os.path.isfile(COOKIES_FILE):
        args += ["--cookies", COOKIES_FILE]
    return args


def extract_url(text: str) -> str | None:
    m = re.search(r"(https?://\S+|www\.\S+)", text)
    return m.group(0) if m else None


def platform(url: str) -> str:
    u = url.lower()
    if "tiktok" in u:
        return "TikTok"
    if "instagram" in u:
        return "Instagram"
    if "youtu" in u:
        return "YouTube"
    return "по ссылке"


# ---------- Запуск процессов yt-dlp ----------


async def run_cmd(args: list[str], timeout: int):
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return None, b"", b"timeout"
    return proc.returncode, stdout, stderr


# ---------- Информация о видео: какие качества реально есть ----------


async def fetch_info(url: str) -> dict | None:
    args = yt_common_args() + ["--dump-single-json", url]
    log.info(f"Запрос информации: {' '.join(args)}")
    code, stdout, stderr = await run_cmd(args, INFO_TIMEOUT)
    if code != 0:
        log.error(f"yt-dlp (info) ошибка: {stderr.decode(errors='ignore')[-800:]}")
        return None
    try:
        data = json.loads(stdout.decode(errors="ignore"))
    except (ValueError, UnicodeDecodeError):
        return None
    if data.get("_type") == "playlist":
        entries = data.get("entries") or []
        data = entries[0] if entries else {}
    return data or None


def available_labels(info: dict) -> list[tuple[int, int]]:
    """[(реальная высота, метка кнопки)], отсортировано по убыванию реальной высоты.

    Для каждого стандартного качества берём наивысший реально существующий
    формат, который не выше него; одинаковые реальная высота не даёт
    двух кнопок.
    """
    heights = sorted({
        int(f["height"]) for f in (info.get("formats") or []) if f.get("height")
    })
    mapping: dict[int, int] = {}  # реальная высота -> метка
    for h in QUALITY_ORDER:
        cands = [x for x in heights if x <= h]
        if cands:
            actual = max(cands)
            if actual not in mapping:
                mapping[actual] = h
    items = sorted(mapping.items(), key=lambda kv: -kv[0])
    return items[:4]  # максимум 4 кнопки качества


def quality_keyboard(tid: str, info: dict) -> tuple[str, list[dict]]:
    title = (info.get("title") or "видео").strip()
    rows = []
    for actual, label in available_labels(info):
        rows.append([{
            "text": f"🎬 {QUALITY_LABEL[label]}",
            "callback_data": f"q|{tid}|{label}",
        }])
    rows.append([{"text": "⚡️ Лучшее доступное", "callback_data": f"q|{tid}|best"}])
    if FFMPEG:
        rows.append([{"text": "🎵 Аудио (mp3)", "callback_data": f"q|{tid}|audio"}])
    return title, rows


# ---------- Скачивание ----------


def limit_mb(choice) -> int:
    if choice == "audio":
        return AUDIO_LIMIT_MB
    if choice == "best" or (isinstance(choice, int) and choice >= 1080):
        return HD_LIMIT_MB
    return VIDEO_LIMIT_MB


def format_args(choice) -> list[str]:
    if choice == "best":
        return ["-f", "mp4/best[ext=mp4]/best"]
    if choice == "audio":
        return ["-x", "--audio-format", "mp3", "--audio-quality", "0"]
    return ["-f", f"best[height<={choice}][ext=mp4]/best[height<={choice}]/mp4/best[ext=mp4]/best"]


async def download_file(url: str, choice) -> tuple[str | None, bool]:
    """Качает файл в отдельную временную папку. Возвращает (путь, timed_out)."""
    tmp = tempfile.mkdtemp(prefix=f"dl_{uuid.uuid4().hex[:8]}_")
    cmd = yt_common_args() + [
        "--max-filesize", f"{limit_mb(choice)}M",
        "-o", os.path.join(tmp, "%(title).80s.%(ext)s"),
    ] + format_args(choice) + [url]
    log.info(f"Скачивание [{choice}]: {' '.join(cmd)}")
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=DL_TIMEOUT)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        shutil.rmtree(tmp, ignore_errors=True)
        return None, True
    if proc.returncode != 0:
        log.error(f"yt-dlp ошибка: {stderr.decode(errors='ignore')[-800:]}")
        shutil.rmtree(tmp, ignore_errors=True)
        return None, False
    files = [os.path.join(tmp, f) for f in os.listdir(tmp)]
    if not files:
        shutil.rmtree(tmp, ignore_errors=True)
        return None, False
    return max(files, key=os.path.getmtime), False


async def send_file(chat_id: int, path: str, choice, title: str) -> dict:
    method = "sendAudio" if choice == "audio" else "sendVideo"
    content_type = "audio/mpeg" if choice == "audio" else "video/mp4"
    form = aiohttp.FormData()
    form.add_field("chat_id", str(chat_id))
    if choice == "audio":
        form.add_field("title", (title or "Аудио")[:60])
    else:
        form.add_field("supports_streaming", "true")
    with open(path, "rb") as f:
        form.add_field(
            method[4:].lower(),
            f,
            filename=os.path.basename(path),
            content_type=content_type,
        )
        async with session.post(
            f"{API}/{method}",
            data=form,
            timeout=aiohttp.ClientTimeout(total=300),
        ) as r:
            result = await r.json(content_type=None)
    if result.get("ok"):
        return result
    log.warning(f"{method} не удался: {result.get('description', '')} — пробую документом")
    form2 = aiohttp.FormData()
    form2.add_field("chat_id", str(chat_id))
    with open(path, "rb") as f:
        form2.add_field(
            "document",
            f,
            filename=os.path.basename(path),
            content_type=content_type,
        )
        async with session.post(
            f"{API}/sendDocument",
            data=form2,
            timeout=aiohttp.ClientTimeout(total=300),
        ) as r:
            return await r.json(content_type=None)


def human_size(n: int) -> str:
    n = float(n)
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if n < 1024 or unit == "ГБ":
            return f"{n:.1f} {unit}" if unit != "Б" else f"{int(n)} {unit}"
        n /= 1024
    return f"{n:.1f} ГБ"


def choice_label(choice) -> str:
    if choice == "audio":
        return "Аудио (mp3)"
    if choice == "best":
        return "Лучшее"
    return QUALITY_LABEL.get(choice, str(choice))


# ---------- Обработка выбранного качества ----------


async def process_choice(task: dict, choice, chat_id: int, menu_msg_id: int) -> None:
    """Скачивание после нажатия кнопки. menu_msg_id — сообщение с кнопками."""
    url, title = task["url"], task["title"]

    await send_chat_action(
        chat_id, "upload_voice" if choice == "audio" else "upload_video"
    )
    try:
        path, timed_out = await download_file(url, choice)
    except FileNotFoundError:
        await tg("editMessageText", {
            "chat_id": chat_id, "message_id": menu_msg_id,
            "text": "⚠ Не установлена программа yt-dlp: pip install yt-dlp",
        })
        return

    if path is None and timed_out:
        await tg("editMessageText", {
            "chat_id": chat_id, "message_id": menu_msg_id,
            "text": "⚠ Скачивание зависло и было прервано по таймауту. Попробуй ещё раз.",
        })
        return
    if path is None:
        await tg("editMessageText", {
            "chat_id": chat_id, "message_id": menu_msg_id,
            "text": "⚠ Не получилось скачать. Возможные причины:\n"
                    "— ссылка приватная или удалена;\n"
                    "— платформа просит авторизацию (COOKIES_FILE в .env);\n"
                    "— файл больше лимита Telegram.\n\n"
                    "Попробуй другое качество или другую ссылку.",
        })
        return

    size = os.path.getsize(path)

    # лимит по факту
    if size > limit_mb(choice) * 1024 * 1024:
        await tg("editMessageText", {
            "chat_id": chat_id, "message_id": menu_msg_id,
            "text": f"⚠ Файл ({human_size(size)}) больше лимита Telegram.\n"
                    f'Скачай на компьютере: yt-dlp "{url}"',
        })
        shutil.rmtree(os.path.dirname(path), ignore_errors=True)
        return

    result = await send_file(chat_id, path, choice, title)
    shutil.rmtree(os.path.dirname(path), ignore_errors=True)

    if result.get("ok"):
        await tg("editMessageText", {
            "chat_id": chat_id, "message_id": menu_msg_id,
            "text": f"✅ Готово: «{title}» — {choice_label(choice)} "
                    f"({human_size(size)}), {platform(url)}.",
        })
    else:
        await tg("editMessageText", {
            "chat_id": chat_id, "message_id": menu_msg_id,
            "text": "⚠ Отправка не удалась (файл мог не влезть в лимит Telegram).\n"
                    f'Скачай на компьютере: yt-dlp "{url}"',
        })


# ---------- Меню качества ----------


async def show_menu(chat_id: int, url: str) -> None:
    info = await fetch_info(url)
    if not info:
        await send_message(
            chat_id,
            "Не смог получить данные о видео. Возможные причины:\n"
            "— ссылка приватная, удалена или с ограничением по возрасту;\n"
            "— платформа просит авторизацию (COOKIES_FILE в .env).\n\n"
            "Проверь ссылку и попробуй ещё раз.",
        )
        return

    tid = uuid.uuid4().hex
    TASKS[tid] = {
        "url": url,
        "title": (info.get("title") or "видео").strip(),
        "heights": {int(f["height"]) for f in (info.get("formats") or []) if f.get("height")},
        "ts": time.time(),
    }
    title, rows = quality_keyboard(tid, info)
    labels = ", ".join(
        QUALITY_LABEL[label] for _, label in available_labels(info)
    ) or "точное качество определить не удалось — есть «Лучшее»"
    await send_message(
        chat_id,
        f"🎬 «{title}»\nДоступно: {labels}\n\nВыбери формат:",
        reply_markup={"inline_keyboard": rows},
    )


# ---------- Callback-кнопки ----------


async def handle_callback(q: dict) -> None:
    cb_id = q["id"]
    data = q.get("data") or ""
    msg = q.get("message") or {}
    chat_id = msg.get("chat", {}).get("id")
    msg_id = msg.get("message_id")

    if not data.startswith("q|") or chat_id is None:
        await answer_cb(cb_id)
        return

    _, tid, choice_raw = data.split("|", 2)

    task = TASKS.get(tid)
    if not task:
        await answer_cb(cb_id, "Ссылка устарела — пришли её заново", alert=True)
        return

    key = f"{tid}|{choice_raw}"
    if key in PROCESSED:
        await answer_cb(cb_id, "Этот выбор уже обработан 🙂")
        return

    # аудио без ffmpeg — ошибка, кнопки остаются
    if choice_raw == "audio" and not FFMPEG:
        await answer_cb(
            cb_id,
            "ffmpeg не установлен — извлечь аудио нельзя.\nУстанови: winget install ffmpeg",
            alert=True,
        )
        return

    # качества нет в списке стандартных — ошибка
    if choice_raw.isdigit():
        h = int(choice_raw)
        if h not in QUALITY_ORDER:
            await answer_cb(cb_id, "Неизвестное качество.", alert=True)
            return
        cands = [x for x in task["heights"] if x <= h]
        if not cands:
            await answer_cb(
                cb_id,
                f"Качество {QUALITY_LABEL[h]} недоступно у этого видео — выбери из списка.",
                alert=True,
            )
            return

    # помечаем обработанным ДО всего остального — двойной клик бесполезен
    PROCESSED.add(key)

    await answer_cb(cb_id)
    # кнопки исчезают: меню превращается в статус скачивания
    await tg("editMessageText", {
        "chat_id": chat_id, "message_id": msg_id,
        "text": f"⏬ Скачиваю: {choice_label(choice_raw)}…",
    })
    choice = int(choice_raw) if choice_raw.isdigit() else choice_raw
    asyncio.create_task(process_choice(task, choice, chat_id, msg_id))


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
            "Привет! Пришли ссылку на видео из TikTok, Instagram или YouTube.\n"
            "Я покажу, какие качества реально доступны, и скачаю выбранное — "
            "видео без водяного знака или аудио в mp3.",
        )
        return
    if text.startswith("/help"):
        await send_message(
            chat_id,
            "1. Кинь ссылку на видео.\n"
            "2. Выбери качество — список честный, из реальных форматов видео.\n"
            "3. «Аудио (mp3)» достаёт звук из видео (нужен ffmpeg).\n\n"
            "Кнопки исчезают после выбора — случайно скачать дважды не выйдет.",
        )
        return

    url = extract_url(text)
    if not url:
        await send_message(chat_id, "Пришли, пожалуйста, ссылку на видео 🙂")
        return
    if not any(d in url.lower() for d in ("tiktok.com", "instagram.com", "youtu")):
        await send_message(
            chat_id,
            "Поддерживаю только TikTok, Instagram и YouTube. Пришли ссылку оттуда.",
        )
        return

    await send_chat_action(chat_id, "typing")
    asyncio.create_task(show_menu(chat_id, url))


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
                if "callback_query" in update:
                    await handle_callback(update["callback_query"])
                elif "message" in update:
                    asyncio.create_task(handle_update(update))
        except Exception as e:
            log.exception(f"Ошибка в поллере: {e}")
            await asyncio.sleep(3)


# ---------- Уборка старых задач ----------


async def cleanup_loop() -> None:
    while True:
        await asyncio.sleep(3600)
        now = time.time()
        stale = [tid for tid, t in TASKS.items() if now - t["ts"] > 7200]
        for tid in stale:
            TASKS.pop(tid, None)
            for key in [k for k in PROCESSED if k.startswith(tid + "|")]:
                PROCESSED.discard(key)
        log.info(f"Чистка: убрано {len(stale)} устаревших задач")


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
    await tg("setMyCommands", {"commands": [
        {"command": "start", "description": "Начать работу"},
        {"command": "help", "description": "Как пользоваться"},
    ]})

    port = int(os.getenv("SERVER_PORT") or os.getenv("WEB_PORT") or "8080")
    app = web.Application()
    app.router.add_get("/health", health)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    log.info(f"Веб-сервер слушает порт {port}")

    try:
        await asyncio.gather(poller(), cleanup_loop())
    finally:
        await runner.cleanup()
        await session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("Остановка")
