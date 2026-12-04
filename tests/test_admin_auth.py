"""Тесты двухэтапного входа администратора на живом PostgreSQL.

Набор поднимает временный кластер PostgreSQL 18 (nix shell nixpkgs#postgresql_18)
на свободном порту в /tmp/opencode/pg-admin, применяет database/schema.sql и
database/admin_schema.sql и проверяет сценарии backend/admin_auth.py:

    * верный пароль → запрос подтверждения; неверный — отказ и счётчик;
    * пять неверных паролей → блокировка на 5 минут даже для верной пары;
    * пять неверных кодов → блокировка подтверждения и общего состояния;
    * просроченный код, повторное использование кода;
    * верный код → сеанс на 8 часов, get_session/delete_session;
    * get_challenge не отдаёт код.

Если PostgreSQL или nix недоступны, набор пропускается: общий прогон не
должен падать на машине без базы. Кластер останавливается и удаляется в
teardown фикстуры.
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import uuid
from pathlib import Path

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.rows import dict_row

import backend.main as main
from backend import admin_auth, config, security

PROJECT_ROOT = Path(__file__).resolve().parents[1]
PG_DIR = Path("/tmp/opencode/pg-admin")
PREFERRED_PORT = int(os.environ.get("ADMIN_PG_PORT", "55441"))

TEST_LOGIN = "admin"
TEST_PASSWORD = "Admin12345!"
TEST_PHONE = "+79001234567"
TEST_CODE = "654321"
WRONG_CODE = "000000"


# --- Временный кластер ------------------------------------------------------


def _postgres_bindir() -> Path | None:
    """Каталог bin с initdb/pg_ctl версии 18 или None.

    Сначала берётся PostgreSQL 18 из nix shell (как в shell.nix проекта),
    затем — initdb из PATH. Если ничего не нашлось, тесты пропускаются.
    """
    override = os.environ.get("ADMIN_PG_BINDIR")
    if override:
        candidate = Path(override)
        if (candidate / "initdb").is_file():
            return candidate

    try:
        completed = subprocess.run(
            [
                "nix",
                "shell",
                "nixpkgs#postgresql_18",
                "-c",
                "bash",
                "-c",
                "command -v initdb",
            ],
            capture_output=True,
            text=True,
            timeout=240,
            cwd=PROJECT_ROOT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        completed = None

    if completed is not None and completed.returncode == 0:
        lines = [line.strip() for line in completed.stdout.splitlines() if line.strip()]
        if lines:
            initdb = Path(lines[-1])
            if initdb.is_file():
                return initdb.parent

    on_path = shutil.which("initdb")
    return Path(on_path).parent if on_path else None


def _free_port(preferred: int) -> int:
    """Свободный порт: сначала заданный, иначе любой свободный."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", preferred))
        except OSError:
            sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _run(command: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


@pytest.fixture(scope="session")
def pg_dsn() -> str:
    """Поднять временный кластер PostgreSQL и применить схему проекта."""
    bindir = _postgres_bindir()
    if bindir is None:
        pytest.skip("PostgreSQL не найден (ни nix shell, ни initdb в PATH)")

    initdb_bin = bindir / "initdb"
    pg_ctl_bin = bindir / "pg_ctl"
    if not initdb_bin.is_file() or not pg_ctl_bin.is_file():
        pytest.skip(f"в {bindir} нет initdb/pg_ctl")

    if PG_DIR.exists():
        shutil.rmtree(PG_DIR, ignore_errors=True)

    data_dir = PG_DIR / "data"
    socket_dir = PG_DIR / "socket"
    log_file = PG_DIR / "server.log"
    started = False
    port = _free_port(PREFERRED_PORT)
    dsn = f"postgresql://postgres@127.0.0.1:{port}/postgres"

    try:
        PG_DIR.mkdir(parents=True, exist_ok=True)
        socket_dir.mkdir(parents=True, exist_ok=True)

        initdb = _run(
            [
                str(initdb_bin),
                "-D",
                str(data_dir),
                "-U",
                "postgres",
                "-A",
                "trust",
                "--no-locale",
                "--encoding=UTF8",
                "--no-sync",
            ]
        )
        if initdb.returncode != 0:
            pytest.skip(
                "initdb не запустился: "
                + " ".join((initdb.stderr or initdb.stdout).split())[:400]
            )

        start = _run(
            [
                str(pg_ctl_bin),
                "-D",
                str(data_dir),
                "-l",
                str(log_file),
                "-o",
                f"-p {port} -h 127.0.0.1 -k {socket_dir}",
                "-w",
                "start",
            ]
        )
        if start.returncode != 0:
            details = ""
            if log_file.is_file():
                details = log_file.read_text(encoding="utf-8", errors="replace")
            pytest.skip(
                "pg_ctl не поднял кластер: "
                + " ".join((start.stderr or details).split())[:400]
            )
        started = True

        try:
            connection = psycopg.connect(dsn, autocommit=True, connect_timeout=5)
        except psycopg.Error as exc:
            pytest.skip(f"кластер не принимает соединения: {exc}")

        with connection:
            for name in ("schema.sql", "admin_schema.sql"):
                sql = (PROJECT_ROOT / "database" / name).read_text(encoding="utf-8")
                connection.execute(sql)

        yield dsn
    finally:
        if started:
            _run(
                [str(pg_ctl_bin), "-D", str(data_dir), "-m", "fast", "stop"],
                timeout=60,
            )
        shutil.rmtree(PG_DIR, ignore_errors=True)


@pytest.fixture(autouse=True)
def admin_settings(monkeypatch) -> None:
    """Учебные значения администратора из методички."""
    monkeypatch.setattr(config, "ADMIN_LOGIN", TEST_LOGIN)
    monkeypatch.setattr(config, "ADMIN_PASSWORD", TEST_PASSWORD)
    monkeypatch.setattr(config, "ADMIN_PHONE", TEST_PHONE)
    monkeypatch.setattr(config, "ADMIN_SMS_DEMO_CODE", TEST_CODE)


@pytest.fixture()
def conn(pg_dsn: str):
    """Чистое соединение на тест: служебные таблицы пусты."""
    connection = psycopg.connect(pg_dsn, row_factory=dict_row)
    try:
        connection.execute(
            "TRUNCATE admin_login_challenges, admin_sessions, admin_auth_state "
            "RESTART IDENTITY"
        )
        connection.commit()
        yield connection
    finally:
        connection.close()


@pytest.fixture()
def web(pg_dsn: str, monkeypatch) -> TestClient:
    """TestClient панели, направленный в тот же временный кластер."""
    monkeypatch.setattr(config, "DATABASE_URL", pg_dsn)
    return TestClient(main.app)


# --- Помощники --------------------------------------------------------------


def _authenticate(
    conn, login: str = TEST_LOGIN, password: str = TEST_PASSWORD
) -> tuple[bool, str]:
    """Вызвать первый шаг и зафиксировать изменения (как это делает запрос)."""
    result = admin_auth.authenticate_admin(login, password, conn)
    conn.commit()
    return result


def _create(conn) -> str:
    token = admin_auth.create_challenge(conn)
    conn.commit()
    return token


def _verify(conn, token: str, code: str = TEST_CODE) -> tuple[bool, str]:
    result = admin_auth.verify_challenge(conn, token, code)
    conn.commit()
    return result


def _auth_state(conn) -> dict:
    return conn.execute(
        "SELECT failed_attempts, blocked_until, "
        "       (blocked_until IS NOT NULL AND blocked_until > now()) AS is_blocked "
        "FROM admin_auth_state WHERE id = 1"
    ).fetchone()


def _challenge_row(conn, token: str) -> dict:
    return conn.execute(
        "SELECT id, code, attempts, expires_at, blocked_until, used_at "
        "FROM admin_login_challenges WHERE id = %s",
        (int(token),),
    ).fetchone()


def _admin_web_session(web, conn) -> None:
    """Выдать TestClient действующий сеанс панели без прохождения формы."""
    challenge = _create(conn)
    ok, session_token = _verify(conn, challenge)
    assert ok is True
    web.cookies.set(
        main.ADMIN_SESSION_COOKIE,
        security.sign_payload({"sid": str(session_token)}),
    )


def _csrf_token(response) -> str:
    return response.text.split('name="csrf_token" value="', 1)[1].split('"', 1)[0]


# --- Первый шаг: логин и пароль --------------------------------------------


def test_correct_credentials_allow_challenge(conn) -> None:
    ok, reason = _authenticate(conn)

    assert ok is True
    assert reason == ""
    assert _auth_state(conn)["failed_attempts"] == 0

    token = _create(conn)
    assert isinstance(token, str) and token
    assert _challenge_row(conn, token)["code"] == TEST_CODE


def test_wrong_password_is_refused_and_counted(conn) -> None:
    ok, reason = _authenticate(conn, password="wrong-password")

    assert ok is False
    assert reason == admin_auth.MSG_BAD_CREDENTIALS
    assert _auth_state(conn)["failed_attempts"] == 1
    assert _auth_state(conn)["blocked_until"] is None


def test_wrong_login_is_refused_and_counted(conn) -> None:
    ok, reason = _authenticate(conn, login="root")

    assert ok is False
    assert reason == admin_auth.MSG_BAD_CREDENTIALS
    assert _auth_state(conn)["failed_attempts"] == 1


def test_success_resets_failed_attempts(conn) -> None:
    _authenticate(conn, password="bad-1")
    _authenticate(conn, password="bad-2")
    assert _auth_state(conn)["failed_attempts"] == 2

    ok, _reason = _authenticate(conn)

    assert ok is True
    state = _auth_state(conn)
    assert state["failed_attempts"] == 0
    assert state["blocked_until"] is None


def test_five_wrong_passwords_block_even_correct_pair(conn) -> None:
    for _ in range(4):
        ok, _reason = _authenticate(conn, password="wrong")
        assert ok is False
        assert _auth_state(conn)["is_blocked"] is False

    ok, reason = _authenticate(conn, password="wrong")
    assert ok is False
    assert reason == admin_auth.MSG_BLOCKED

    state = _auth_state(conn)
    assert state["failed_attempts"] == 0
    assert state["is_blocked"] is True

    # Блокировка рассчитана на 5 минут и не длится дольше.
    left = conn.execute(
        "SELECT blocked_until - now() AS left FROM admin_auth_state WHERE id = 1"
    ).fetchone()["left"]
    assert left.total_seconds() > 4 * 60 + 50
    assert left.total_seconds() <= 5 * 60

    # Даже верная пара отвергается, пока блокировка действует.
    ok, reason = _authenticate(conn)
    assert ok is False
    assert reason == admin_auth.MSG_BLOCKED

    # После истечения блокировки верная пара снова проходит.
    conn.execute(
        "UPDATE admin_auth_state SET blocked_until = now() - interval '1 second' "
        "WHERE id = 1"
    )
    conn.commit()
    ok, _reason = _authenticate(conn)
    assert ok is True
    assert _auth_state(conn)["blocked_until"] is None


def test_unconfigured_admin_is_refused(conn, monkeypatch) -> None:
    monkeypatch.setattr(config, "ADMIN_LOGIN", "")

    ok, reason = _authenticate(conn, login="", password="")

    assert ok is False
    assert reason == admin_auth.MSG_NOT_CONFIGURED
    # Конфигурационная ошибка не создаёт состояние и не считает попытку.
    count = conn.execute("SELECT count(*) AS n FROM admin_auth_state").fetchone()
    assert count["n"] == 0


# --- Второй шаг: код подтверждения -----------------------------------------


def test_five_wrong_codes_block_even_correct_code(conn) -> None:
    assert _authenticate(conn)[0] is True
    token = _create(conn)

    for attempt in range(1, 5):
        ok, reason = _verify(conn, token, WRONG_CODE)
        assert ok is False
        assert reason == admin_auth.MSG_BAD_CODE
        row = _challenge_row(conn, token)
        assert row["attempts"] == attempt
        assert row["blocked_until"] is None

    ok, reason = _verify(conn, token, WRONG_CODE)
    assert ok is False
    assert reason == admin_auth.MSG_CHALLENGE_BLOCKED

    row = _challenge_row(conn, token)
    assert row["attempts"] == admin_auth.MAX_FAILED_ATTEMPTS
    assert row["blocked_until"] is not None

    # Блокировка подтверждения — 5 минут.
    left = conn.execute(
        "SELECT blocked_until - now() AS left FROM admin_login_challenges "
        "WHERE id = %s",
        (int(token),),
    ).fetchone()["left"]
    assert left.total_seconds() > 4 * 60 + 50
    assert left.total_seconds() <= 5 * 60

    # Блокировка перенесена в общее состояние: первый шаг тоже закрыт.
    state = _auth_state(conn)
    assert state["failed_attempts"] == 0
    assert state["is_blocked"] is True

    # Верный код не принимается ни в заблокированном запросе, ни на первом шаге.
    ok, reason = _verify(conn, token)
    assert ok is False
    assert reason == admin_auth.MSG_CHALLENGE_BLOCKED

    ok, reason = _authenticate(conn)
    assert ok is False
    assert reason == admin_auth.MSG_BLOCKED


def test_expired_challenge_is_rejected(conn) -> None:
    token = _create(conn)
    conn.execute(
        "UPDATE admin_login_challenges "
        "SET created_at = now() - interval '10 minutes', "
        "    expires_at = now() - interval '1 minute' "
        "WHERE id = %s",
        (int(token),),
    )
    conn.commit()

    ok, reason = _verify(conn, token)

    assert ok is False
    assert reason == admin_auth.MSG_CHALLENGE_EXPIRED
    assert _challenge_row(conn, token)["used_at"] is None


def test_used_challenge_is_rejected(conn) -> None:
    token = _create(conn)

    first = _verify(conn, token)
    second = _verify(conn, token)

    assert first[0] is True
    assert second[0] is False
    assert second[1] == admin_auth.MSG_CHALLENGE_USED
    assert _challenge_row(conn, token)["used_at"] is not None


def test_correct_code_creates_eight_hour_session(conn) -> None:
    token = _create(conn)

    ok, session_token = _verify(conn, token)

    assert ok is True
    session_id = uuid.UUID(session_token)
    session = admin_auth.get_session(conn, session_token)
    assert session is not None
    assert session["id"] == str(session_id)

    lifetime = session["expires_at"] - session["created_at"]
    assert lifetime.total_seconds() > (8 * 3600) - 60
    assert lifetime.total_seconds() <= 8 * 3600

    # Успех сбрасывает общий счётчик неудач.
    assert _auth_state(conn)["failed_attempts"] == 0


def test_get_session_ignores_expired_and_delete_revokes(conn) -> None:
    token = _create(conn)
    ok, session_token = _verify(conn, token)
    assert ok is True

    conn.execute(
        "UPDATE admin_sessions "
        "SET created_at = now() - interval '9 hours', "
        "    expires_at = now() - interval '1 hour' "
        "WHERE id = %s",
        (uuid.UUID(session_token),),
    )
    conn.commit()
    assert admin_auth.get_session(conn, session_token) is None

    # Новый сеанс: delete_session отзывает его, повторный вызов безопасен.
    token = _create(conn)
    ok, session_token = _verify(conn, token)
    assert ok is True
    assert admin_auth.get_session(conn, session_token) is not None

    admin_auth.delete_session(conn, session_token)
    conn.commit()

    assert admin_auth.get_session(conn, session_token) is None
    admin_auth.delete_session(conn, session_token)
    conn.commit()


# --- Состояние запроса и некорректные токены --------------------------------


def test_get_challenge_never_returns_code(conn) -> None:
    token = _create(conn)

    challenge = admin_auth.get_challenge(conn, token)

    assert challenge is not None
    assert "code" not in challenge
    assert challenge["attempts"] == 0
    assert challenge["used_at"] is None
    assert challenge["expires_at"] is not None
    # Код действительно сохранён в базе — скрыт только ответ наружу.
    assert _challenge_row(conn, token)["code"] == TEST_CODE


def test_unknown_tokens_are_handled_without_exceptions(conn) -> None:
    assert admin_auth.verify_challenge(conn, "not-a-token", TEST_CODE) == (
        False,
        admin_auth.MSG_CHALLENGE_NOT_FOUND,
    )
    assert admin_auth.verify_challenge(conn, "99999999", TEST_CODE) == (
        False,
        admin_auth.MSG_CHALLENGE_NOT_FOUND,
    )
    assert admin_auth.get_challenge(conn, "not-a-token") is None
    assert admin_auth.get_challenge(conn, "99999999") is None

    assert admin_auth.get_session(conn, "not-a-uuid") is None
    assert admin_auth.get_session(conn, str(uuid.uuid4())) is None
    admin_auth.delete_session(conn, "not-a-uuid")
    conn.commit()


def test_malformed_demo_code_is_configuration_error(monkeypatch) -> None:
    monkeypatch.setattr(config, "ADMIN_SMS_DEMO_CODE", "12")

    with pytest.raises(RuntimeError, match="6 цифр"):
        admin_auth.create_challenge(None)


# --- Страницы панели: состав заказа и EN-поля товара -----------------------


def test_admin_orders_shows_item_snapshot(web, conn) -> None:
    """Панель показывает состав заказа из снимка order_items, а не товар."""
    _admin_web_session(web, conn)

    phone = f"+79{uuid.uuid4().int % 10**9:09d}"
    user_id = conn.execute(
        "INSERT INTO users (phone) VALUES (%s) RETURNING id", (phone,)
    ).fetchone()["id"]
    product_id = conn.execute(
        "INSERT INTO products (name, category, sku, price, photo) "
        "VALUES (%s, %s, %s, %s, %s) RETURNING id",
        ("Текущее имя товара", "декор", f"SKU-{uuid.uuid4().hex[:10]}", "150.00", "vase.png"),
    ).fetchone()["id"]
    variant_id = conn.execute(
        "INSERT INTO product_variants (product_id, material, color, stock) "
        "VALUES (%s, 'PLA', 'White', 5) RETURNING id",
        (product_id,),
    ).fetchone()["id"]
    order_id = conn.execute(
        "INSERT INTO orders (user_id, recipient_name, address, total, checkout_token) "
        "VALUES (%s, 'Иван', 'Рига', 300, gen_random_uuid()) RETURNING id",
        (user_id,),
    ).fetchone()["id"]
    conn.execute(
        "INSERT INTO order_items "
        "(order_id, variant_id, product_name, variant_label, photo, price, qty) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s)",
        (
            order_id,
            variant_id,
            "Имя на момент покупки",
            "PLA / White",
            "vase.png",
            "150.00",
            2,
        ),
    )
    conn.commit()

    page = web.get("/admin/orders")

    assert page.status_code == 200
    # Снимок, а не текущее название товара: историю заказа нельзя переписать.
    assert "Имя на момент покупки" in page.text
    assert "Текущее имя товара" not in page.text
    assert "PLA / White" in page.text
    assert "2 × 150,00 ₽" in page.text
    assert "1 поз." in page.text
    assert "/static/uploads/vase.png" in page.text


def test_admin_product_form_saves_english_fields(web, conn) -> None:
    """Форма товара принимает EN-название и описание, create и update их пишут."""
    _admin_web_session(web, conn)
    page = web.get("/admin/products")
    assert page.status_code == 200
    assert 'name="name_en"' in page.text
    assert 'name="description_en"' in page.text
    csrf = _csrf_token(page)
    sku = f"EN-{uuid.uuid4().hex[:10]}"

    created = web.post(
        "/admin/products",
        data={
            "csrf_token": csrf,
            "name": "Ваза формы",
            "name_en": "Form vase EN",
            "sku": sku,
            "category": "декор",
            "price": "120.00",
            "description": "Русское описание",
            "description_en": "English description",
            "brand": "ShapeDrift",
            "is_published": "on",
        },
        follow_redirects=False,
    )
    assert created.status_code == 303

    row = conn.execute(
        "SELECT id, name_en, description_en FROM products WHERE sku = %s",
        (sku,),
    ).fetchone()
    assert row is not None
    assert row["name_en"] == "Form vase EN"
    assert row["description_en"] == "English description"

    updated = web.post(
        f"/admin/products/{row['id']}/update",
        data={
            "csrf_token": csrf,
            "name": "Ваза формы",
            "name_en": "Updated vase EN",
            "sku": sku,
            "category": "декор",
            "price": "120.00",
            "description": "Русское описание",
            "description_en": "Updated description EN",
            "brand": "ShapeDrift",
            "is_published": "on",
        },
        follow_redirects=False,
    )
    assert updated.status_code == 303

    saved = conn.execute(
        "SELECT name_en, description_en FROM products WHERE id = %s",
        (row["id"],),
    ).fetchone()
    assert saved["name_en"] == "Updated vase EN"
    assert saved["description_en"] == "Updated description EN"
