"""Двухэтапный вход администратора: пароль и учебный код.

Модуль проверяет пару «пароль + одноразовый код подтверждения» и ведёт
сеанс администратора. Логин и пароль берутся из .env (ADMIN_LOGIN,
ADMIN_PASSWORD), учебный код — тоже из .env (ADMIN_SMS_DEMO_CODE): в учебной
версии SMS не отправляется, а подставляется значение из настроек.

Состояние входа живёт в таблицах базы:
    admin_auth_state        — счётчик неудачных попыток и блокировка подбора;
    admin_login_challenges  — выданные коды подтверждения, число попыток
                              и отметка об использовании;
    admin_sessions          — действующие сеансы панели управления.
Успешный вход помечает сеанс отдельным признаком, который читают обработчики
панели управления.

Контракт (имя — назначение):

    authenticate_admin(login, password, conn) -> (bool, str)
        Первый шаг. Сверяет логин и пароль с config.ADMIN_* в постоянное
        время (hmac.compare_digest). Пока действует блокировка подбора —
        отказ. Пятая ошибка подряд обнуляет счётчик и ставит блокировку на
        5 минут; успех сбрасывает счётчик. При успехе — (True, "").
    create_challenge(conn) -> str
        Выдать одноразовый код из ADMIN_SMS_DEMO_CODE на 5 минут.
        Возвращает строковый токен запроса подтверждения.
    verify_challenge(conn, challenge_token, code) -> (bool, str)
        Второй шаг. Проверяет код в постоянное время. Пятая ошибка в одном
        запросе блокирует подтверждение на 5 минут и переносит блокировку в
        admin_auth_state. Верный код помечается использованным и создаёт
        сеанс на 8 часов: при успехе — (True, session_token).
    get_session(conn, token) -> dict | None
        Действующий (не истёкший) сеанс по токену или None.
    delete_session(conn, token) -> None
        Отозвать сеанс (выход из панели).
    get_challenge(conn, token) -> dict | None
        Состояние запроса подтверждения для экрана ввода кода. Код в ответ
        не попадает: он хранится только в базе.

Назначение модуля по методичке: не пускать в панель управления по одному
паролю — второй фактор подтверждает, что вход выполняет владелец магазина,
а не тот, кто подобрал пароль.
"""

from __future__ import annotations

import hmac
import uuid

import psycopg

from backend import config

# Правила блокировки и сроков собраны в константы, чтобы SQL, тесты и
# страницы панели говорили об одном и том же.
MAX_FAILED_ATTEMPTS = 5
BLOCK_MINUTES = 5
CHALLENGE_TTL_MINUTES = 5
SESSION_TTL_HOURS = 8
DEMO_CODE_LENGTH = 6

# Тексты отказов возвращаются наружу как причина: обработчик показывает их
# пользователю, не раскрывая, что именно не совпало (логин или пароль).
MSG_NOT_CONFIGURED = "Вход администратора не настроен."
MSG_BLOCKED = "Слишком много неудачных попыток. Вход заблокирован на 5 минут."
MSG_BAD_CREDENTIALS = "Неверный логин или пароль."
MSG_CHALLENGE_NOT_FOUND = "Запрос подтверждения не найден. Начните вход заново."
MSG_CHALLENGE_USED = "Код уже использован. Начните вход заново."
MSG_CHALLENGE_EXPIRED = "Срок действия кода истёк. Начните вход заново."
MSG_CHALLENGE_BLOCKED = (
    "Слишком много неверных кодов. Подтверждение заблокировано на 5 минут."
)
MSG_BAD_CODE = "Неверный код подтверждения."

# Тип результата первого и второго шага: (успех, причина отказа или токен).
AuthResult = tuple[bool, str]


def _as_bytes(value: object) -> bytes:
    """Привести значение к bytes для hmac.compare_digest.

    compare_digest не принимает str с не-ASCII символами (кириллический
    логин вызвал бы TypeError), поэтому сравниваем байты UTF-8. Не-строка
    считается пустой строкой: форма могла не прислать поле.
    """
    return value.encode("utf-8") if isinstance(value, str) else b""


def _challenge_id(token: object) -> int | None:
    """Разобрать строковый токен запроса подтверждения в id.

    Токен — непрозрачная строка для вызывающего кода; внутри это id записи
    admin_login_challenges. Мусор вместо токена даёт None, а не исключение.
    """
    if isinstance(token, bool) or token is None:
        return None
    try:
        value = int(str(token).strip())
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _session_id(token: object) -> uuid.UUID | None:
    """Разобрать токен сеанса в UUID; мусор — None."""
    try:
        return uuid.UUID(str(token))
    except (TypeError, ValueError, AttributeError):
        return None


def _lock_auth_state(conn: psycopg.Connection) -> dict:
    """Вернуть строку admin_auth_state, заблокировав её до конца транзакции.

    Таблица рассчитана на одну строку, но при первом входе её может ещё не
    быть: INSERT ... DO NOTHING создаёт её, SELECT ... FOR UPDATE
    выстраивает одновременные попытки в очередь и не даёт потерять счётчик.
    """
    conn.execute(
        "INSERT INTO admin_auth_state (id) VALUES (1) "
        "ON CONFLICT (id) DO NOTHING"
    )
    row = conn.execute(
        "SELECT failed_attempts, blocked_until, "
        "       (blocked_until IS NOT NULL AND blocked_until > now()) AS is_blocked "
        "FROM admin_auth_state WHERE id = 1 FOR UPDATE"
    ).fetchone()
    # Строка гарантированно существует после INSERT выше.
    return row  # type: ignore[return-value]


def _block_auth_state(conn: psycopg.Connection) -> None:
    """Поставить общую блокировку входа на 5 минут и обнулить счётчик.

    Блокировка после исчерпания кодов переносится в общее состояние, чтобы
    подбор не продолжался на первом шаге с тем же паролем.
    """
    conn.execute(
        "INSERT INTO admin_auth_state (id) VALUES (1) "
        "ON CONFLICT (id) DO NOTHING"
    )
    conn.execute(
        "UPDATE admin_auth_state "
        "SET failed_attempts = 0, "
        "    blocked_until = now() + make_interval(mins => %s), "
        "    updated_at = now() "
        "WHERE id = 1",
        (BLOCK_MINUTES,),
    )


def _reset_auth_state(conn: psycopg.Connection) -> None:
    """Сбросить счётчик неудач и снять блокировку после успешного входа."""
    conn.execute(
        "INSERT INTO admin_auth_state (id) VALUES (1) "
        "ON CONFLICT (id) DO NOTHING"
    )
    conn.execute(
        "UPDATE admin_auth_state "
        "SET failed_attempts = 0, blocked_until = NULL, updated_at = now() "
        "WHERE id = 1"
    )


def authenticate_admin(login: str, password: str, conn: psycopg.Connection) -> AuthResult:
    """Первый шаг входа: проверить логин и пароль.

    Возвращает (True, "") при верной паре и (False, причина) иначе.
    Неверная пара увеличивает общий счётчик; пятая ошибка подряд обнуляет
    счётчик и ставит блокировку на 5 минут. Пока блокировка действует,
    отказ выдаётся даже на верные логин и пароль.
    """
    expected_login = config.ADMIN_LOGIN
    expected_password = config.ADMIN_PASSWORD
    if not expected_login or not expected_password:
        return False, MSG_NOT_CONFIGURED

    state = _lock_auth_state(conn)
    if state["is_blocked"]:
        return False, MSG_BLOCKED

    # Оба сравнения выполняются всегда: ранний выход по логину выдал бы,
    # какая половина пары неверна, и сократил бы время ответа.
    login_ok = hmac.compare_digest(_as_bytes(login), _as_bytes(expected_login))
    password_ok = hmac.compare_digest(
        _as_bytes(password), _as_bytes(expected_password)
    )
    if login_ok and password_ok:
        _reset_auth_state(conn)
        return True, ""

    attempts = state["failed_attempts"] + 1
    if attempts >= MAX_FAILED_ATTEMPTS:
        _block_auth_state(conn)
        return False, MSG_BLOCKED

    conn.execute(
        "UPDATE admin_auth_state "
        "SET failed_attempts = %s, blocked_until = NULL, updated_at = now() "
        "WHERE id = 1",
        (attempts,),
    )
    return False, MSG_BAD_CREDENTIALS


def create_challenge(conn: psycopg.Connection) -> str:
    """Выдать одноразовый код подтверждения на 5 минут.

    Код берётся из ADMIN_SMS_DEMO_CODE: настоящая SMS в учебной версии не
    отправляется. Возвращается строковый токен записи — по нему второй шаг
    находит выданный код.
    """
    code = config.ADMIN_SMS_DEMO_CODE
    if len(code) != DEMO_CODE_LENGTH or not code.isdigit():
        raise RuntimeError(
            "ADMIN_SMS_DEMO_CODE должен состоять ровно из 6 цифр: "
            "проверьте .env и перезапустите приложение."
        )

    row = conn.execute(
        "INSERT INTO admin_login_challenges (code, expires_at) "
        "VALUES (%s, now() + make_interval(mins => %s)) "
        "RETURNING id",
        (code, CHALLENGE_TTL_MINUTES),
    ).fetchone()
    return str(row["id"])


def verify_challenge(
    conn: psycopg.Connection, challenge_token: str, code: str
) -> AuthResult:
    """Второй шаг входа: проверить код и выдать сеанс.

    Отказ без изменения счётчика: запроса нет, код уже использован, срок
    истёк или подтверждение заблокировано. Неверный код увеличивает
    attempts; пятая ошибка ставит блокировку на 5 минут и в самом запросе,
    и в общем состоянии admin_auth_state. Верный код помечается
    использованным (повторно не принимается) и создаёт сеанс на 8 часов.
    """
    challenge_id = _challenge_id(challenge_token)
    if challenge_id is None:
        return False, MSG_CHALLENGE_NOT_FOUND

    row = conn.execute(
        "SELECT id, code, attempts, used_at, "
        "       (expires_at < now()) AS is_expired, "
        "       (blocked_until IS NOT NULL AND blocked_until > now()) AS is_blocked "
        "FROM admin_login_challenges WHERE id = %s FOR UPDATE",
        (challenge_id,),
    ).fetchone()
    if row is None:
        return False, MSG_CHALLENGE_NOT_FOUND
    if row["used_at"] is not None:
        return False, MSG_CHALLENGE_USED
    if row["is_expired"]:
        return False, MSG_CHALLENGE_EXPIRED
    if row["is_blocked"]:
        return False, MSG_CHALLENGE_BLOCKED

    if not hmac.compare_digest(_as_bytes(code), _as_bytes(row["code"])):
        attempts = row["attempts"] + 1
        if attempts >= MAX_FAILED_ATTEMPTS:
            conn.execute(
                "UPDATE admin_login_challenges "
                "SET attempts = %s, "
                "    blocked_until = now() + make_interval(mins => %s) "
                "WHERE id = %s",
                (MAX_FAILED_ATTEMPTS, BLOCK_MINUTES, challenge_id),
            )
            _block_auth_state(conn)
            return False, MSG_CHALLENGE_BLOCKED

        conn.execute(
            "UPDATE admin_login_challenges SET attempts = %s WHERE id = %s",
            (attempts, challenge_id),
        )
        return False, MSG_BAD_CODE

    conn.execute(
        "UPDATE admin_login_challenges SET used_at = now() WHERE id = %s",
        (challenge_id,),
    )
    session = conn.execute(
        "INSERT INTO admin_sessions (expires_at) "
        "VALUES (now() + make_interval(hours => %s)) "
        "RETURNING id",
        (SESSION_TTL_HOURS,),
    ).fetchone()
    _reset_auth_state(conn)
    return True, str(session["id"])


def get_session(conn: psycopg.Connection, token: str) -> dict | None:
    """Вернуть действующий сеанс по токену или None.

    Истёкшие сеансы не возвращаются: срок проверяется по часам базы, а не
    по часам процесса. Токен неверного формата — тоже None, без исключения.
    """
    session_id = _session_id(token)
    if session_id is None:
        return None

    row = conn.execute(
        "SELECT id, created_at, expires_at FROM admin_sessions "
        "WHERE id = %s AND expires_at > now()",
        (session_id,),
    ).fetchone()
    if row is None:
        return None

    session = dict(row)
    session["id"] = str(session["id"])
    return session


def delete_session(conn: psycopg.Connection, token: str) -> None:
    """Отозвать сеанс; неизвестный или битый токен ничего не делает."""
    session_id = _session_id(token)
    if session_id is None:
        return
    conn.execute("DELETE FROM admin_sessions WHERE id = %s", (session_id,))


def get_challenge(conn: psycopg.Connection, token: str) -> dict | None:
    """Вернуть состояние запроса подтверждения без кода.

    Экран второго шага показывает, сколько попыток осталось и не истёк ли
    код, но сам код из базы наружу не отдаётся: его вводит пользователь.
    """
    challenge_id = _challenge_id(token)
    if challenge_id is None:
        return None

    row = conn.execute(
        "SELECT id, code, attempts, expires_at, blocked_until, used_at, created_at "
        "FROM admin_login_challenges WHERE id = %s",
        (challenge_id,),
    ).fetchone()
    if row is None:
        return None

    challenge = dict(row)
    challenge.pop("code", None)
    return challenge
