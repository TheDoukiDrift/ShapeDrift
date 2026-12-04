# ShapeDrift

Учебный интернет-магазин услуг 3D-печати и готовых печатных изделий, разрабатываемый по методическим рекомендациям ННГУ.

## Стек

- Python 3.15.2
- FastAPI + Uvicorn
- Jinja2
- HTMX
- Alpine.js
- Tailwind CSS (CLI)
- PostgreSQL 18

## Структура проекта

```
backend/     — серверный код (приложение FastAPI, модели, роутеры, сервисы)
frontend/    — шаблоны и статика
  templates/ — Jinja2-шаблоны
  static/    — CSS, JS, изображения, загрузки
  locales/   — файлы локализации
database/    — SQL-схема (schema.sql, admin_schema.sql)
scripts/     — служебные скрипты (init_db.py — создание БД и схемы, сиды и т. п.)
tests/       — тесты
tools/       — локальные инструменты (бинарник Tailwind CLI, в git не попадает)
images/      — исходные изображения и материалы для наполнения каталога
docs/        — документация проекта
deploy/      — пример конфигурации для VPS: nginx, systemd, runbook
refs/        — исходные методички и материалы задания
```

## Запуск

Все шаги ниже автоматизированы в `Makefile` — `make help` покажет список целей.

1. Скопировать образец конфигурации и подставить свои значения:

   ```
   cp .env.example .env
   ```

2. Создать базу данных и применить схему (нужны запущенный PostgreSQL и `.env`
   с верным `DATABASE_URL`, а также установленные зависимости из
   `requirements.txt`):

   ```
   pip install -r requirements.txt
   python scripts/init_db.py --create-db
   ```

   Скрипт создаёт базу `shapedrift`, если её ещё нет, и применяет
   `database/schema.sql` и `database/admin_schema.sql`. Повторный запуск
   безопасен. Если база уже создана вручную, достаточно
   `python scripts/init_db.py`.

Остальные шаги (запуск сервера, сборка CSS, тесты) добавляются по мере
готовности инфраструктуры проекта.

## Демонстрационное наполнение каталога

`scripts/seed_demo.py` — opt-in скрипт: при старте приложения он не
вызывается, без явного запуска в базе ничего не появляется. Он добавляет три
реальных изделия (геометрический стакан для ручек, органайзер для кабеля,
держатель наушников) с вариантами «материал × цвет» и остатками:

```
.venv/bin/python scripts/seed_demo.py
```

`DATABASE_URL` берётся из `.env`; база должна быть создана, а схема применена
(`python scripts/init_db.py`). Скрипт выполняется одной транзакцией и
re-run safe: товар ищется по SKU, а уже существующий товар с тем же SKU
пропускается целиком. Поэтому повторный запуск ничего не дублирует и не меняет
остатки, а другие товары, корзины и ранее созданные заказы не затрагиваются.

Фотографии скрипт не создаёт: их кладут отдельно в `frontend/static/demo/` под
именами `pen-pot.webp`, `cable-organizer.webp` и `headphone-stand.webp`
(адреса `/static/demo/...`). Если файла ещё нет, скрипт предупредит, но товар
добавит — картинка появится, как только файл окажется на месте.

Для ручной или очной демонстрации используйте отдельную локальную тестовую БД
и оставьте оплату выключенной, чтобы не вызывать платёжный API. Подробная
навигация по проектным документам — [`docs/README.md`](docs/README.md).

## Запуск через Podman Compose

Это замена главам 6 методички про Docker Desktop + WSL2. На NixOS контейнеры
запускаются через **Podman** (Docker в системе — только шим, ему нужен
запущенный демон, а Podman работает без демона и от обычного пользователя).
`compose.yaml` и `Containerfile` совместимы с обоими, но команды ниже — для
Podman.

Сервисы в `compose.yaml`:

| Сервис   | Образ             | Адрес на хосте         | Назначение                            |
|----------|-------------------|------------------------|---------------------------------------|
| `web`    | сборка из `Containerfile` | http://localhost:8000 | FastAPI-приложение                    |
| `db`     | `postgres:18`     | только внутри сети     | PostgreSQL, том `pgdata`              |
| `pgadmin`| `dpage/pgadmin4`  | http://localhost:5050  | веб-интерфейс к базе                  |
| `redis`  | `redis:8`         | только внутри сети     | необязательный кэш, профиль `cache`   |

Тома `pgdata` (данные PostgreSQL) и `uploads` (фотографии товаров из
`frontend/static/uploads`) переживают `podman-compose down` и пересоздание
контейнеров — загруженные через админку фото не теряются.

1. Поднять приложение, базу и pgAdmin одной командой (образ собирается из
   `Containerfile`):

   ```
   podman-compose up -d --build
   ```

   Внутри сети Compose база доступна по имени сервиса — `db:5432`; `127.0.0.1`
   внутри контейнера `web` означал бы сам `web`. Пароль и имя базы
   (`postgres` / `123` / `shapedrift`) заданы переменными сервиса `db`, поэтому
   база создаётся сама при первом запуске.

2. Применить схему (таблицы создаются через `IF NOT EXISTS`, повторный запуск
   безопасен). Флаг `--create-db` здесь **не нужен** — базу уже создал
   `postgres:18` по переменным `POSTGRES_DB`/`POSTGRES_PASSWORD`:

   ```
   podman-compose exec web python scripts/init_db.py
   ```

   Если запускать скрипт на хосте с пустой базой, понадобится
   `python scripts/init_db.py --create-db` — так требует локальный запуск из
   раздела выше.

3. Открыть в браузере:

   - приложение — http://localhost:8000
   - pgAdmin — http://localhost:5050 (учебные учётные данные `admin@example.com`
     / `admin`). В pgAdmin сервер добавляется вручную: Host — `db`, Port —
     `5432`, User — `postgres`, Password — `123`, база — `shapedrift`.

4. Остановить и удалить контейнеры (тома `pgdata` с данными базы и `uploads`
   с фотографиями сохраняются):

   ```
   podman-compose down
   ```

5. Необязательный Redis (глава 5) поднимается профилем:

   ```
   podman-compose --profile cache up -d
   ```

   Чтобы приложение им воспользовалось, добавьте в `environment` сервиса `web`
   строку `REDIS_URL: redis://redis:6379/0`.

Переменные окружения. `.env` в образ не копируется (он в `.dockerignore`), всё
приходит из `environment` в `compose.yaml`. `SECRET_KEY` по умолчанию
`dev-secret` — для чего-то кроме учебной машины задайте свой:

```
SECRET_KEY="$(openssl rand -hex 32)" podman-compose up -d
```

Панель администратора читает `ADMIN_LOGIN`, `ADMIN_PASSWORD`, `ADMIN_PHONE` и
`ADMIN_SMS_DEMO_CODE` только из окружения. В `compose.yaml` для них заданы
учебные значения по умолчанию из методички (`admin` / `Admin12345!` /
`+79001234567` / `654321`), поэтому двухэтапный вход в контейнере работает
сразу. Переопределить их можно переменными окружения хоста:

```
ADMIN_PASSWORD="$(openssl rand -hex 16)" podman-compose up -d
```

Те же значения есть в `.env.example` — их можно положить в `env_file` сервиса
`web` вместо `environment`.

Загруженные через админку фотографии товаров лежат в томе `uploads`
(`/app/frontend/static/uploads` внутри контейнера) и не пропадают при
пересоздании контейнера.

Проверить конфигурацию без запуска контейнеров:

```
podman-compose config
```

## Деплой на VPS

Пример развёртывания по главе 7 методички (Ubuntu 26.04 LTS, Nginx, systemd,
Certbot) лежит в [`deploy/README.md`](deploy/README.md). Там же — файлы
`deploy/nginx.conf` и `deploy/shapedrift.service`.

Коротко, что описано в runbook:

1. создать пользователя и каталог `/srv/shapedrift`, скопировать проект через
   `git clone`;
2. поставить Python-окружение (`nix-shell` из `shell.nix` или venv + pip) и
   PostgreSQL 18;
3. заполнить `.env` по образцу `.env.example` и применить схему
   (`python scripts/init_db.py --create-db`);
4. установить systemd-юнит и сайт Nginx, выпустить сертификат
   `certbot --nginx`;
5. проверить `/health`, смотреть логи через `journalctl -u shapedrift -f`,
   обновлять проект через `git pull`, `pip install -r requirements.txt`,
   `python scripts/build_assets.py` и `systemctl restart shapedrift`.

Конфигурация — образец: домен `example.com`, пользователь `shapedrift` и путь
`/srv/shapedrift` заменяются на свои. Реальный деплой не выполнялся.
