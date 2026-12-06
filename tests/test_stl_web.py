"""Тесты страницы «Печать по STL» и предварительной сметы.

Расчёт живёт в backend.stl_calc (trimesh + numpy-stl) и разрабатывается
отдельным юнитом. Пока модуля или его зависимостей нет, набор пропускается
целиком: остальные страницы магазина от него не зависят.

CSRF берётся так же, как его выдаёт страница: подписанный сеанс гостя с
``_csrf`` в payload и cookie ``session`` рядом.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from backend import security

pytest.importorskip("backend.stl_calc")

import backend.main as main  # noqa: E402 — импорт после проверки модуля расчёта


def _client_with_csrf() -> tuple[TestClient, str]:
    """Клиент с сеансом гостя и токеном из этого сеанса."""
    payload: dict = {}
    token = security.ensure_csrf(payload)
    client = TestClient(main.app)
    client.cookies.set(security.SESSION_COOKIE_NAME, security.sign_payload(payload))
    return client, token


def _cube_stl(size_mm: float = 20.0) -> bytes:
    """Бинарный STL куба — минимальная замкнутая модель для расчёта."""
    trimesh = pytest.importorskip("trimesh")
    mesh = trimesh.creation.box(extents=(size_mm, size_mm, size_mm))
    return bytes(mesh.export(file_type="stl"))


# --- Страница ---------------------------------------------------------------


def test_stl_page_renders_form_with_csrf() -> None:
    """GET /stl отдаёт форму, токен и честную подпись о предварительном расчёте."""
    client = TestClient(main.app)

    response = client.get("/stl")

    assert response.status_code == 200
    body = response.text
    assert 'action="/stl/estimate"' in body
    assert 'enctype="multipart/form-data"' in body
    assert 'name="file"' in body
    assert 'name="csrf_token"' in body
    assert "Расчёт предварительный" in body
    assert "20 МиБ" in body

    # Гостю сеанс создаётся вместе со страницей: токен формы есть в cookie.
    cookie = response.cookies.get(security.SESSION_COOKIE_NAME)
    payload = security.read_payload(cookie)
    assert payload is not None
    assert payload.get(security.CSRF_SESSION_KEY)


def test_stl_page_lists_material_tariffs() -> None:
    """На странице видны тарифы MATERIALS и формула цены."""
    client = TestClient(main.app)

    response = client.get("/stl")

    assert response.status_code == 200
    assert "PLA" in response.text
    assert "Тарифы материалов" in response.text
    assert "машинного часа" in response.text


def test_stl_page_offers_scale_and_local_preview() -> None:
    body = TestClient(main.app).get("/stl").text
    assert 'name="scale_percent"' in body
    assert 'id="stl-preview"' in body
    assert "/static/js/stl-preview.js" in body


def test_estimate_uses_scale_from_form() -> None:
    client, token = _client_with_csrf()
    result = client.post(
        "/stl/estimate",
        data={"csrf_token": token, "scale_percent": "50"},
        files={"file": ("cube.stl", _cube_stl(), "model/stl")},
    )
    assert result.status_code == 200
    assert result.json()["dimensions_mm"] == {"x": 10, "y": 10, "z": 10}
    assert result.json()["scale_percent"] == 50


# --- Смета ------------------------------------------------------------------


def test_estimate_requires_csrf() -> None:
    """POST без CSRF-токена отклоняется до разбора файла."""
    client = TestClient(main.app)

    response = client.post(
        "/stl/estimate",
        data={"material": "PLA", "layer_height": "0.2", "infill": "0.15"},
        files={"file": ("cube.stl", b"solid cube", "model/stl")},
    )

    assert response.status_code == 403


def test_estimate_returns_price_for_valid_stl() -> None:
    """Замкнутый куб даёт положительную оценку цены и пометку estimate."""
    client, token = _client_with_csrf()

    response = client.post(
        "/stl/estimate",
        data={
            "csrf_token": token,
            "material": "PLA",
            "layer_height": "0.2",
            "infill": "0.15",
        },
        files={"file": ("cube.stl", _cube_stl(), "model/stl")},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["price_rub"] > 0
    assert body["estimate"] is True


def test_estimate_rejects_garbage_bytes() -> None:
    """Мусор вместо STL — 400 и ok=False с текстом ошибки."""
    client, token = _client_with_csrf()

    response = client.post(
        "/stl/estimate",
        data={"csrf_token": token, "material": "PLA"},
        files={"file": ("broken.stl", b"this is definitely not an STL file", "model/stl")},
    )

    assert response.status_code == 400
    body = response.json()
    assert body["ok"] is False
    assert body["error"]


def test_estimate_rejects_unknown_material() -> None:
    """Материал вне MATERIALS не доходит до расчёта."""
    client, token = _client_with_csrf()

    response = client.post(
        "/stl/estimate",
        data={"csrf_token": token, "material": "UNOBTANIUM"},
        files={"file": ("cube.stl", _cube_stl(), "model/stl")},
    )

    assert response.status_code == 400
    assert response.json()["ok"] is False
