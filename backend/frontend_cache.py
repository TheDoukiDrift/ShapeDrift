"""Серверный кэш описаний товаров (необязательный Redis + память процесса).

Модуль кэширует только текст описания товара — самое «тяжёлое» поле карточки,
которое читается на каждой странице и меняется редко. Цена, остаток и признак
публикации по-прежнему читаются из PostgreSQL в транзакции: копия описания не
разрешает продажу и не заменяет проверку актуальности.

Схема работы по методичке (глава 5, §5.1–5.3): ключ
``shapedrift:description:{id}``, TTL 60 секунд, при промахе (MISS) значение
загружается из базы и кладётся в кэш с ``ex=60``; чтение TTL не продлевает.
При изменении товара вызывающий код инвалидирует ключ, чтобы покупатель не
увидел старое описание до истечения срока.

Redis необязателен: адрес берётся из ``config.REDIS_URL``, пустое значение или
недоступный сервер означают «прозрачный» переход на словарь в памяти процесса
(тот же TTL). Ошибка кэша никогда не должна ронять страницу товара, поэтому
все обращения к Redis обёрнуты в try/except, а сокет ограничен таймаутом в
одну секунду. Пакет ``redis`` может отсутствовать — импорт выполняется лениво.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Callable

from backend import config

# Срок жизни копии описания в секундах (глава 5 методички).
DEFAULT_TTL = 60

# Префикс ключа: одинаковый для Redis и для отладки.
KEY_PREFIX = "shapedrift:description:"

# Сколько ждать Redis, прежде чем считать его недоступным. Ограничение
# обязательно: иначе зависший сервер задержит ответ страницы товара.
_SOCKET_TIMEOUT = 1

# Пауза перед повторной попыткой подключиться к Redis после ошибки, чтобы
# недоступный сервер не добавлял секунду ожидания к каждому запросу.
_RETRY_COOLDOWN = 30.0

# Словарь процесса: product_id -> (описание, момент истечения по monotonic).
_memory: dict[int, tuple[str, float]] = {}
_memory_lock = threading.Lock()

# Счётчики для отладки и тестов.
_stats: dict[str, int] = {"hits": 0, "misses": 0}

# Лениво созданный клиент Redis и время, до которого попытки запрещены.
_redis_client: Any | None = None
_redis_disabled_until: float = 0.0


def _key(product_id: int) -> str:
    """Ключ кэша для товара (общий для Redis и памяти)."""
    return f"{KEY_PREFIX}{product_id}"


def _disable_redis() -> None:
    """Отключить Redis после ошибки и запомнить паузу до новой попытки."""
    global _redis_client, _redis_disabled_until
    _redis_client = None
    _redis_disabled_until = time.monotonic() + _RETRY_COOLDOWN


def _get_redis() -> Any | None:
    """Вернуть рабочий клиент Redis или ``None``, если его нет.

    Клиент создаётся один раз; проверка ``ping`` сразу отсекает недоступный
    сервер. Любая ошибка (пустой адрес, отсутствующий пакет, таймаут) означает
    переход на кэш в памяти и не поднимается наружу.
    """
    global _redis_client, _redis_disabled_until

    if not config.REDIS_URL:
        return None
    if _redis_client is not None:
        return _redis_client
    if time.monotonic() < _redis_disabled_until:
        return None

    try:
        import redis  # type: ignore[import-not-found]

        client = redis.Redis.from_url(
            config.REDIS_URL,
            socket_connect_timeout=_SOCKET_TIMEOUT,
            socket_timeout=_SOCKET_TIMEOUT,
            decode_responses=False,
        )
        client.ping()
    except Exception:  # ImportError, неверный URL, таймаут, отказ соединения
        _redis_disabled_until = time.monotonic() + _RETRY_COOLDOWN
        return None

    _redis_client = client
    return client


def _memory_get(product_id: int, now: float) -> str | None:
    """Прочитать неистёкшую копию из памяти процесса."""
    with _memory_lock:
        entry = _memory.get(product_id)
        if entry is None or entry[1] <= now:
            return None
        return entry[0]


def _memory_set(product_id: int, value: str, ttl: int, now: float) -> None:
    """Положить копию в память процесса с тем же TTL, что и у Redis."""
    with _memory_lock:
        _memory[product_id] = (value, now + ttl)


def get_description(
    product_id: int,
    loader: Callable[[], str],
    ttl: int = DEFAULT_TTL,
) -> str:
    """Вернуть описание товара, при промахе загрузив его через ``loader``.

    Сначала проверяется Redis (если он настроен и доступен), затем словарь
    процесса. При промахе вызывается ``loader`` — обычно запрос к PostgreSQL —
    и результат кладётся в оба доступных хранилища с TTL ``ttl`` (по умолчанию
    60 секунд). Значение хранится в UTF-8. Ошибка кэша не прерывает запрос:
    описание в этом случае просто читается из базы.
    """
    key = _key(product_id)
    client = _get_redis()

    if client is not None:
        try:
            cached = client.get(key)
        except Exception:
            _disable_redis()
            client = None
        else:
            if cached is not None:
                _stats["hits"] += 1
                if isinstance(cached, bytes):
                    return cached.decode("utf-8")
                return str(cached)

    now = time.monotonic()
    cached = _memory_get(product_id, now)
    if cached is not None:
        _stats["hits"] += 1
        return cached

    _stats["misses"] += 1
    value = loader()
    text = value if isinstance(value, str) else str(value)

    if client is not None:
        try:
            client.set(key, text.encode("utf-8"), ex=ttl)
        except Exception:
            _disable_redis()

    _memory_set(product_id, text, ttl, now)
    return text


def invalidate_description(product_id: int) -> None:
    """Удалить копию описания из Redis и из памяти процесса.

    Вызывается после изменения товара в панели администратора, чтобы не ждать
    истечения TTL. Недоступность Redis не мешает очистить локальную копию и не
    поднимает исключение.
    """
    key = _key(product_id)

    client = _get_redis()
    if client is not None:
        try:
            client.delete(key)
        except Exception:
            _disable_redis()

    with _memory_lock:
        _memory.pop(product_id, None)


def cache_stats() -> dict[str, Any]:
    """Вернуть состояние кэша для отладки и тестов.

    ``backend`` — ``redis``, если клиент доступен, иначе ``memory``;
    ``hits``/``misses`` считаются по обоим хранилищам вместе.
    """
    backend = "redis" if _get_redis() is not None else "memory"
    return {
        "backend": backend,
        "hits": _stats["hits"],
        "misses": _stats["misses"],
    }
