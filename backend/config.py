"""Настройки приложения, прочитанные из .env в корне проекта.

Модуль — единственное место, где приложение читает переменные окружения.
Значения по умолчанию заданы только для адреса и порта uvicorn (удобная
локальная разработка) и для неопасных флагов (PAYMENTS_ENABLED,
SESSION_MAX_AGE); секреты (SECRET_KEY, YOOKASSA_SECRET_KEY), данные администратора (ADMIN_*) и
адрес базы (DATABASE_URL) берутся исключительно из окружения и не имеют
«зашитых» значений.

Путь к .env вычисляется от расположения файла, а не от текущего каталога,
поэтому настройки читаются одинаково при запуске из корня проекта,
из tests/ и из systemd-юнита.
"""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
ENV_FILE = BASE_DIR / ".env"

# Повторный вызов безопасен: python-dotenv не перезаписывает уже заданные
# переменные окружения, поэтому значения из shell имеют приоритет.
load_dotenv(ENV_FILE)


def _as_bool(value: str | None, default: bool = False) -> bool:
    """Разобрать булеву переменную окружения (true/1/yes/on)."""
    if value is None or not value.strip():
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _as_int(value: str | None, default: int) -> int:
    """Разобрать целое из окружения; при мусоре — значение по умолчанию."""
    try:
        return int(value) if value is not None and value.strip() else default
    except ValueError:
        return default


DATABASE_URL: str = os.getenv("DATABASE_URL", "").strip()
SECRET_KEY: str = os.getenv("SECRET_KEY", "").strip()
COOKIE_SECURE: bool = _as_bool(os.getenv("COOKIE_SECURE"), default=False)
PAYMENTS_ENABLED: bool = _as_bool(os.getenv("PAYMENTS_ENABLED"), default=False)
# --- Оплата ЮKassa (дополнительная глава 4) ---
# Идентификатор магазина и секретный ключ API. Пусто — оплата работает в
# учебном demo-режиме без сети; секреты имеют только тестовый магазин.
YOOKASSA_SHOP_ID: str = os.getenv("YOOKASSA_SHOP_ID", "").strip()
YOOKASSA_SECRET_KEY: str = os.getenv("YOOKASSA_SECRET_KEY", "").strip()
# Секрет приёма вебхука ЮKassa: уведомление приходит без cookie и CSRF,
# поэтому подлинность запроса подтверждается этим значением в заголовке
# X-Webhook-Secret. Пусто — эндпоинт вебхука отвечает 503: принимать
# уведомления нечем. Нужен только для главы об оплате.
PAYMENTS_WEBHOOK_SECRET: str = os.getenv("PAYMENTS_WEBHOOK_SECRET", "").strip()
HOST: str = os.getenv("HOST", "127.0.0.1").strip() or "127.0.0.1"
PORT: int = _as_int(os.getenv("PORT"), default=8000)

# Сколько живёт подписанная cookie-сессия (и вместе с ней CSRF-токен).
# По умолчанию 8 часов: рабочий день покупателя, за который корзина и заказ
# должны переживать перезапуск браузера, но старый токен не остаётся вечным.
SESSION_MAX_AGE: int = _as_int(os.getenv("SESSION_MAX_AGE"), default=28800)

# --- Панель администратора ---
# Логин и пароль первого шага входа; пусто — вход администратора не настроен.
ADMIN_LOGIN: str = os.getenv("ADMIN_LOGIN", "").strip()
ADMIN_PASSWORD: str = os.getenv("ADMIN_PASSWORD", "").strip()
# Телефон администратора и учебный код вместо настоящей SMS (второй шаг).
ADMIN_PHONE: str = os.getenv("ADMIN_PHONE", "").strip()
ADMIN_SMS_DEMO_CODE: str = os.getenv("ADMIN_SMS_DEMO_CODE", "").strip()

# Адрес Redis для необязательного кэша. Пусто — кэш живёт в процессе Python
# (или не используется вовсе); наличие значения ничего не ломает.
REDIS_URL: str = os.getenv("REDIS_URL", "").strip()
