# Деплой ShapeDrift на VPS

Пример развёртывания по главе 7 методички: VPS с Ubuntu 26.04 LTS, приложение
в `/srv/shapedrift`, PostgreSQL 18, Nginx как приёмник запросов, systemd как
служба, Certbot для HTTPS.

> **Это образец конфигурации, а не запись реального деплоя.** Домен
> `example.com`, пользователь `shapedrift` и путь `/srv/shapedrift` —
> плейсхолдеры: замените их на свои во всех файлах (`deploy/nginx.conf`,
> `deploy/shapedrift.service`, командах ниже). Проверки `nginx -t` и
> `systemd-analyze verify` выполнялись только синтаксически, к реальному
> серверу ничего не применялось.

Файлы:

| Файл | Назначение |
|---|---|
| `deploy/nginx.conf` | server-блок для `example.com`: прокси на `127.0.0.1:8000`, статика из `/srv/shapedrift/frontend/static/` |
| `deploy/shapedrift.service` | systemd-юнит приложения |
| `deploy/README.md` | этот runbook |

## 0. Что понадобится

- VPS с Ubuntu 26.04 LTS и root/sudo.
- DNS-имя (A-запись на IP сервера). В примерах — `example.com`.
- Репозиторий проекта, доступный для `git clone` с сервера.

Пакеты:

```bash
sudo apt update
sudo apt install -y git nginx postgresql-18 certbot python3-certbot-nginx
```

`postgresql-18` — пакетный PostgreSQL из репозитория Ubuntu. Тот же PostgreSQL
18 и Python 3.15 объявлены в `shell.nix` в корне проекта — см. шаг 3.

## 1. Пользователь и каталог

```bash
sudo useradd --create-home --home-dir /srv/shapedrift --shell /bin/bash shapedrift
```

Если пользователь уже есть, шаг пропускается. Каталог `/srv/shapedrift`
создаётся как домашний каталог пользователя.

## 2. Код проекта

```bash
sudo -u shapedrift git clone <URL-репозитория> /srv/shapedrift
cd /srv/shapedrift
```

`git clone` в существующий пустой каталог допустим. Дальше все команды
выполняются из `/srv/shapedrift`.

## 3. Python-окружение

Нужен Python 3.15 (проект рассчитан на него). Два варианта.

**Вариант A — nix-shell (как на машине разработчика).** `shell.nix` уже
содержит `python315`, `postgresql_18` и `redis`:

```bash
nix-shell --run 'python -m venv .venv && .venv/bin/pip install -r requirements.txt'
```

**Вариант B — системный Python + venv.** Если Python 3.15 в репозитории
Ubuntu нет, поставьте его отдельно (deadsnakes/PPA или сборка) и создайте venv:

```bash
sudo apt install -y python3-venv python3-pip
python3 -m venv /srv/shapedrift/.venv
/srv/shapedrift/.venv/bin/pip install -r requirements.txt
```

Юнит из `deploy/shapedrift.service` запускает именно
`/srv/shapedrift/.venv/bin/python`, поэтому путь к venv менять не нужно.

## 4. PostgreSQL 18

Пакет `postgresql-18` из шага 0 уже запускает кластер. Создайте роль и базу
(пароль замените на свой и тот же пропишите в `DATABASE_URL`):

```bash
sudo -u postgres psql -c "CREATE ROLE shapedrift LOGIN PASSWORD 'СМЕНИТЕ_МЕНЯ' CREATEDB;"
```

Право `CREATEDB` нужно, чтобы `scripts/init_db.py --create-db` мог создать базу
сам. Альтернатива — создать базу вручную и запускать скрипт без флага:

```bash
sudo -u postgres createdb -O shapedrift shapedrift
```

## 5. Файл `.env`

```bash
cp .env.example .env
```

Заполните как минимум:

- `DATABASE_URL=postgresql://shapedrift:ПАРОЛЬ@localhost:5432/shapedrift` —
  роль и пароль из шага 4.
- `SECRET_KEY` — длинная случайная строка, например
  `openssl rand -hex 32`. Значение `change-me` из образца не оставляйте.
- `ADMIN_LOGIN`, `ADMIN_PASSWORD`, `ADMIN_PHONE`, `ADMIN_SMS_DEMO_CODE` —
  учётные данные панели управления; учебные значения из методички замените.
- `YOOKASSA_SHOP_ID`, `YOOKASSA_SECRET_KEY` — только если включаете оплату
  (`PAYMENTS_ENABLED=true`); иначе оставьте пустыми.
- `COOKIE_SECURE=true` — после настройки HTTPS (шаг 9), иначе cookie сеанса
  не будут помечаться `Secure`.

`.env` не коммитится (см. `.gitignore`). Права на файл:

```bash
chmod 600 .env
```

Те же переменные читает systemd через `EnvironmentFile` (см. юнит), а
приложение дополнительно разбирает `.env` само через python-dotenv.

## 6. Схема базы

```bash
.venv/bin/python scripts/init_db.py --create-db
```

Скрипт создаёт базу `shapedrift`, если её нет, и применяет
`database/schema.sql` и `database/admin_schema.sql` (плюс `payments_schema.sql`
при `PAYMENTS_ENABLED=true`). Повторный запуск безопасен.

## 7. Проверка запуска вручную

До установки службы убедитесь, что приложение поднимается:

```bash
.venv/bin/python -m uvicorn backend.main:app --host 127.0.0.1 --port 8000
```

В другом терминале:

```bash
curl -s http://127.0.0.1:8000/health
# {"status":"ok"}
```

`503` означает, что база недоступна или `DATABASE_URL` не задан. Остановите
uvicorn (Ctrl+C) перед следующим шагом.

## 8. systemd-служба

```bash
sudo cp deploy/shapedrift.service /etc/systemd/system/shapedrift.service
sudo systemctl daemon-reload
sudo systemctl enable --now shapedrift
sudo systemctl status shapedrift
```

Юнит запускает uvicorn только на `127.0.0.1:8000`, перезапускает процесс при
падении (`Restart=always`) и пишет вывод в journal. Владелец процесса —
`shapedrift` (в юните это `User=`/`Group=`; при необходимости замените на
`www-data`).

Логи:

```bash
journalctl -u shapedrift -f
```

## 9. Nginx и HTTPS

```bash
sudo cp deploy/nginx.conf /etc/nginx/sites-available/shapedrift
sudo ln -s /etc/nginx/sites-available/shapedrift /etc/nginx/sites-enabled/shapedrift
sudo rm -f /etc/nginx/sites-enabled/default
sudo nginx -t
sudo systemctl reload nginx
```

Проверка по HTTP: `curl -I http://example.com/health` (после того как DNS
указывает на сервер).

Сертификат Let's Encrypt и HTTPS-блок:

```bash
sudo certbot --nginx -d example.com -d www.example.com
```

Certbot сам допишет `listen 443 ssl` и пути к сертификату в конфиг (готовый
вариант есть закомментированным в `deploy/nginx.conf`), продлит сертификат
таймером и предложит редирект с HTTP на HTTPS. После этого поставьте в `.env`
`COOKIE_SECURE=true` и перезапустите службу:

```bash
sudo systemctl restart shapedrift
```

Проверка:

```bash
curl -s https://example.com/health
```

## 10. Статика и загрузки

Nginx отдаёт `/static/` напрямую из `/srv/shapedrift/frontend/static/`.
Перед первым запуском соберите CSS:

```bash
.venv/bin/python scripts/build_assets.py
```

Скрипт берёт `tools/tailwindcss` (если он положен вручную) или падает на
`npx @tailwindcss/cli@4.3.3`. Каталог `frontend/static/uploads/` должен быть
записываем пользователем службы:

```bash
chown -R shapedrift:shapedrift /srv/shapedrift/frontend/static/uploads
```

Фотографии, загруженные локально до деплоя, автоматически не переносятся —
их нужно скопировать отдельно или загрузить заново через админку.

## 11. Обновление

```bash
cd /srv/shapedrift
sudo -u shapedrift git pull
.venv/bin/pip install -r requirements.txt
.venv/bin/python scripts/build_assets.py
.venv/bin/python scripts/init_db.py          # если менялась схема; безопасно всегда
sudo systemctl restart shapedrift
```

Проверка после обновления: `curl -s http://127.0.0.1:8000/health` и
`journalctl -u shapedrift -n 50`.

## 12. Что заменить в этом примере

- `example.com` / `www.example.com` — на своё DNS-имя (nginx, certbot).
- `shapedrift` — на своего пользователя службы (systemd, права на каталоги).
- `/srv/shapedrift` — на свой путь (systemd, nginx, команды).
- `DATABASE_URL`, `SECRET_KEY`, `ADMIN_*`, `YOOKASSA_*` — на реальные секреты
  в `.env`; в репозиторий они не попадают.
