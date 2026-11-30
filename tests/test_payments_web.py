"""Веб-поток оплаты: редирект чекаута, вебхук и статус на странице заказа.

Набор проверяет интеграцию backend.payments с маршрутами FastAPI через
TestClient на живом PostgreSQL:

    * checkout при PAYMENTS_ENABLED=false — прежний 303 на /orders/{id} без
      платежа и без редиректа на страницу оплаты;
    * checkout при включённой оплате в demo-режиме (ключей нет) — 303 на
      /orders/{id} и строка payments со статусом demo;
    * сбой create_payment не откатывает заказ: честное сообщение на /cart;
    * /payments/webhook: 503 без секрета, 400 с неверным заголовком,
      200 с верным секретом и подтверждение заказа;
    * /orders/{id} показывает статус оплаты.

По образцу tests/test_payments.py набор поднимает временный кластер
PostgreSQL 18 на порту 55449 в /tmp/opencode/pg-payweb и применяет
database/schema.sql и database/payments_schema.sql. Если PostgreSQL 18 или
nix недоступны, тесты пропускаются.
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import uuid
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.rows import dict_row

import backend.main as main
from backend import config, payments, security

PROJECT_ROOT = Path(__file__).resolve().parents[1]
PG_ROOT = Path("/tmp/opencode/pg-payweb")
PG_DATA = PG_ROOT / "data"
PG_SOCKET = PG_ROOT / "socket"
PG_LOG_FILE = PG_ROOT / "server.log"
PREFERRED_PORT = int(os.environ.get("PAYWEB_PG_PORT", "55449"))
PG_USER = "postgres"
PG_DB = "payments_web_test"
NIX_PACKAGE = "nixpkgs#postgresql_18"


# --- Временный кластер PostgreSQL -------------------------------------------


def _postgres_bindir() -> Path | None:
    """Каталог bin с initdb версии 18 (nix) или initdb из PATH."""
    override = os.environ.get("PAYWEB_PG_BINDIR")
    if override and (Path(override) / "initdb").is_file():
        return Path(override)

    if shutil.which("nix"):
        try:
            completed = subprocess.run(
                ["nix", "shell", NIX_PACKAGE, "-c", "bash", "-c",
                 "command -v initdb"],
                capture_output=True,
                text=True,
                timeout=240,
                cwd=PROJECT_ROOT,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            completed = None
        if completed is not None and completed.returncode == 0:
            lines = [
                line.strip()
                for line in completed.stdout.splitlines()
                if line.strip()
            ]
            if lines and Path(lines[-1]).is_file():
                return Path(lines[-1]).parent

    on_path = shutil.which("initdb")
    return Path(on_path).parent if on_path else None


def _free_port(preferred: int) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", preferred))
        except OSError:
            sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _run(command: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(
        command, capture_output=True, text=True, timeout=timeout, check=False
    )


@pytest.fixture(scope="session")
def dsn() -> str:
    """Поднять временный кластер, применить обе схемы и вернуть DSN."""
    bindir = _postgres_bindir()
    if bindir is None:
        pytest.skip("PostgreSQL не найден (ни nix shell, ни initdb в PATH)")

    initdb_bin = bindir / "initdb"
    pg_ctl_bin = bindir / "pg_ctl"
    createdb_bin = bindir / "createdb"
    for binary in (initdb_bin, pg_ctl_bin, createdb_bin):
        if not binary.is_file():
            pytest.skip(f"в {bindir} нет {binary.name}")

    shutil.rmtree(PG_ROOT, ignore_errors=True)
    PG_ROOT.mkdir(parents=True, exist_ok=True)
    PG_SOCKET.mkdir(parents=True, exist_ok=True)
    port = _free_port(PREFERRED_PORT)
    started = False

    try:
        initdb = _run(
            [
                str(initdb_bin),
                "-D",
                str(PG_DATA),
                "-U",
                PG_USER,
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
                str(PG_DATA),
                "-l",
                str(PG_LOG_FILE),
                "-o",
                f"-p {port} -h 127.0.0.1 -k {PG_SOCKET}",
                "-w",
                "start",
            ]
        )
        if start.returncode != 0:
            details = ""
            if PG_LOG_FILE.is_file():
                details = PG_LOG_FILE.read_text(encoding="utf-8", errors="replace")
            pytest.skip(
                "pg_ctl не поднял кластер: "
                + " ".join((start.stderr or details).split())[:400]
            )
        started = True

        createdb = _run(
            [
                str(createdb_bin),
                "-h",
                "127.0.0.1",
                "-p",
                str(port),
                "-U",
                PG_USER,
                PG_DB,
            ]
        )
        if createdb.returncode != 0:
            pytest.skip(
                "createdb не удался: " + " ".join(createdb.stderr.split())[:400]
            )

        url = f"postgresql://{PG_USER}@127.0.0.1:{port}/{PG_DB}"
        try:
            with psycopg.connect(url, autocommit=True, connect_timeout=5) as conn:
                conn.execute(
                    (PROJECT_ROOT / "database" / "schema.sql").read_text(
                        encoding="utf-8"
                    )
                )
                conn.execute(
                    (PROJECT_ROOT / "database" / "payments_schema.sql").read_text(
                        encoding="utf-8"
                    )
                )
        except psycopg.Error as exc:
            pytest.skip(f"схема не применилась: {exc}")

        yield url
    finally:
        if started:
            _run(
                [str(pg_ctl_bin), "-D", str(PG_DATA), "-m", "fast", "stop"],
                timeout=60,
            )
        shutil.rmtree(PG_ROOT, ignore_errors=True)


@pytest.fixture()
def db(dsn: str):
    """Соединение для подготовки данных; автокоммит, чтобы видело приложение."""
    connection = psycopg.connect(dsn, autocommit=True, row_factory=dict_row)
    try:
        yield connection
    finally:
        connection.close()


@pytest.fixture(autouse=True)
def _config(monkeypatch, dsn: str):
    """Направить приложение в тестовый кластер и выключить оплату по умолчанию."""
    monkeypatch.setattr(config, "DATABASE_URL", dsn)
    monkeypatch.setattr(config, "PAYMENTS_ENABLED", False)
    monkeypatch.setattr(config, "YOOKASSA_SHOP_ID", "")
    monkeypatch.setattr(config, "YOOKASSA_SECRET_KEY", "")
    monkeypatch.setattr(config, "PAYMENTS_WEBHOOK_SECRET", "")


@pytest.fixture()
def client():
    return TestClient(main.app)


# --- Помощники --------------------------------------------------------------


def _enable_payments(monkeypatch) -> None:
    """Включить оплату в demo-режиме: флаг есть, ключей нет."""
    monkeypatch.setattr(config, "PAYMENTS_ENABLED", True)
    monkeypatch.setattr(config, "YOOKASSA_SHOP_ID", "")
    monkeypatch.setattr(config, "YOOKASSA_SECRET_KEY", "")


def _add_user(db, *, points: int = 0) -> int:
    phone = f"+79{uuid.uuid4().int % 10**9:09d}"
    with db.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "INSERT INTO users (phone, points_balance) VALUES (%s, %s) "
            "RETURNING id",
            (phone, points),
        )
        return cur.fetchone()["id"]


def _add_product(db, *, price: str = "100.00", stock: int = 5) -> int:
    with db.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "INSERT INTO products (name, category, sku, price, photo) "
            "VALUES (%s, %s, %s, %s, %s) RETURNING id",
            ("Ваза", "декор", f"SKU-{uuid.uuid4().hex[:12]}", price, "vase.png"),
        )
        product_id = cur.fetchone()["id"]
        cur.execute(
            "INSERT INTO product_variants "
            "(product_id, material, color, stock, price) "
            "VALUES (%s, %s, %s, %s, %s) RETURNING id",
            (product_id, "PLA", "White", stock, None),
        )
        return cur.fetchone()["id"]


def _put_in_cart(db, user_id: int, variant_id: int, qty: int) -> None:
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO cart_items (user_id, variant_id, qty) VALUES (%s, %s, %s)",
            (user_id, variant_id, qty),
        )


def _login(client: TestClient, user_id: int) -> str:
    """Записать подписанную сессию покупателя, вернуть CSRF-токен."""
    payload: dict = {"uid": user_id, "role": "buyer"}
    csrf = security.ensure_csrf(payload)
    client.cookies.set(security.SESSION_COOKIE_NAME, security.sign_payload(payload))
    return csrf


def _checkout_form(csrf: str, token: uuid.UUID | None = None) -> dict:
    return {
        "csrf_token": csrf,
        "checkout_token": str(token or uuid.uuid4()),
        "recipient_name": "Иван Петров",
        "address": "Рига, ул. Бривибас 1",
        "points_to_spend": "0",
    }


def _only_order(db, user_id: int) -> dict:
    with db.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT id, total, checkout_token FROM orders WHERE user_id = %s",
            (user_id,),
        )
        rows = cur.fetchall()
    assert len(rows) == 1, f"ожидался один заказ, найдено {len(rows)}"
    return rows[0]


def _payment_row(db, order_id: int) -> dict | None:
    with db.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT payment_id, status, amount, idempotency_key, paid_at "
            "FROM payments WHERE order_id = %s",
            (order_id,),
        )
        return cur.fetchone()


def _payment_count(db, order_id: int) -> int:
    with db.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT count(*) AS n FROM payments WHERE order_id = %s",
            (order_id,),
        )
        return cur.fetchone()["n"]


def _order_status(db, order_id: int) -> str:
    with db.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT status FROM orders WHERE id = %s", (order_id,))
        return cur.fetchone()["status"]


def _webhook(payment_id: str, *, value: str = "100.00") -> dict:
    return {
        "type": "notification",
        "event": "payment.succeeded",
        "object": {
            "id": payment_id,
            "status": "succeeded",
            "paid": True,
            "amount": {"value": value, "currency": "RUB"},
        },
    }


def _prepared_checkout(client, db):
    """Покупатель с одной позицией в корзине и уже открытая сессия."""
    user_id = _add_user(db)
    variant_id = _add_product(db, price="100.00", stock=5)
    _put_in_cart(db, user_id, variant_id, 1)
    csrf = _login(client, user_id)
    return user_id, csrf


# --- Чекаут -----------------------------------------------------------------


def test_checkout_without_payments_redirects_to_order(client, db) -> None:
    """PAYMENTS_ENABLED=false: прежний 303 на заказ, платежа нет."""
    user_id, csrf = _prepared_checkout(client, db)

    response = client.post(
        "/cart/checkout", data=_checkout_form(csrf), follow_redirects=False
    )

    assert response.status_code == 303
    order = _only_order(db, user_id)
    assert response.headers["location"] == f"/orders/{order['id']}"
    assert _payment_count(db, order["id"]) == 0


def test_checkout_with_payments_demo_redirects_to_order_and_stores_row(
    client, db, monkeypatch
) -> None:
    """Оплата включена, ключей нет: demo-платёж и 303 на страницу заказа."""
    _enable_payments(monkeypatch)
    user_id, csrf = _prepared_checkout(client, db)

    response = client.post(
        "/cart/checkout", data=_checkout_form(csrf), follow_redirects=False
    )

    assert response.status_code == 303
    order = _only_order(db, user_id)
    # Demo-режим не уводит на внешнюю страницу оплаты.
    assert response.headers["location"] == f"/orders/{order['id']}"

    row = _payment_row(db, order["id"])
    assert row is not None
    assert row["status"] == "demo"
    assert row["amount"] == Decimal("100.00")
    assert row["idempotency_key"] == str(order["checkout_token"])
    assert row["paid_at"] is None


def test_checkout_payment_failure_keeps_order(client, db, monkeypatch) -> None:
    """Сбой create_payment не откатывает заказ и честно сообщает об этом."""
    _enable_payments(monkeypatch)

    def boom(order, **kwargs):  # noqa: ANN001, ANN003 — подмена контракта
        raise ValueError("ЮKassa недоступна: тест")

    monkeypatch.setattr(payments, "create_payment", boom)
    user_id, csrf = _prepared_checkout(client, db)

    response = client.post(
        "/cart/checkout", data=_checkout_form(csrf), follow_redirects=False
    )

    # Заказ создан, поэтому вместо редиректа — корзина с сообщением.
    assert response.status_code == 200
    assert "оформлен" in response.text
    assert "платёж не создан" in response.text

    order = _only_order(db, user_id)
    assert _payment_count(db, order["id"]) == 0


# --- Вебхук -----------------------------------------------------------------


def test_webhook_secret_gate_and_confirms_order(client, db, monkeypatch) -> None:
    _enable_payments(monkeypatch)
    user_id, csrf = _prepared_checkout(client, db)
    client.post("/cart/checkout", data=_checkout_form(csrf), follow_redirects=False)
    order = _only_order(db, user_id)
    row = _payment_row(db, order["id"])
    assert row is not None

    payload = _webhook(row["payment_id"])

    # Секрет не задан — принимать уведомления нечем.
    response = client.post("/payments/webhook", json=payload)
    assert response.status_code == 503
    assert response.json()["ok"] is False

    monkeypatch.setattr(config, "PAYMENTS_WEBHOOK_SECRET", "hook-secret")

    # Неверный заголовок и его отсутствие — 400, заказ не меняется.
    response = client.post(
        "/payments/webhook",
        json=payload,
        headers={"X-Webhook-Secret": "wrong"},
    )
    assert response.status_code == 400
    assert response.json()["ok"] is False
    assert _order_status(db, order["id"]) == "new"

    response = client.post("/payments/webhook", json=payload)
    assert response.status_code == 400

    # Верный секрет — событие принято, платёж и заказ подтверждены.
    response = client.post(
        "/payments/webhook",
        json=payload,
        headers={"X-Webhook-Secret": "hook-secret"},
    )
    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert _order_status(db, order["id"]) == "accepted"
    assert _payment_row(db, order["id"])["status"] == "succeeded"


def test_webhook_rejects_non_json_body(client, db, monkeypatch) -> None:
    _enable_payments(monkeypatch)
    monkeypatch.setattr(config, "PAYMENTS_WEBHOOK_SECRET", "hook-secret")

    response = client.post(
        "/payments/webhook",
        content="<html>not json</html>",
        headers={
            "X-Webhook-Secret": "hook-secret",
            "Content-Type": "application/json",
        },
    )

    assert response.status_code == 400
    assert response.json()["ok"] is False


# --- Страница заказа --------------------------------------------------------


def test_order_page_shows_payment_status(client, db, monkeypatch) -> None:
    _enable_payments(monkeypatch)
    user_id, csrf = _prepared_checkout(client, db)
    client.post("/cart/checkout", data=_checkout_form(csrf), follow_redirects=False)
    order = _only_order(db, user_id)

    response = client.get(f"/orders/{order['id']}")

    assert response.status_code == 200
    assert "Оплата:" in response.text
    assert "Демонстрационный" in response.text
