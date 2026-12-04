"""Значок корзины в шапке без PostgreSQL.

Набор проверяет только решения помощника ``main._cart_badge_count`` и то,
что витрина без cookie корзины не открывает соединение с базой. Счётчик на
реальных строках (сеанс покупателя и действующая гостевая cookie) проверяет
tests/test_shop.py на временном кластере.
"""

from __future__ import annotations

import re
from contextlib import contextmanager
from types import SimpleNamespace

from fastapi.testclient import TestClient

import backend.main as main


@contextmanager
def _forbidden_connection(*_args, **_kwargs):
    """Соединение, обращение к которому означает лишний запрос в базу."""
    raise AssertionError("без cookie корзины соединение открывать нельзя")
    yield  # pragma: no cover — нужен, чтобы функция была генератором


def _request(path: str, cookies: dict | None = None):
    """Минимальный заменитель Request для проверки помощника."""
    return SimpleNamespace(
        url=SimpleNamespace(path=path),
        cookies=cookies or {},
        headers={},
    )


def _badge_class(html: str) -> str:
    match = re.search(r'<span id="cart-count"[^>]*class="([^"]*)"', html)
    assert match is not None, "в ответе нет #cart-count"
    return match.group(1)


def test_badge_count_without_session_or_guest_cookie_skips_database(
    monkeypatch,
) -> None:
    """Без сеанса и гостевой cookie счётчик неизвестен, база не трогается."""
    monkeypatch.setattr(main, "connection", _forbidden_connection)

    assert main._cart_badge_count(_request("/"), {}) is None


def test_badge_count_skips_admin_pages(monkeypatch) -> None:
    """Админка не запрашивает корзину, даже если гостевая cookie ещё жива."""
    monkeypatch.setattr(main, "connection", _forbidden_connection)

    request = _request("/admin/products", {"guest_cart": "signed"})
    assert main._cart_badge_count(request, {"uid": 1}) is None


def test_template_context_keeps_existing_cart_count_without_query(
    monkeypatch,
) -> None:
    """Если cart_count уже в контексте, повторного SQL нет.

    /cart и HTMX-фрагменты считают количество из уже загруженных строк через
    _cart_context; помощник не должен дублировать запрос.
    """
    monkeypatch.setattr(main, "connection", _forbidden_connection)

    ctx, _payload, _existing = main._template_context(
        _request("/cart"), {"cart_count": 7}
    )

    assert ctx["cart_count"] == 7


def test_badge_count_does_not_create_guest_cart(monkeypatch) -> None:
    """GET не создаёт корзину: недействительная cookie даёт None."""

    class _Connection:
        pass

    @contextmanager
    def fake_connection():
        yield _Connection()

    monkeypatch.setattr(main, "connection", fake_connection)
    monkeypatch.setattr(
        main.guest_cart, "find_guest_cart", lambda _conn, _token: None
    )

    def forbidden_create(*_args, **_kwargs):
        raise AssertionError("GET не должен создавать гостевую корзину")

    monkeypatch.setattr(main.guest_cart, "ensure_guest_cart", forbidden_create)

    assert main._cart_badge_count(_request("/", {"guest_cart": "signed"}), {}) is None


def test_storefront_render_without_cookies_does_not_open_database(monkeypatch) -> None:
    """Страница без cookie корзины рендерится и скрывает значок, не ходя в базу."""
    monkeypatch.setattr(main, "connection", _forbidden_connection)

    response = TestClient(main.app).get("/legal/terms")

    assert response.status_code == 200
    assert "hidden" in _badge_class(response.text).split()
