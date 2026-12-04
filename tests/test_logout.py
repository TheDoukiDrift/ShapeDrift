"""Observable logout behavior for customer and admin sessions."""

from __future__ import annotations

from contextlib import contextmanager

from fastapi.testclient import TestClient

import backend.main as main
from backend import security


def _client_with_customer_session() -> tuple[TestClient, str]:
    payload = {"uid": 17, "role": "customer"}
    csrf_token = security.ensure_csrf(payload)
    client = TestClient(main.app)
    client.cookies.set(security.SESSION_COOKIE_NAME, security.sign_payload(payload))
    return client, csrf_token


def _admin_cookie(sid: str) -> str:
    return security.sign_payload({"sid": sid})


def test_customer_logout_requires_csrf() -> None:
    client, _csrf_token = _client_with_customer_session()

    response = client.post("/logout", follow_redirects=False)

    assert response.status_code == 403


def test_customer_logout_clears_customer_cookie_only() -> None:
    client, csrf_token = _client_with_customer_session()
    client.cookies.set(main.ADMIN_SESSION_COOKIE, _admin_cookie("synthetic-session"))
    client.cookies.set(main.ADMIN_CHALLENGE_COOKIE, security.sign_payload({"token": "1"}))

    response = client.post(
        "/logout",
        data={security.CSRF_FIELD_NAME: csrf_token},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/"
    cookie_headers = response.headers.get_list("set-cookie")
    assert any(
        header.lower().startswith(f"{security.SESSION_COOKIE_NAME}=")
        and ("max-age=0" in header.lower() or "expires=" in header.lower())
        for header in cookie_headers
    )
    assert not any(
        header.lower().startswith(f"{main.ADMIN_SESSION_COOKIE}=")
        or header.lower().startswith(f"{main.ADMIN_CHALLENGE_COOKIE}=")
        for header in cookie_headers
    )


def test_admin_logout_requires_csrf() -> None:
    client, _csrf_token = _client_with_customer_session()
    client.cookies.set(main.ADMIN_SESSION_COOKIE, _admin_cookie("synthetic-session"))

    response = client.post("/admin/logout", follow_redirects=False)

    assert response.status_code == 403


def test_admin_logout_revokes_session_and_clears_admin_cookies(monkeypatch) -> None:
    sid = "synthetic-session"
    client, csrf_token = _client_with_customer_session()
    client.cookies.set(main.ADMIN_SESSION_COOKIE, _admin_cookie(sid))
    client.cookies.set(main.ADMIN_CHALLENGE_COOKIE, security.sign_payload({"token": "1"}))
    deleted: list[str] = []

    class FakeTransaction:
        def commit(self) -> None:
            pass

    @contextmanager
    def fake_connection():
        yield FakeTransaction()

    def delete_session(conn, session_id: str) -> None:
        assert conn is not None
        deleted.append(session_id)

    monkeypatch.setattr(main, "connection", fake_connection)
    monkeypatch.setattr(main.admin_auth, "delete_session", delete_session)

    response = client.post(
        "/admin/logout",
        data={security.CSRF_FIELD_NAME: csrf_token},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/admin/login"
    assert deleted == [sid]
    cookie_headers = [header.lower() for header in response.headers.get_list("set-cookie")]
    for name in (main.ADMIN_SESSION_COOKIE, main.ADMIN_CHALLENGE_COOKIE):
        assert any(
            header.startswith(f"{name}=")
            and ("max-age=0" in header or "expires=" in header)
            for header in cookie_headers
        )
    assert not any(
        header.startswith(f"{security.SESSION_COOKIE_NAME}=")
        for header in cookie_headers
    )
