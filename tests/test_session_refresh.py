"""Buyer session renewal is limited to successful rendered responses."""

from __future__ import annotations

import time
from contextlib import contextmanager

from fastapi.testclient import TestClient
from itsdangerous.timed import TimestampSigner

import backend.main as main
from backend import config, security


@contextmanager
def _empty_cart_connection():
    """Соединение-заглушка для значка корзины: пустая корзина без базы.

    Страницы входа с подписанным сеансом покупателя запрашивают количество
    для бейджа; тест про продление сеанса не должен открывать PostgreSQL.
    """

    class _Cursor:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb) -> bool:
            return False

        def execute(self, *_args, **_kwargs) -> None:
            pass

        def fetchone(self) -> dict:
            return {"total": 0}

    class _Connection:
        def cursor(self, *_args, **_kwargs) -> _Cursor:
            return _Cursor()

    yield _Connection()


def _client_with_session(token: str) -> TestClient:
    client = TestClient(main.app)
    client.cookies.set(security.SESSION_COOKIE_NAME, token)
    return client


def test_authenticated_render_renews_expiry_and_preserves_csrf(monkeypatch) -> None:
    monkeypatch.setattr(main, "connection", _empty_cart_connection)
    payload = {"uid": 42, "role": "buyer"}
    csrf = security.ensure_csrf(payload)
    issued_at = int(time.time()) - config.SESSION_MAX_AGE + 60
    monkeypatch.setattr(TimestampSigner, "get_timestamp", lambda self: issued_at)
    old_token = security.sign_payload(payload)

    monkeypatch.setattr(TimestampSigner, "get_timestamp", lambda self: int(time.time()))
    response = _client_with_session(old_token).get("/login")

    assert response.status_code == 200
    refreshed = response.cookies.get(security.SESSION_COOKIE_NAME)
    assert refreshed and refreshed != old_token
    assert security.read_payload(refreshed) == payload

    after_old_expiry = issued_at + config.SESSION_MAX_AGE + 120
    monkeypatch.setattr(
        TimestampSigner, "get_timestamp", lambda self: after_old_expiry
    )
    assert security.read_payload(old_token) is None
    assert security.read_payload(refreshed) == payload
    assert security.read_payload(refreshed)[security.CSRF_SESSION_KEY] == csrf


def test_expired_buyer_cookie_is_not_resurrected(monkeypatch) -> None:
    monkeypatch.setattr(main, "connection", _empty_cart_connection)
    payload = {"uid": 42, "role": "buyer"}
    security.ensure_csrf(payload)
    expired_at = int(time.time()) - config.SESSION_MAX_AGE - 1
    monkeypatch.setattr(TimestampSigner, "get_timestamp", lambda self: expired_at)
    expired_token = security.sign_payload(payload)
    monkeypatch.setattr(TimestampSigner, "get_timestamp", lambda self: int(time.time()))

    response = _client_with_session(expired_token).get("/login")

    assert response.status_code == 200
    new_payload = security.read_payload(
        response.cookies.get(security.SESSION_COOKIE_NAME)
    )
    assert new_payload is not None
    assert "uid" not in new_payload


def test_error_page_does_not_refresh_authenticated_session() -> None:
    payload = {"uid": 42, "role": "buyer"}
    security.ensure_csrf(payload)

    response = _client_with_session(security.sign_payload(payload)).get(
        "/not-a-real-page"
    )

    assert response.status_code == 404
    assert response.cookies.get(security.SESSION_COOKIE_NAME) is None
