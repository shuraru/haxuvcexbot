#!/usr/bin/env bash
# Развёртывание конструктора постов на Ubuntu VPS.
# Запуск: sudo bash deploy.sh ДОМЕН
# ДОМЕН — домен, который уже указывает A-записью на IP этого сервера.
set -e
DOMAIN="$1"
if [ -z "$DOMAIN" ]; then
  echo "Использование: sudo bash deploy.sh ваш-домен.ру"
  exit 1
fi
APP_DIR=/opt/post-builder

echo "=== 1. Пакеты ==="
apt-get update -y
apt-get install -y python3 python3-venv python3-pip nginx certbot python3-certbot-nginx

echo "=== 2. Файлы приложения ==="
mkdir -p "$APP_DIR"
# Скрипт предполагает, что файлы проекта уже скопированы в $APP_DIR
if [ ! -f "$APP_DIR/main.py" ]; then
  echo "ОШИБКА: сначала скопируйте файлы проекта в $APP_DIR (например, через scp)"
  exit 1
fi

echo "=== 3. Пользователь и venv ==="
id -u builder &>/dev/null || useradd -r -s /usr/sbin/nologin builder
cd "$APP_DIR"
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
chown -R builder:builder "$APP_DIR"

if [ ! -f "$APP_DIR/.env" ]; then
  echo "=== 4. Конфиг ==="
  cp env.example "$APP_DIR/.env"
  echo "ОБЯЗАТЕЛЬНО: впишите MAIN_BOT_TOKEN и WEBAPP_URL=https://$DOMAIN в файл $APP_DIR/.env"
fi
chmod 600 "$APP_DIR/.env"

echo "=== 5. systemd ==="
cp bot.service /etc/systemd/system/bot.service
systemctl daemon-reload
systemctl enable --now bot

echo "=== 6. Nginx ==="
cat > /etc/nginx/sites-available/bot <<NGINX
server {
    listen 80;
    server_name $DOMAIN;

    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-Proto \$scheme;
    }
}
NGINX
ln -sf /etc/nginx/sites-available/bot /etc/nginx/sites-enabled/bot
rm -f /etc/nginx/sites-enabled/default
nginx -t && systemctl reload nginx

echo "=== 7. HTTPS-сертификат ==="
certbot --nginx -d "$DOMAIN" --non-interactive --agree-tos -m admin@"$DOMAIN"

echo ""
echo "ГОТОВО. Сервис: systemctl status bot | логи: tail -f $APP_DIR/bot.log"
echo "Не забудьте: WEBAPP_URL в .env должен быть https://$DOMAIN"
