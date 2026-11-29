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
refs/        — исходные методички и материалы задания
```

## Запуск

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

Остальные шаги (запуск сервера, сборка CSS, сиды, тесты) добавляются по мере
готовности инфраструктуры проекта.
