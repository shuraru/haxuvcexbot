# video_bot — Telegram-бот для скачивания видео

TikTok, Instagram, YouTube. Выбор качества по реальным форматам, аудио
mp3/m4a, фрагменты, плейлисты, живой прогресс, статистика, прямые ссылки
на файлы.

## Установка на сервер (long polling — самый простой путь)

```bash
sudo mkdir -p /opt/videobot
# залить файлы проекта в /opt/videobot
cd /opt/videobot
cp .env.example .env && nano .env        # вписать MAIN_BOT_TOKEN
sudo apt update && sudo apt install -y python3-pip ffmpeg
pip3 install -r requirements.txt

sudo cp videobot.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now videobot
journalctl -u videobot -f                # лог в реальном времени
```

Бот сам поднимается после падения и перезагрузки сервера.
В сервисе указан User=videobot — создайте пользователя, если запускаете
не от себя: `sudo adduser --disabled-password --gecos "" videobot`.

## Через Docker (вместо systemd)

```bash
docker build -t video-bot .
docker run -d --name video-bot --env-file .env -p 8080:8080 video-bot
```

В образ уже вшиты **yt-dlp и ffmpeg** — ошибка
`FileNotFoundError: yt-dlp` в этом образе невозможна, потому что
requirements.txt (с yt-dlp) ставится слоем RUN ещё при сборке.
Проверка внутри контейнера:
`docker exec -it video-bot yt-dlp --version`

## HTTPS и вебхук

- Вебхук Telegram принимает **только HTTPS**. Если домена с сертификатом
  нет — оставьте long polling (не заполняйте WEBHOOK_URL), это полноценный
  режим, ничего ограничивать не нужно.
- `WEBHOOK_SECRET` — любая случайная строка; Telegram прикладывает её к
  каждому запросу, бот проверяет заголовок и отбрасывает чужие.

## Прямые ссылки на файлы

Заполните `PUBLIC_URL` (например, https://bot.example.com) — к каждому
файлу бот будет прикладывать ссылку на 24 часа. Лимит Telegram в 50 МБ
перестаёт быть потолком: даже «не поместившийся» файл можно забрать по
ссылке. Нужен открытый порт (PORT, по умолчанию 8080) — в файрволе
(`ufw allow 8080`) и в панели хостера.

## Возможности в чате

- Кнопки качества строятся из реально доступных форматов видео
- `⚡️ Лучшее` и `🎵 Аудио mp3` (или m4a, если ffmpeg не установлен)
- Фрагмент: `ссылка 1:20-2:05`
- Плейлист: `ссылка #3` или `#3-5`
- До 5 ссылок одним сообщением, качаются параллельно
- `/stats` — статистика скачиваний (SQLite, файл stats.db)
- Кнопки «умирают» после клика, повторный клик игнорируется,
  недоступное качество подсказывает список доступных высот
- Лимит скачиваний на пользователя (DOWNLOADS_PER_HOUR) и чёрный список
  доменов (BLACKLIST_DOMAINS)
- Кэш файлов чистится по квоте MAX_CACHE_MB и по возрасту (2 часа)
