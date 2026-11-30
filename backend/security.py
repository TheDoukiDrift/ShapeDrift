"""Сессии в подписанных cookie и CSRF-токены.

Модуль формирует данные сеанса покупателя, подписывает их SECRET_KEY через
itsdangerous и записывает в cookie с флагами HttpOnly, SameSite и Secure
(значение COOKIE_SECURE из .env). При чтении подпись проверяется, поэтому
подделанные и просроченные cookie отклоняются.

Контракт (имя — назначение):

    sign_payload(payload, max_age=None) -> str
        Подписать словарь и добавить отметку времени; при чтении токен
        старше max_age секунд (по умолчанию SESSION_MAX_AGE) недействителен.
    read_payload(token, max_age=None) -> dict | None
        Проверить подпись и срок. Любая ошибка (подделка, истечение,
        мусор вместо токена) — это None, а не исключение: обработчику
        проще проверить результат, чем ловить исключения.
    session_from_request(request) -> dict | None
        Прочитать и проверить cookie ``session`` текущего запроса.
    set_session_cookie(response, payload) -> None
    delete_session_cookie(response) -> None
        Записать/удалить cookie ``session`` (HttpOnly, SameSite=Lax,
        Max-Age=SESSION_MAX_AGE, Secure=COOKIE_SECURE, Path=/).
    new_csrf_token() -> str
        Случайный токен формы (secrets.token_urlsafe).
    ensure_csrf(session_payload) -> str
        Взять ``_csrf`` из сеанса или создать его и положить в словарь.
    verify_csrf(session_payload, submitted) -> bool
        Сверить присланный токен с сохранённым в сеансе (постоянное время).
    require_csrf(request) -> None
        FastAPI-зависимость: берёт ``csrf_token`` из формы или заголовка
        ``X-CSRF-Token`` и при несовпадении отвечает 403.

CSRF-токен привязан к сеансу: значение лежит в подписанной cookie рядом
с данными покупателя, а страница получает его для вставки в форму через
ensure_csrf. Так запрос с чужой страницы не может ни прочитать токен,
ни подделать cookie.

Назначение модуля по методичке: отделить проверку подлинности данных сеанса
от обработчиков страниц и дать им единые функции выдачи и проверки токенов.
Секреты и содержимое сеанса в логи не попадают.
"""

from __future__ import annotations

import hmac
import json
import secrets

from fastapi import HTTPException, Request, Response
from itsdangerous import BadData, URLSafeTimedSerializer

from backend.config import COOKIE_SECURE, SECRET_KEY, SESSION_MAX_AGE

# Имена cookie и полей собраны в константы, чтобы обработчики и шаблоны
# не расходились в написании.
SESSION_COOKIE_NAME = "session"
CSRF_SESSION_KEY = "_csrf"
CSRF_FIELD_NAME = "csrf_token"
CSRF_HEADER_NAME = "X-CSRF-Token"
COOKIE_PATH = "/"
COOKIE_SAMESITE = "lax"

# Соль отделяет подпись сеанса от любых других подписей на том же SECRET_KEY:
# токен, выпущенный для другой цели, не пройдёт проверку сеанса.
_serializer = URLSafeTimedSerializer(
    SECRET_KEY, salt="shapedrift.session", serializer=json
)


def sign_payload(payload: dict, max_age: int | None = None) -> str:
    """Вернуть подписанный токен с отметкой времени.

    ``max_age`` на подпись не влияет (срок хранится в самой отметке времени
    и проверяется при чтении), но принимается для симметрии с read_payload:
    код, который выпускает и читает токен, называет срок в одном месте.
    """
    del max_age
    return _serializer.dumps(payload)


def read_payload(token: str | None, max_age: int | None = None) -> dict | None:
    """Проверить подпись и срок токена; при любой ошибке вернуть None."""
    if not token:
        return None
    try:
        payload = _serializer.loads(
            token, max_age=SESSION_MAX_AGE if max_age is None else max_age
        )
    except (BadData, TypeError, ValueError):
        # BadData покрывает и BadSignature (подделка), и BadPayload (мусор
        # внутри подписанного блока), и SignatureExpired (истёк срок).
        return None
    return payload if isinstance(payload, dict) else None


def session_from_request(request: Request) -> dict | None:
    """Прочитать сеанс из cookie ``session`` текущего запроса."""
    return read_payload(request.cookies.get(SESSION_COOKIE_NAME))


def set_session_cookie(response: Response, payload: dict) -> None:
    """Записать подписанный сеанс в cookie с защитными флагами."""
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=sign_payload(payload),
        max_age=SESSION_MAX_AGE,
        httponly=True,
        samesite=COOKIE_SAMESITE,
        secure=COOKIE_SECURE,
        path=COOKIE_PATH,
    )


def delete_session_cookie(response: Response) -> None:
    """Удалить cookie сеанса (выход, сброс корзины)."""
    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        path=COOKIE_PATH,
        httponly=True,
        samesite=COOKIE_SAMESITE,
        secure=COOKIE_SECURE,
    )


def new_csrf_token() -> str:
    """Случайный CSRF-токен достаточной длины (32 байта энтропии)."""
    return secrets.token_urlsafe(32)


def ensure_csrf(session_payload: dict) -> str:
    """Вернуть ``_csrf`` сеанса, создав и сохранив его при отсутствии."""
    token = session_payload.get(CSRF_SESSION_KEY)
    if not isinstance(token, str) or not token:
        token = new_csrf_token()
        session_payload[CSRF_SESSION_KEY] = token
    return token


def verify_csrf(session_payload: dict | None, submitted: str | None) -> bool:
    """Сверить присланный токен с сохранённым в сеансе.

    Сравнение идёт в постоянное время (hmac.compare_digest), чтобы по
    времени ответа нельзя было подбирать токен посимвольно. Пустое или
    отсутствующее значение — всегда False.
    """
    if not session_payload or not isinstance(submitted, str) or not submitted:
        return False
    expected = session_payload.get(CSRF_SESSION_KEY)
    if not isinstance(expected, str) or not expected:
        return False
    return hmac.compare_digest(expected, submitted)


async def require_csrf(request: Request) -> None:
    """FastAPI-зависимость: пропустить запрос только с верным CSRF-токеном.

    Токен ищется сначала в заголовке ``X-CSRF-Token`` (JSON-запросы и fetch),
    затем в поле формы ``csrf_token`` (обычные HTML-формы). Для JSON-запроса
    форма не читается — остаётся только заголовок. При несовпадении или
    отсутствии токена — 403.
    """
    submitted = request.headers.get(CSRF_HEADER_NAME)
    if not submitted:
        # Для JSON-тела request.form() вернёт пустую форму и не тронет поток,
        # поэтому разбор безопасен для любого типа запроса.
        form = await request.form()
        value = form.get(CSRF_FIELD_NAME)
        if isinstance(value, str):
            submitted = value

    if not verify_csrf(session_from_request(request), submitted):
        raise HTTPException(
            status_code=403, detail="CSRF token missing or invalid"
        )
