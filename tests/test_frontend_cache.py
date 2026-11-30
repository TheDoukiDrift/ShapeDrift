"""Тесты серверного кэша описаний (backend.frontend_cache).

Redis в тестах подменяется объектом-заглушкой, поэтому набор работает без
установленного пакета ``redis`` и без запущенного сервера. Отдельный
интеграционный тест поднимает настоящий ``redis-server``, но пропускается,
если его нет в системе.

Время подменяется простым счётчиком, чтобы проверить TTL 60 секунд без
реального ожидания: чтение не должно продлевать срок жизни копии.
"""

from __future__ import annotations

import importlib.util
import shutil
import socket
import subprocess
import time

import pytest

from backend import config, frontend_cache


class _Clock:
    """Управляемые часы для проверки TTL."""

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now


class _FakeRedis:
    """Минимальный клиент Redis: get/set/delete в памяти.

    ``fail=True`` имитирует недоступный сервер — любое обращение поднимает
    исключение, которое модуль обязан погасить и уйти в память процесса.
    """

    def __init__(self, fail: bool = False) -> None:
        self.store: dict[str, bytes] = {}
        self.set_calls: list[tuple[str, bytes, int | None]] = []
        self.deleted: list[str] = []
        self.fail = fail

    def get(self, key: str) -> bytes | None:
        if self.fail:
            raise ConnectionError("redis is down")
        return self.store.get(key)

    def set(self, key: str, value: bytes, ex: int | None = None) -> bool:
        if self.fail:
            raise ConnectionError("redis is down")
        self.set_calls.append((key, value, ex))
        self.store[key] = value
        return True

    def delete(self, key: str) -> int:
        if self.fail:
            raise ConnectionError("redis is down")
        self.deleted.append(key)
        return 1 if self.store.pop(key, None) is not None else 0


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch: pytest.MonkeyPatch):
    """Сбросить кэш и подключение перед каждым тестом.

    По умолчанию Redis выключен (пустой адрес), как в .env.example, поэтому
    тесты проверяют память процесса, пока тест явно не включит Redis.
    """
    monkeypatch.setattr(config, "REDIS_URL", "")
    monkeypatch.setattr(frontend_cache, "_redis_client", None)
    monkeypatch.setattr(frontend_cache, "_redis_disabled_until", 0.0)
    frontend_cache._memory.clear()
    frontend_cache._stats["hits"] = 0
    frontend_cache._stats["misses"] = 0
    yield
    frontend_cache._memory.clear()


def test_loader_called_once_then_served_from_cache() -> None:
    calls: list[int] = []

    def loader() -> str:
        calls.append(1)
        return "Ваза «Дрифт» из PETG"

    first = frontend_cache.get_description(7, loader)
    second = frontend_cache.get_description(7, loader)

    assert first == second == "Ваза «Дрифт» из PETG"
    assert len(calls) == 1
    assert frontend_cache.cache_stats() == {
        "backend": "memory",
        "hits": 1,
        "misses": 1,
    }


def test_ttl_is_sixty_seconds_and_reading_does_not_extend_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _Clock()
    monkeypatch.setattr(frontend_cache, "time", clock)
    calls: list[int] = []

    def loader() -> str:
        calls.append(1)
        return "описание"

    assert frontend_cache.DEFAULT_TTL == 60

    frontend_cache.get_description(1, loader)  # промах, t = 0
    clock.now = 59.0
    assert frontend_cache.get_description(1, loader) == "описание"
    assert len(calls) == 1  # копия ещё жива

    clock.now = 60.5  # TTL истёк, хотя читали на 59-й секунде
    frontend_cache.get_description(1, loader)
    assert len(calls) == 2


def test_custom_ttl_parameter(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _Clock()
    monkeypatch.setattr(frontend_cache, "time", clock)
    calls: list[int] = []

    frontend_cache.get_description(2, lambda: calls.append(1) or "x", ttl=5)
    clock.now = 4.0
    frontend_cache.get_description(2, lambda: calls.append(2) or "x")
    clock.now = 6.0
    frontend_cache.get_description(2, lambda: calls.append(3) or "x")

    assert calls == [1, 3]


def test_invalidate_forces_loader_again() -> None:
    calls: list[int] = []

    def loader() -> str:
        calls.append(1)
        return f"версия {len(calls)}"

    assert frontend_cache.get_description(3, loader) == "версия 1"
    assert frontend_cache.get_description(3, loader) == "версия 1"

    frontend_cache.invalidate_description(3)

    assert frontend_cache.get_description(3, loader) == "версия 2"
    assert len(calls) == 2


def test_different_products_do_not_mix() -> None:
    assert frontend_cache.get_description(10, lambda: "десять") == "десять"
    assert frontend_cache.get_description(11, lambda: "одиннадцать") == "одиннадцать"
    # Первый товар по-прежнему отдаёт своё описание.
    assert frontend_cache.get_description(10, lambda: "чужое") == "десять"


def test_broken_redis_url_falls_back_to_memory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "REDIS_URL", "redis://127.0.0.1:1/0")
    calls: list[int] = []

    def loader() -> str:
        calls.append(1)
        return "из базы"

    assert frontend_cache.get_description(20, loader) == "из базы"
    assert frontend_cache.get_description(20, loader) == "из базы"
    assert len(calls) == 1
    assert frontend_cache.cache_stats()["backend"] == "memory"


def test_redis_error_mid_flight_does_not_raise(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "REDIS_URL", "redis://example.invalid:6379/0")
    monkeypatch.setattr(frontend_cache, "_redis_client", _FakeRedis(fail=True))
    calls: list[int] = []

    def loader() -> str:
        calls.append(1)
        return "описание"

    # get() падает -> модуль гасит ошибку и читает из памяти/базы.
    assert frontend_cache.get_description(21, loader) == "описание"
    assert frontend_cache.get_description(21, loader) == "описание"
    assert len(calls) == 1

    # invalidate тоже не должен поднимать исключение.
    frontend_cache.invalidate_description(21)
    assert frontend_cache.get_description(21, loader) == "описание"
    assert len(calls) == 2


def test_redis_backend_uses_key_and_ex_60(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeRedis()
    monkeypatch.setattr(config, "REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.setattr(frontend_cache, "_redis_client", fake)
    calls: list[int] = []

    def loader() -> str:
        calls.append(1)
        return "Ваза"

    assert frontend_cache.get_description(30, loader) == "Ваза"
    assert frontend_cache.get_description(30, loader) == "Ваза"

    assert len(calls) == 1
    key, value, ex = fake.set_calls[0]
    assert key == "shapedrift:description:30"
    assert value == "Ваза".encode("utf-8")
    assert ex == 60
    assert frontend_cache.cache_stats()["backend"] == "redis"

    frontend_cache.invalidate_description(30)
    assert fake.deleted == ["shapedrift:description:30"]
    assert frontend_cache.get_description(30, loader) == "Ваза"
    assert len(calls) == 2


def test_cache_stats_counts_hits_and_misses() -> None:
    frontend_cache.get_description(40, lambda: "a")
    frontend_cache.get_description(40, lambda: "a")
    frontend_cache.get_description(41, lambda: "b")

    stats = frontend_cache.cache_stats()
    assert stats["hits"] == 1
    assert stats["misses"] == 2


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _wait_for_port(port: int, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return True
        except OSError:
            time.sleep(0.05)
    return False


@pytest.mark.skipif(
    shutil.which("redis-server") is None
    or importlib.util.find_spec("redis") is None,
    reason="нужны redis-server и пакет redis (nix shell: redis + python пакет)",
)
def test_real_redis_roundtrip(monkeypatch: pytest.MonkeyPatch) -> None:
    """Интеграционный тест с настоящим Redis; пропускается без него."""
    port = _free_port()
    process = subprocess.Popen(
        [
            "redis-server",
            "--port",
            str(port),
            "--save",
            "",
            "--appendonly",
            "no",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        assert _wait_for_port(port), "redis-server не поднялся"
        monkeypatch.setattr(config, "REDIS_URL", f"redis://127.0.0.1:{port}/0")
        monkeypatch.setattr(frontend_cache, "_redis_client", None)
        monkeypatch.setattr(frontend_cache, "_redis_disabled_until", 0.0)
        frontend_cache._memory.clear()

        calls: list[int] = []

        def loader() -> str:
            calls.append(1)
            return "описание из базы"

        assert frontend_cache.get_description(50, loader) == "описание из базы"
        assert frontend_cache.get_description(50, loader) == "описание из базы"
        assert len(calls) == 1
        assert frontend_cache.cache_stats()["backend"] == "redis"

        import redis

        client = redis.Redis.from_url(config.REDIS_URL)
        assert client.get("shapedrift:description:50") == "описание из базы".encode()
        assert 0 < client.ttl("shapedrift:description:50") <= 60

        frontend_cache.invalidate_description(50)
        assert client.get("shapedrift:description:50") is None
        assert frontend_cache.get_description(50, loader) == "описание из базы"
        assert len(calls) == 2
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
