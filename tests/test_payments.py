"""Тесты тестовой оплаты ЮKassa (backend.payments).

Две части:

    * без базы — demo-режим (сеть не трогается) и запрос к API через
      httpx.MockTransport: адрес, Basic-авторизация, Idempotence-Key из
      checkout_token, тело запроса и разбор ответа; ошибка API → ValueError;
    * на живом PostgreSQL — вебхук payment.succeeded/canceled, идемпотентный
      повтор, запрет подтверждения по несовпавшей сумме и get_payment_status.

Набор поднимает временный кластер PostgreSQL 18 (nix shell
nixpkgs#postgresql_18) на порту 55448 в /tmp/opencode/pg-pay, применяет
database/schema.sql и database/payments_schema.sql. Если PostgreSQL 18 или
nix недоступны, тесты базы пропускаются: без неё проверять SQL и переходы
статусов бессмысленно. Кластер останавливается и каталог удаляется в teardown.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import socket
import subprocess
import uuid
from decimal import Decimal
from pathlib import Path

import httpx
import psycopg
import pytest
from psycopg.rows import dict_row

from backend import config
from backend import payments

PROJECT_ROOT = Path(__file__).resolve().parents[1]
PG_ROOT = Path("/tmp/opencode/pg-pay")
PG_DATA = PG_ROOT / "data"
PG_SOCKET = PG_ROOT / "socket"
PG_LOG_FILE = PG_ROOT / "server.log"
PREFERRED_PORT = int(os.environ.get("PAYMENTS_PG_PORT", "55448"))
PG_USER = "postgres"
PG_DB = "payments_test"
NIX_PACKAGE = "nixpkgs#postgresql_18"


# --- Вспомогательные данные -------------------------------------------------


def _order(
    *,
    order_id: int = 7,
    total: str = "400.00",
    token: uuid.UUID | None = None,
) -> dict:
    """Словарь заказа в том виде, в каком его отдаёт backend.shop."""
    return {
        "id": order_id,
        "total": Decimal(total),
        "checkout_token": token or uuid.uuid4(),
    }


def _enable(monkeypatch, *, shop_id: str = "shop-42", secret: str = "secret-key") -> None:
    monkeypatch.setattr(config, "PAYMENTS_ENABLED", True)
    monkeypatch.setattr(config, "YOOKASSA_SHOP_ID", shop_id)
    monkeypatch.setattr(config, "YOOKASSA_SECRET_KEY", secret)


def _disable(monkeypatch) -> None:
    monkeypatch.setattr(config, "PAYMENTS_ENABLED", False)
    monkeypatch.setattr(config, "YOOKASSA_SHOP_ID", "")
    monkeypatch.setattr(config, "YOOKASSA_SECRET_KEY", "")


# --- create_payment: demo-режим и запрос к API ------------------------------


def test_demo_mode_does_not_touch_network(monkeypatch) -> None:
    _disable(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("в demo-режиме сеть не используется")

    monkeypatch.setattr(payments, "TRANSPORT", httpx.MockTransport(handler))

    token = uuid.uuid4()
    result = payments.create_payment(_order(token=token))

    assert result == {
        "status": "demo",
        "payment_id": f"demo-{token}",
        "confirmation_url": None,
    }


def test_demo_mode_when_flag_on_but_keys_missing(monkeypatch) -> None:
    _enable(monkeypatch, shop_id="", secret="")

    result = payments.create_payment(_order())

    assert result["status"] == "demo"
    assert result["confirmation_url"] is None


def test_create_payment_sends_signed_idempotent_request(monkeypatch) -> None:
    _enable(monkeypatch)
    token = uuid.uuid4()
    captured: dict[str, httpx.Request] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["request"] = request
        return httpx.Response(
            200,
            json={
                "id": "2d1c0f60-000f-5000-8000-1a2b3c4d5e6f",
                "status": "pending",
                "paid": False,
                "confirmation": {
                    "type": "redirect",
                    "confirmation_url": "https://yoomoney.ru/checkout/payments/v2/contract?orderId=1",
                },
            },
        )

    monkeypatch.setattr(payments, "TRANSPORT", httpx.MockTransport(handler))

    result = payments.create_payment(
        _order(total="1234.5", token=token), description="Оплата заказа №7"
    )

    request = captured["request"]
    assert request.method == "POST"
    assert str(request.url) == "https://api.yookassa.ru/v3/payments"

    expected_auth = "Basic " + base64.b64encode(b"shop-42:secret-key").decode()
    assert request.headers["Authorization"] == expected_auth
    # Ключ идемпотентности — checkout_token заказа, а не случайное значение.
    assert request.headers["Idempotence-Key"] == str(token)

    body = json.loads(request.content)
    assert body["amount"] == {"value": "1234.50", "currency": "RUB"}
    assert body["capture"] is True
    assert body["confirmation"]["type"] == "redirect"
    assert body["confirmation"]["return_url"].endswith("/orders/7")
    assert body["description"] == "Оплата заказа №7"

    assert result == {
        "status": "pending",
        "payment_id": "2d1c0f60-000f-5000-8000-1a2b3c4d5e6f",
        "confirmation_url": (
            "https://yoomoney.ru/checkout/payments/v2/contract?orderId=1"
        ),
    }


def test_api_error_becomes_value_error_without_secret(monkeypatch) -> None:
    _enable(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "type": "error",
                "code": "invalid_request",
                "description": "Invalid amount value",
            },
        )

    monkeypatch.setattr(payments, "TRANSPORT", httpx.MockTransport(handler))

    with pytest.raises(ValueError, match="Invalid amount value") as info:
        payments.create_payment(_order())

    assert "secret-key" not in str(info.value)


def test_network_error_becomes_value_error(monkeypatch) -> None:
    _enable(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    monkeypatch.setattr(payments, "TRANSPORT", httpx.MockTransport(handler))

    with pytest.raises(ValueError, match="ЮKassa недоступна"):
        payments.create_payment(_order())


def test_non_json_response_becomes_value_error(monkeypatch) -> None:
    _enable(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>oops</html>")

    monkeypatch.setattr(payments, "TRANSPORT", httpx.MockTransport(handler))

    with pytest.raises(ValueError, match="не является JSON"):
        payments.create_payment(_order())


# --- Временный кластер PostgreSQL -------------------------------------------


def _postgres_bindir() -> Path | None:
    """Каталог bin с initdb версии 18 (nix) или initdb из PATH."""
    override = os.environ.get("PAYMENTS_PG_BINDIR")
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
def conn(dsn: str):
    """Соединение на тест; в конце откат, чтобы база осталась чистой."""
    connection = psycopg.connect(dsn, row_factory=dict_row)
    connection.execute("SELECT 1")
    try:
        yield connection
    finally:
        connection.rollback()
        connection.close()


# --- Помощники для базы -----------------------------------------------------


def _add_order(conn, *, total: str = "400.00") -> dict:
    """Вставить покупателя и заказ, вернуть id заказа и его сумму."""
    phone = f"+79{uuid.uuid4().int % 10**9:09d}"
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "INSERT INTO users (phone) VALUES (%s) RETURNING id", (phone,)
        )
        user_id = cur.fetchone()["id"]
        cur.execute(
            "INSERT INTO orders "
            "(user_id, recipient_name, address, total, checkout_token) "
            "VALUES (%s, %s, %s, %s, %s) RETURNING id, total",
            (user_id, "Иван Петров", "Рига, ул. Бривибас 1", total, uuid.uuid4()),
        )
        row = cur.fetchone()
    return {"id": row["id"], "total": row["total"]}


def _add_payment(
    conn,
    order: dict,
    *,
    payment_id: str,
    status: str = "pending",
    amount: str | None = None,
) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO payments "
            "(order_id, payment_id, status, amount, idempotency_key) "
            "VALUES (%s, %s, %s, %s, %s)",
            (
                order["id"],
                payment_id,
                status,
                amount if amount is not None else order["total"],
                uuid.uuid4(),
            ),
        )


def _webhook(event: str, payment_id: str, *, value: str = "400.00") -> dict:
    return {
        "type": "notification",
        "event": event,
        "object": {
            "id": payment_id,
            "status": "succeeded" if event.endswith("succeeded") else "canceled",
            "paid": event.endswith("succeeded"),
            "amount": {"value": value, "currency": "RUB"},
        },
    }


def _payment_row(conn, order_id: int) -> dict | None:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT status, paid_at FROM payments WHERE order_id = %s",
            (order_id,),
        )
        return cur.fetchone()


def _order_status(conn, order_id: int) -> str:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT status FROM orders WHERE id = %s", (order_id,))
        return cur.fetchone()["status"]


# --- Вебхук и статус платежа ------------------------------------------------


def test_webhook_succeeded_confirms_payment_and_order(conn) -> None:
    order = _add_order(conn)
    _add_payment(conn, order, payment_id="pay-succeeded")

    assert payments.handle_webhook(
        _webhook("payment.succeeded", "pay-succeeded"), conn
    ) is True

    row = _payment_row(conn, order["id"])
    assert row["status"] == "succeeded"
    assert row["paid_at"] is not None
    assert _order_status(conn, order["id"]) == "accepted"


def test_repeated_webhook_is_idempotent(conn) -> None:
    order = _add_order(conn)
    _add_payment(conn, order, payment_id="pay-repeat")

    assert payments.handle_webhook(
        _webhook("payment.succeeded", "pay-repeat"), conn
    ) is True
    first_paid_at = _payment_row(conn, order["id"])["paid_at"]

    # Повторное уведомление не меняет ни платёж, ни заказ, ни время оплаты.
    assert payments.handle_webhook(
        _webhook("payment.succeeded", "pay-repeat"), conn
    ) is True

    row = _payment_row(conn, order["id"])
    assert row["status"] == "succeeded"
    assert row["paid_at"] == first_paid_at
    assert _order_status(conn, order["id"]) == "accepted"


def test_canceled_webhook_does_not_accept_order(conn) -> None:
    order = _add_order(conn)
    _add_payment(conn, order, payment_id="pay-canceled")

    assert payments.handle_webhook(
        _webhook("payment.canceled", "pay-canceled"), conn
    ) is True

    row = _payment_row(conn, order["id"])
    assert row["status"] == "canceled"
    assert row["paid_at"] is None
    assert _order_status(conn, order["id"]) == "new"


def test_unknown_payment_returns_false_and_changes_nothing(conn) -> None:
    order = _add_order(conn)
    _add_payment(conn, order, payment_id="pay-known")

    assert payments.handle_webhook(
        _webhook("payment.succeeded", "pay-unknown"), conn
    ) is False

    assert _payment_row(conn, order["id"])["status"] == "pending"
    assert _order_status(conn, order["id"]) == "new"


def test_unknown_event_returns_false(conn) -> None:
    order = _add_order(conn)
    _add_payment(conn, order, payment_id="pay-event")

    payload = _webhook("payment.succeeded", "pay-event")
    payload["event"] = "payment.waiting_for_capture"

    assert payments.handle_webhook(payload, conn) is False
    assert _payment_row(conn, order["id"])["status"] == "pending"
    assert _order_status(conn, order["id"]) == "new"


def test_amount_mismatch_is_not_accepted(conn) -> None:
    order = _add_order(conn, total="400.00")
    _add_payment(conn, order, payment_id="pay-amount")

    assert payments.handle_webhook(
        _webhook("payment.succeeded", "pay-amount", value="1.00"), conn
    ) is False

    assert _payment_row(conn, order["id"])["status"] == "pending"
    assert _order_status(conn, order["id"]) == "new"


def test_get_payment_status(conn) -> None:
    order = _add_order(conn)

    assert payments.get_payment_status(conn, order["id"]) is None

    _add_payment(conn, order, payment_id="pay-status")
    row = payments.get_payment_status(conn, order["id"])

    assert row is not None
    assert row["payment_id"] == "pay-status"
    assert row["status"] == "pending"
    assert row["amount"] == Decimal("400.00")
