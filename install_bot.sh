#!/bin/bash
set -e

# Проверка запуска из /root/bot/
if [[ "$PWD" != "/root/bot" ]]; then
  echo "Скрипт должен запускаться из /root/bot/! Текущая папка: $PWD"
  exit 1
fi

# Установка Python и pip
apt update
apt install -y python3 python3-venv python3-pip

# Установка nginx, если не установлен
if ! command -v nginx >/dev/null 2>&1; then
  echo "nginx не найден, устанавливаю..."
  apt install -y nginx
else
  echo "nginx уже установлен."
fi

# Установка certbot, если не установлен
if ! command -v certbot >/dev/null 2>&1; then
  echo "certbot не найден, устанавливаю..."
  apt install -y certbot
fi


# Перезапуск nginx для применения конфига (может быть нужен для certbot)
systemctl restart nginx

# --- Получение SSL-сертификата через certbot ---
echo "\n=== Получение SSL-сертификата для nginx ==="
read -p "Введите ваш домен для SSL (например, example.com): " DOMAIN

# Проверка, что домен не пустой
if [ -z "$DOMAIN" ]; then
  echo "Домен не введён, пропускаю получение сертификата."
else
  # Остановить nginx, если запущен
  systemctl stop nginx || true

  # Получить сертификат через certbot
  certbot certonly --standalone -d "$DOMAIN"

  # Создать папку для сертификатов, если нет
  mkdir -p /root/cert/

  # Скопировать сертификаты
  if [ -f "/etc/letsencrypt/live/$DOMAIN/fullchain.pem" ] && [ -f "/etc/letsencrypt/live/$DOMAIN/privkey.pem" ]; then
    cp "/etc/letsencrypt/live/$DOMAIN/fullchain.pem" /root/cert/fullchain.pem
    cp "/etc/letsencrypt/live/$DOMAIN/privkey.pem" /root/cert/privkey.pem
    echo "Сертификаты скопированы в /root/cert/"
  else
    echo "Сертификаты не найдены. Проверьте, что certbot успешно получил их."
  fi

# Копирование xuiweb.conf в конфиг nginx
cp service/xuiweb.conf /etc/nginx/conf.d/
  # Запустить nginx обратно
  systemctl start nginx
fi

echo "\nУстановка зависимостей Python..."
# Создание venv для бота
if [ ! -d "venv" ]; then
  python3 -m venv venv
fi
source venv/bin/activate
pip install --upgrade pip
pip install -r service/requirements.txt
deactivate

# Создание venv для web_admin
if [ ! -d "web_admin/venv" ]; then
  python3 -m venv web_admin/venv
fi
source web_admin/venv/bin/activate
pip install --upgrade pip
pip install -r service/requirements.txt
deactivate

# Создание venv для xuiweb
if [ ! -d "xuiweb/venv" ]; then
  python3 -m venv xuiweb/venv
fi
source xuiweb/venv/bin/activate
pip install --upgrade pip
pip install -r service/xuiweb.txt
deactivate

echo "\nУстановка завершена!"

echo "\nНастраиваю автозапуск сервисов..."
cp service/vpn-bot.service /etc/systemd/system/
cp service/vpn-webadmin.service /etc/systemd/system/
cp service/xuiweb.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now vpn-bot.service vpn-webadmin.service xuiweb.service

echo "\nБот и веб-админка запущены и добавлены в автозагрузку!"  