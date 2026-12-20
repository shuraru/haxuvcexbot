# TikTok Downloader Bot

Telegram-бот для скачивания видео и аудио из TikTok. Только TikTok — другие
ссылки бот вежливо отклоняет.

## Установка на сервер (systemd)

    sudo apt install -y python3-pip ffmpeg
    sudo mkdir -p /opt/videobot && sudo chown $USER /opt/videobot
    # распакуй файлы в /opt/videobot
    pip3 install -r requirements.txt

    cp .env.example .env      # впиши MAIN_BOT_TOKEN от @BotFather

    sudo cp videobot.service /etc/systemd/system/
    sudo systemctl daemon-reload
    sudo systemctl enable --now videobot
    journalctl -u videobot -f        # лог в реальном времени

## Установка через Docker

    docker build -t tiktok-bot .
    docker run -d --name tiktok-bot --env-file .env -p 8080:8080 tiktok-bot
    docker logs -f tiktok-bot

ffmpeg уже в образе — MP3 работает сразу.

## Как пользоваться

- Пришли ссылку на видео TikTok — бот покажет доступные качества кнопками.
- Качество: 1080p / 720p / 480p / 360p / «Лучшее» (кнопки строятся по реальным
  форматам видео; недоступное качество — вежливая ошибка со списком).
- Аудио: MP3 128 / 192 / 320 кбит/с (ffmpeg) или исходный аудиопоток (без ffmpeg).
- Фрагмент: `ссылка 1:20-2:05` — скачает только кусок.
- До 5 ссылок одним сообщением — качаются параллельно.
- Кнопки исчезают после первого нажатия; повторный клик не ломает бота.
- /stats — сколько скачано, объём, разбивка видео/аудио.

## Переменные окружения

- MAIN_BOT_TOKEN — токен бота (обязательно).
- COOKIES_FILE — файл cookies.txt для TikTok, если платформа просит логин.
- PUBLIC_URL — https://твой-домен: включает прямые ссылки на файлы (24 часа).
- WEBHOOK_URL — https://твой-домен/webhook: режим вебхука вместо polling.
  Telegram принимает только https. Без сертификата оставь пустым.
- MAX_CACHE_MB — квота кэша на диске (по умолчанию 1000).
- DOWNLOADS_PER_HOUR — лимит скачиваний на пользователя (по умолчанию 30).
- SERVER_PORT — порт веб-сервера (по умолчанию 8080).

## Проверка

    curl http://localhost:8080/health        # {"ok": true}
    yt-dlp --version                         # версия > 2024

Если бот молчит — смотри journalctl -u videobot -n 50 (или docker logs).
