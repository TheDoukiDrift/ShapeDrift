"""Настройки приложения, прочитанные из .env в корне проекта.

Модуль — единственное место, где приложение читает переменные окружения.
Значения по умолчанию заданы только для адреса и порта uvicorn (удобная
локальная разработка); секреты (SECRET_KEY) и адрес базы (DATABASE_URL)
берутся исключительно из окружения и не имеют «зашитых» значений.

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
HOST: str = os.getenv("HOST", "127.0.0.1").strip() or "127.0.0.1"
PORT: int = _as_int(os.getenv("PORT"), default=8000)
