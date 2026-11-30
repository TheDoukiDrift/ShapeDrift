"""Тесты подписанных сессий и CSRF-защиты.

Проверяются три слоя backend/security.py:
    * подпись и проверка сессионного словаря (roundtrip, подделка, срок);
    * флаги cookie сеанса (HttpOnly, SameSite, Max-Age, Secure);
    * CSRF: стабильность токена в сеансе, сверка и FastAPI-зависимость
      require_csrf на мини-приложении (backend.main в тестах не участвует).

Для проверки срока подпись создаётся до подмены отметки времени, а при
чтении часы подписанта сдвигаются вперёд — так тест не зависит от реальных
задержек и не спит.
"""

from __future__ import annotations

import time

from fastapi import Depends, FastAPI, Request
from fastapi.testclient import TestClient
from itsdangerous.timed import TimestampSigner
from starlette.responses import Response

from backend import security


def _session_payload() -> dict:
    return {"guest_id": "g-123", "role": "customer"}


# --- Подпись и чтение -------------------------------------------------------


def test_sign_and_read_roundtrip() -> None:
    payload = _session_payload()

    token = security.sign_payload(payload)

    assert isinstance(token, str) and token
    assert security.read_payload(token) == payload


def _tamper_signature(token: str) -> str:
    """Детерминированно испортить подпись токена.

    Меняется ПЕРВЫЙ символ подписи, а не последний: в base64 последний символ
    может нести только неиспользуемые биты, и подмена иногда декодируется в те
    же байты — подпись остаётся валидной, тест флейкует. Первый символ всегда
    кодирует значащие биты, поэтому результат гарантированно другой.
    """
    payload, sep, signature = token.rpartition(".")
    assert sep and len(signature) >= 2, f"токен без полноценной подписи: {token!r}"
    replacement = "A" if signature[0] != "A" else "B"
    return f"{payload}.{replacement}{signature[1:]}"


def test_tampered_token_is_rejected() -> None:
    token = security.sign_payload(_session_payload())

    tampered = _tamper_signature(token)

    assert tampered != token
    assert security.read_payload(tampered) is None
    assert security.read_payload(token + "x") is None


def test_garbage_and_empty_token_return_none() -> None:
    assert security.read_payload(None) is None
    assert security.read_payload("") is None
    assert security.read_payload("not-a-signed-token") is None


def test_expired_token_is_rejected(monkeypatch) -> None:
    token = security.sign_payload(_session_payload())

    # Подписант создаётся заново на каждый вызов, поэтому часы сдвигаем
    # на уровне класса: любой новый экземпляр увидит «будущее» время.
    future = int(time.time()) + security.SESSION_MAX_AGE + 60
    monkeypatch.setattr(TimestampSigner, "get_timestamp", lambda self: future)

    assert security.read_payload(token) is None
    # Токен не «сломан», он именно истёк: с большим сроком читается.
    assert security.read_payload(
        token, max_age=security.SESSION_MAX_AGE + 120
    ) == _session_payload()


# --- Cookie сеанса ----------------------------------------------------------


def _cookie_header(secure: bool, monkeypatch) -> str:
    monkeypatch.setattr(security, "COOKIE_SECURE", secure)
    response = Response()
    security.set_session_cookie(response, _session_payload())
    return response.headers["set-cookie"]


def test_session_cookie_flags_without_secure(monkeypatch) -> None:
    header = _cookie_header(secure=False, monkeypatch=monkeypatch).lower()

    assert f"{security.SESSION_COOKIE_NAME}=" in header
    assert "httponly" in header
    assert "samesite=lax" in header
    assert f"max-age={security.SESSION_MAX_AGE}" in header
    assert "path=/" in header
    assert "secure" not in header


def test_session_cookie_secure_flag_follows_config(monkeypatch) -> None:
    header = _cookie_header(secure=True, monkeypatch=monkeypatch).lower()

    assert "secure" in header
    assert "httponly" in header


def test_session_cookie_value_is_readable() -> None:
    response = Response()
    security.set_session_cookie(response, _session_payload())

    raw = response.headers["set-cookie"]
    value = raw.split(";", 1)[0].split("=", 1)[1]

    assert security.read_payload(value) == _session_payload()


def test_delete_session_cookie_expires_it() -> None:
    response = Response()
    security.delete_session_cookie(response)

    header = response.headers["set-cookie"].lower()
    assert f"{security.SESSION_COOKIE_NAME}=" in header
    assert "max-age=0" in header or "expires=" in header


# --- CSRF-токены ------------------------------------------------------------


def test_ensure_csrf_is_stable_within_session() -> None:
    payload: dict = {}

    first = security.ensure_csrf(payload)
    second = security.ensure_csrf(payload)

    assert first
    assert first == second
    assert payload[security.CSRF_SESSION_KEY] == first


def test_verify_csrf_matches_only_exact_token() -> None:
    payload: dict = {"guest_id": "g-1"}
    token = security.ensure_csrf(payload)

    assert security.verify_csrf(payload, token) is True
    assert security.verify_csrf(payload, token + "x") is False
    assert security.verify_csrf(payload, token[:-1]) is False
    assert security.verify_csrf(payload, "") is False
    assert security.verify_csrf(payload, None) is False
    assert security.verify_csrf(None, token) is False
    assert security.verify_csrf({}, token) is False


# --- require_csrf на мини-приложении ---------------------------------------


def _build_app() -> FastAPI:
    app = FastAPI()

    @app.post("/secure", dependencies=[Depends(security.require_csrf)])
    def secure() -> dict:
        return {"ok": True}

    @app.post("/json", dependencies=[Depends(security.require_csrf)])
    def json_only() -> dict:
        return {"ok": True}

    @app.get("/session")
    def show_session(request: Request) -> dict:
        return {"session": security.session_from_request(request)}

    return app


def _client_with_session() -> tuple[TestClient, dict, str]:
    payload: dict = {"guest_id": "g-42"}
    token = security.ensure_csrf(payload)
    cookie = security.sign_payload(payload)
    client = TestClient(_build_app())
    client.cookies.set(security.SESSION_COOKIE_NAME, cookie)
    return client, payload, token


def test_require_csrf_rejects_post_without_token() -> None:
    client, _payload, _token = _client_with_session()

    response = client.post("/secure")

    assert response.status_code == 403
    assert response.json()["detail"] == "CSRF token missing or invalid"


def test_require_csrf_accepts_token_in_form() -> None:
    client, _payload, token = _client_with_session()

    response = client.post("/secure", data={security.CSRF_FIELD_NAME: token})

    assert response.status_code == 200
    assert response.json() == {"ok": True}


def test_require_csrf_accepts_token_in_header() -> None:
    client, _payload, token = _client_with_session()

    response = client.post("/secure", headers={security.CSRF_HEADER_NAME: token})

    assert response.status_code == 200


def test_require_csrf_handles_json_request_with_header() -> None:
    client, _payload, token = _client_with_session()

    accepted = client.post(
        "/json", json={"item": 1}, headers={security.CSRF_HEADER_NAME: token}
    )
    rejected = client.post("/json", json={"item": 1})

    assert accepted.status_code == 200
    assert rejected.status_code == 403


def test_require_csrf_rejects_token_from_other_session() -> None:
    client, _payload, _token = _client_with_session()
    foreign_token = security.new_csrf_token()

    response = client.post("/secure", data={security.CSRF_FIELD_NAME: foreign_token})

    assert response.status_code == 403


def test_session_from_request_reads_valid_cookie_and_rejects_tampered() -> None:
    client, payload, _token = _client_with_session()

    ok = client.get("/session")
    client.cookies.set(security.SESSION_COOKIE_NAME, "tampered-value")
    broken = client.get("/session")

    assert ok.status_code == 200
    assert ok.json()["session"] == payload
    assert broken.status_code == 200
    assert broken.json()["session"] is None
