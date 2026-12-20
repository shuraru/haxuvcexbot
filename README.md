# dl-bot — скачивание TikTok

Telegram-бот для скачивания видео и аудио с TikTok. Серверная сборка:
systemd или Docker, вебхук или long polling.

## Быстрый старт (systemd)

    sudo apt install -y python3-pip ffmpeg
    sudo useradd -r -s /usr/sbin/nologin videobot
    sudo mkdir -p /opt/videobot && sudo chown videobot /opt/videobot
    # положи video_bot.py, requirements.txt, .env в /opt/videobot
    sudo -u videobot pip3 install -r /opt/videobot/requirements.txt
    sudo cp videobot.service /etc/systemd/system/
    sudo systemctl daemon-reload
    sudo systemctl enable --now videobot
    journalctl -u videobot -f          # лог

## Docker

    docker build -t dlbot .
    docker run -d --name dlbot --env-file .env -p 8080:8080 dlbot
    docker logs -f dlbot

yt-dlp и ffmpeg уже вшиты в образ.

## Настройка (.env)

Минимум — MAIN_BOT_TOKEN. Остальное опционально:

- WEBHOOK_URL — только HTTPS, иначе оставь пустым (бот сам перейдёт на polling)
- PUBLIC_URL — включает прямые ссылки на файлы на 24 часа
- COOKIES_FILE — cookies TikTok в формате Netscape (если просит логин)
- DOWNLOADS_PER_HOUR, MAX_CACHE_MB — защита от разгула

## Команды

- /start, /help — справка
- /stats — статистика

## Фишки

- ссылка 1:20-2:05 — вырезать фрагмент
- ссылка #3 или #3-5 — позиция в плейлисте
- до 5 ссылок одним сообщением
- аудио: MP3 320/192/128 (через ffmpeg) или m4a без него
- кнопки качества строятся из реальных форматов, недоступное качество — ошибка
- повторное нажатие кнопки игнорируется
