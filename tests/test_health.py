"""Тесты каркаса: главная страница, /health и страница 404.

Тесты не требуют запущенного PostgreSQL: при недоступной или не настроенной
базе /health обязан вернуть 503 с JSON, а не упасть исключением. Поэтому
набор устойчив и на машине без базы, и на машине с поднятой базой.
"""

from __future__ import annotations

from fastapi.testclient import TestClient

import backend.main as main

client = TestClient(main.app)


def test_index_renders_shape_drift() -> None:
    response = client.get("/")
    assert response.status_code == 200
    assert "ShapeDrift" in response.text
    assert "печать по вашим моделям" in response.text


def test_health_with_broken_database_returns_503(monkeypatch) -> None:
    # Заведомо недоступный DSN: порт 1 на localhost, базы с таким именем нет.
    monkeypatch.setattr(
        main, "DATABASE_URL", "postgresql://nobody:nobody@127.0.0.1:1/none"
    )
    response = client.get("/health")

    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "error"
    assert body["detail"]


def test_health_is_stable_without_database() -> None:
    # Реальная конфигурация: либо база жива (200 ok), либо нет (503 error),
    # но никогда 500 и никогда необработанное исключение.
    response = client.get("/health")

    assert response.status_code in (200, 503)
    body = response.json()
    assert body["status"] in {"ok", "error"}
    if response.status_code == 503:
        assert body["detail"]


def test_unknown_page_renders_error_template() -> None:
    response = client.get("/no-such-page")

    assert response.status_code == 404
    assert "ShapeDrift" in response.text
    assert "не найдена" in response.text.lower()
