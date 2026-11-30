"""Подключение к PostgreSQL через psycopg.

Модуль читает DATABASE_URL из .env (см. backend.config), открывает соединение
и выдаёт его обработчикам по одному на запрос. Здесь же лежат вспомогательные
функции для запросов: commit при успехе, rollback при ошибке, закрытие
соединения в конце запроса.

Пул соединений не используется намеренно: в зависимостях проекта нет
psycopg_pool, а по методичке учебное приложение работает с одиночным
соединением на запрос.

Назначение модуля по методичке: держать единственное место, где приложение
знает адрес базы и правила работы с соединением, чтобы остальные модули
выполняли только SQL и не открывали соединения самостоятельно.

DATABASE_URL читается в момент вызова, а не при импорте модуля: так тесты
могут подменять config.DATABASE_URL через monkeypatch, а приложение — брать
актуальное значение из окружения.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator

import psycopg
from psycopg.rows import dict_row

from backend import config

# Таймаут установления соединения (секунды): недоступная база не должна
# подвешивать обработчик запроса на дефолтные долгие минуты TCP.
CONNECT_TIMEOUT = 3


@contextmanager
def connection(url: str | None = None) -> Iterator[psycopg.Connection]:
    """Открыть соединение на один запрос и закрыть его в любом случае.

    ``url`` по умолчанию берётся из ``config.DATABASE_URL`` в момент вызова:
    так тесты подменяют адрес через monkeypatch, а явный URL нужен служебным
    проверкам (health_check) и остаётся необязательным.

    Пустой DATABASE_URL — это ошибка конфигурации, а не сбой базы, поэтому
    она поднимается как RuntimeError с понятным текстом. Всё остальное
    (недоступный хост, неверный пароль) psycopg сообщает как
    psycopg.OperationalError.

    Соединение коммитится при успешном выходе из блока и откатывается при
    исключении; close() выполняется в finally даже после ошибки.
    """
    if url is None:
        url = config.DATABASE_URL
    if not url or not url.strip():
        raise RuntimeError("DATABASE_URL не задан в .env")

    conn = psycopg.connect(url, row_factory=dict_row, connect_timeout=CONNECT_TIMEOUT)

    try:
        yield conn
        conn.commit()
    except BaseException:
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001 — откат не должен скрывать исходную ошибку
            pass
        raise
    finally:
        conn.close()


def fetchone(sql: str, params: tuple = ()) -> dict | None:
    """Выполнить запрос и вернуть одну строку (dict) или None."""
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchone()


def fetchall(sql: str, params: tuple = ()) -> list[dict]:
    """Выполнить запрос и вернуть все строки списком dict."""
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall()


def health_check(url: str | None = None) -> bool:
    """Жива ли база: True, если SELECT 1 выполнился, иначе False.

    ``url`` по умолчанию читается из ``config.DATABASE_URL`` в момент вызова;
    явный адрес передаёт /health, чтобы проверялся именно тот DSN, который
    показывает приложение (и который подменяют тесты через main.DATABASE_URL).

    Исключения наружу не выпускаются: вызывающему (/health, мониторингу)
    нужен булев ответ, а не стектрейс.
    """
    try:
        with connection(url) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
    except Exception:  # noqa: BLE001 — любая проблема значит «база недоступна»
        return False
    return True
