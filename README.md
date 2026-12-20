# Video Download Bot (server edition)

Бот для скачивания видео из TikTok / Instagram / YouTube.
Выбор качества, аудио (mp3/m4a), фрагменты, плейлисты, статистика,
прямые ссылки на файлы, лимиты и защита.

## Установка на сервер

    sudo useradd -m -s /bin/bash videobot
    sudo mkdir -p /opt/videobot && sudo chown videobot:videobot /opt/videobot
    # залить файлы в /opt/videobot
    sudo apt install -y python3-pip ffmpeg
    cd /opt/videobot
    pip3 install -r requirements.txt
    cp .env.example .env && nano .env   # вписать MAIN_BOT_TOKEN

## Запуск как сервис

    sudo cp videobot.service /etc/systemd/system/
    sudo systemctl daemon-reload
    sudo systemctl enable --now videobot
    journalctl -u videobot -f          # лог в реальном времени

Не забудь: sudo chown -R videobot:videobot /opt/videobot после заливки файлов.

## Конфиг (.env)

- MAIN_BOT_TOKEN — токен бота из @BotFather (обязательно)
- COOKIES_FILE — путь к cookies.txt для YouTube/Instagram
- PUBLIC_URL — https://домен, включает прямые ссылки на файлы (24 ч)
- WEBHOOK_URL — полный URL вебхука (https://домен:порт/webhook);
  если пусто — long polling (нормальный режим без сертификата)
- MAX_FILE_MB — лимит размера файла для отправки (по умолчанию 50 — лимит Telegram для ботов)
- MAX_CACHE_MB — максимум места под кэш файлов (по умолчанию 1000)
- DOWNLOADS_PER_HOUR — лимит скачиваний на пользователя
- BLACKLIST_DOMAINS — домены через запятую, которые бот отклоняет

## Команды бота

- /start, /help — справка
- /stats — статистика скачиваний

## Синтаксис ссылок

    https://youtu.be/xxx            — меню качества
    https://youtu.be/xxx 1:20-2:05  — только фрагмент
    https://youtu.be/xxx #3         — третье видео плейлиста
    две-пять ссылок в одном сообщении — пакетная обработка

## Docker

    docker build -t video-bot .
    docker run --env-file .env -p 8080:8080 video-bot

## Порты и HTTPS

- Telegram принимает вебхуки только по HTTPS. Без сертификата оставь
  WEBHOOK_URL пустым — бот будет работать через long polling.
- Для прямых ссылок открой порт: sudo ufw allow 8080
  (и проверь, что он открыт в панели хостера).
