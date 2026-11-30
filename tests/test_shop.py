"""Тесты оформления заказов, статусов и баллов на живом PostgreSQL.

Набор поднимает временный кластер PostgreSQL 18 (nix shell
nixpkgs#postgresql_18) на порту 55445 в /tmp/opencode/pg-shop, применяет
database/schema.sql и проверяет контракт backend/shop.py:

    * полный чекаут: снимки позиций, списание остатка, баллы, очистка корзины;
    * блокировка FOR UPDATE: два покупателя и последний вариант;
    * ограничение списания баллов (30 % суммы и баланс) без частичных
      изменений при ошибке;
    * идемпотентность повторного checkout_token;
    * начисление 5 % только при completed и с округлением вниз;
    * отмена покупателем и администратором с однократным возвратом;
    * CHECK/UNIQUE в points_ledger.

Если PostgreSQL 18 или nix недоступны, набор пропускается: без базы
проверять транзакции и блокировки бессмысленно. Кластер останавливается и
каталог удаляется в teardown фикстуры.
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import threading
import time
import uuid
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest
from psycopg import pq
from psycopg.rows import dict_row

from backend import shop

PROJECT_ROOT = Path(__file__).resolve().parents[1]
PG_ROOT = Path("/tmp/opencode/pg-shop")
PG_DATA = PG_ROOT / "data"
PG_SOCKET = PG_ROOT / "socket"
PG_LOG_FILE = PG_ROOT / "server.log"
PREFERRED_PORT = int(os.environ.get("SHOP_PG_PORT", "55445"))
PG_USER = "postgres"
PG_DB = "shop_test"
NIX_PACKAGE = "nixpkgs#postgresql_18"


# --- Временный кластер ------------------------------------------------------


def _postgres_bindir() -> Path | None:
    """Каталог bin с initdb версии 18 (nix) или initdb из PATH."""
    override = os.environ.get("SHOP_PG_BINDIR")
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
    """Поднять временный кластер, применить схему и вернуть DSN."""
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
                "createdb не удался: "
                + " ".join(createdb.stderr.split())[:400]
            )

        url = f"postgresql://{PG_USER}@127.0.0.1:{port}/{PG_DB}"
        schema = (PROJECT_ROOT / "database" / "schema.sql").read_text(
            encoding="utf-8"
        )
        try:
            with psycopg.connect(url, autocommit=True, connect_timeout=5) as conn:
                conn.execute(schema)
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
    """Соединение на тест.

    Транзакция открывается заранее, поэтому checkout/cancel внутри неё идут
    через SAVEPOINT, а rollback в конце стирает все изменения теста — база
    остаётся чистой без TRUNCATE.
    """
    connection = psycopg.connect(dsn, row_factory=dict_row)
    connection.execute("SELECT 1")
    try:
        yield connection
    finally:
        connection.rollback()
        connection.close()


# --- Помощники --------------------------------------------------------------


def _add_user(conn, points: int = 0) -> int:
    phone = f"+79{uuid.uuid4().int % 10**9:09d}"
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "INSERT INTO users (phone, points_balance) VALUES (%s, %s) "
            "RETURNING id",
            (phone, points),
        )
        return cur.fetchone()["id"]


def _add_product(
    conn,
    *,
    price: str = "100.00",
    stock: int = 10,
    variant_price: str | None = None,
    name: str = "Ваза",
    photo: str | None = "vase.png",
    material: str = "PLA",
    color: str = "White",
) -> tuple[int, int]:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "INSERT INTO products (name, category, sku, price, photo) "
            "VALUES (%s, %s, %s, %s, %s) RETURNING id",
            (name, "декор", f"SKU-{uuid.uuid4().hex[:12]}", price, photo),
        )
        product_id = cur.fetchone()["id"]
        cur.execute(
            "INSERT INTO product_variants "
            "(product_id, material, color, stock, price) "
            "VALUES (%s, %s, %s, %s, %s) RETURNING id",
            (product_id, material, color, stock, variant_price),
        )
        variant_id = cur.fetchone()["id"]
    return product_id, variant_id


def _put_in_cart(conn, user_id: int, variant_id: int, qty: int) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO cart_items (user_id, variant_id, qty) "
            "VALUES (%s, %s, %s)",
            (user_id, variant_id, qty),
        )


def _stock(conn, variant_id: int) -> int:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT stock FROM product_variants WHERE id = %s", (variant_id,)
        )
        return cur.fetchone()["stock"]


def _balance(conn, user_id: int) -> int:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT points_balance FROM users WHERE id = %s", (user_id,)
        )
        return cur.fetchone()["points_balance"]


def _order_count(conn, user_id: int) -> int:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT count(*) AS n FROM orders WHERE user_id = %s", (user_id,)
        )
        return cur.fetchone()["n"]


def _cart_count(conn, user_id: int) -> int:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT count(*) AS n FROM cart_items WHERE user_id = %s",
            (user_id,),
        )
        return cur.fetchone()["n"]


def _ledger(conn, order_id: int) -> list[dict]:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT kind, amount FROM points_ledger WHERE order_id = %s "
            "ORDER BY id",
            (order_id,),
        )
        return [dict(row) for row in cur.fetchall()]


def _status(conn, order_id: int) -> str:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT status FROM orders WHERE id = %s", (order_id,))
        return cur.fetchone()["status"]


# --- Полный чекаут ----------------------------------------------------------


def test_checkout_creates_order_snapshot_stock_points_and_clears_cart(conn) -> None:
    user_id = _add_user(conn, points=500)
    product_id, variant_id = _add_product(
        conn, price="200.00", stock=5, photo="vase.png"
    )
    _put_in_cart(conn, user_id, variant_id, 2)

    order = shop.checkout(
        conn, user_id, "Иван Петров", "Рига, ул. Бривибас 1", points_to_spend=100
    )

    # 200 × 2 = 400; списано 100; начислено floor(5 % от 300) = 15.
    assert order["status"] == "new"
    assert order["total"] == Decimal("400.00")
    assert order["points_spent"] == 100
    assert order["points_earned"] == 15
    assert order["recipient_name"] == "Иван Петров"
    assert order["address"] == "Рига, ул. Бривибас 1"
    assert order["checkout_token"]

    assert len(order["items"]) == 1
    item = order["items"][0]
    assert item["variant_id"] == variant_id
    assert item["product_name"] == "Ваза"
    assert item["variant_label"] == "PLA / White"
    assert item["photo"] == "vase.png"
    assert item["price"] == Decimal("200.00")
    assert item["qty"] == 2

    assert _stock(conn, variant_id) == 3
    assert _balance(conn, user_id) == 400
    assert _cart_count(conn, user_id) == 0
    assert _ledger(conn, order["id"]) == [{"kind": "spend", "amount": -100}]

    # Позиции читаются и отдельной функцией, и через заказы покупателя.
    assert shop.order_positions(conn, order["id"]) == order["items"]
    assert [o["id"] for o in shop.get_user_orders(conn, user_id)] == [order["id"]]
    assert shop.get_order(conn, order["id"], user_id)["id"] == order["id"]


def test_checkout_uses_variant_price_override(conn) -> None:
    user_id = _add_user(conn)
    _product_id, variant_id = _add_product(
        conn, price="300.00", variant_price="250.00", stock=10
    )
    _put_in_cart(conn, user_id, variant_id, 2)

    order = shop.checkout(conn, user_id, "Получатель", "Адрес")

    assert order["total"] == Decimal("500.00")
    assert order["points_spent"] == 0
    assert order["points_earned"] == 25  # floor(5 % от 500)
    assert order["items"][0]["price"] == Decimal("250.00")


def test_checkout_empty_cart_raises(conn) -> None:
    user_id = _add_user(conn)

    with pytest.raises(ValueError, match="Корзина пуста"):
        shop.checkout(conn, user_id, "Получатель", "Адрес")

    assert _order_count(conn, user_id) == 0


def test_checkout_rejects_blank_recipient_and_address(conn) -> None:
    user_id = _add_user(conn)
    _product_id, variant_id = _add_product(conn)
    _put_in_cart(conn, user_id, variant_id, 1)

    with pytest.raises(ValueError):
        shop.checkout(conn, user_id, "   ", "Адрес")
    with pytest.raises(ValueError):
        shop.checkout(conn, user_id, "Получатель", "")

    assert _order_count(conn, user_id) == 0
    assert _cart_count(conn, user_id) == 1


def test_checkout_shortage_changes_nothing(conn) -> None:
    user_id = _add_user(conn)
    _product_id, variant_id = _add_product(conn, stock=2)
    _put_in_cart(conn, user_id, variant_id, 3)

    with pytest.raises(ValueError, match="Недостаточно остатка"):
        shop.checkout(conn, user_id, "Получатель", "Адрес")

    assert _order_count(conn, user_id) == 0
    assert _stock(conn, variant_id) == 2
    assert _cart_count(conn, user_id) == 1


def test_two_buyers_last_variant_second_checkout_fails(conn) -> None:
    first = _add_user(conn)
    second = _add_user(conn)
    _product_id, variant_id = _add_product(conn, stock=1)
    _put_in_cart(conn, first, variant_id, 1)
    _put_in_cart(conn, second, variant_id, 1)

    shop.checkout(conn, first, "Первый", "Адрес")

    with pytest.raises(ValueError, match="Недостаточно остатка"):
        shop.checkout(conn, second, "Второй", "Адрес")

    assert _order_count(conn, first) == 1
    assert _order_count(conn, second) == 0
    assert _stock(conn, variant_id) == 0
    # Корзина второго не тронута — заказ не состоялся.
    assert _cart_count(conn, second) == 1


def test_for_update_blocks_second_checkout_until_first_commits(dsn: str) -> None:
    """FOR UPDATE держит строку варианта до коммита первого заказа.

    Первое соединение оформляет заказ внутри уже открытой транзакции (значит,
    checkout работает через SAVEPOINT и не фиксирует её сам). Второй покупатель
    в отдельном потоке обязан ждать на SELECT ... FOR UPDATE, а после коммита
    увидеть уменьшенный остаток и получить ValueError.
    """
    conn1 = psycopg.connect(dsn, row_factory=dict_row)
    try:
        first = _add_user(conn1)
        second = _add_user(conn1)
        _product_id, variant_id = _add_product(conn1, stock=1)
        _put_in_cart(conn1, first, variant_id, 1)
        _put_in_cart(conn1, second, variant_id, 1)
        conn1.commit()

        # Начать транзакцию, чтобы checkout взял SAVEPOINT и не закоммитил.
        conn1.execute("SELECT 1")
        order = shop.checkout(conn1, first, "Первый", "Адрес")
        assert order["id"]
        assert conn1.info.transaction_status == pq.TransactionStatus.INTRANS

        outcome: dict = {}
        connected = threading.Event()

        def second_checkout() -> None:
            worker = psycopg.connect(dsn, row_factory=dict_row)
            try:
                connected.set()
                shop.checkout(worker, second, "Второй", "Адрес")
                outcome["ok"] = True
            except Exception as exc:  # noqa: BLE001 — результат проверяется ниже
                outcome["error"] = exc
            finally:
                worker.rollback()
                worker.close()

        thread = threading.Thread(target=second_checkout)
        thread.start()
        try:
            assert connected.wait(timeout=5), "второе соединение не открылось"
            time.sleep(0.6)
            # Пока первый заказ не зафиксирован, второй висит на блокировке.
            assert thread.is_alive(), "второй checkout не заблокировался на FOR UPDATE"
        finally:
            conn1.commit()
        thread.join(timeout=10)
        assert not thread.is_alive(), "второй checkout не дождался коммита"

        assert "ok" not in outcome
        assert isinstance(outcome.get("error"), ValueError)

        assert _stock(conn1, variant_id) == 0
        assert _order_count(conn1, first) == 1
        assert _order_count(conn1, second) == 0
    finally:
        conn1.close()


# --- Баллы при оформлении ---------------------------------------------------


def test_points_over_thirty_percent_raises_and_changes_nothing(conn) -> None:
    user_id = _add_user(conn, points=1000)
    _product_id, variant_id = _add_product(conn, price="100.00", stock=5)
    _put_in_cart(conn, user_id, variant_id, 1)

    # 30 % от 100 — это 30, списать 31 нельзя.
    with pytest.raises(ValueError):
        shop.checkout(conn, user_id, "Получатель", "Адрес", points_to_spend=31)

    assert _order_count(conn, user_id) == 0
    assert _balance(conn, user_id) == 1000
    assert _stock(conn, variant_id) == 5
    assert _cart_count(conn, user_id) == 1

    # Ровно 30 — граница, проходит.
    order = shop.checkout(
        conn, user_id, "Получатель", "Адрес", points_to_spend=30
    )
    assert order["points_spent"] == 30
    assert _balance(conn, user_id) == 970


def test_points_over_balance_raises(conn) -> None:
    user_id = _add_user(conn, points=50)
    _product_id, variant_id = _add_product(conn, price="1000.00", stock=5)
    _put_in_cart(conn, user_id, variant_id, 1)

    # 30 % от 1000 = 300, но на балансе только 50.
    with pytest.raises(ValueError):
        shop.checkout(conn, user_id, "Получатель", "Адрес", points_to_spend=51)

    assert _order_count(conn, user_id) == 0
    assert _balance(conn, user_id) == 50
    assert _cart_count(conn, user_id) == 1


def test_negative_points_raises(conn) -> None:
    user_id = _add_user(conn)
    _product_id, variant_id = _add_product(conn)
    _put_in_cart(conn, user_id, variant_id, 1)

    with pytest.raises(ValueError):
        shop.checkout(conn, user_id, "Получатель", "Адрес", points_to_spend=-1)

    assert _order_count(conn, user_id) == 0


# --- Идемпотентность токена -------------------------------------------------


def test_repeated_checkout_token_returns_single_order(conn) -> None:
    user_id = _add_user(conn, points=1000)
    _product_id, variant_id = _add_product(conn, price="200.00", stock=5)
    _put_in_cart(conn, user_id, variant_id, 2)
    token = str(uuid.uuid4())

    first = shop.checkout(
        conn, user_id, "Получатель", "Адрес", points_to_spend=100, checkout_token=token
    )
    # Повторная отправка формы: корзина уже пуста, но заказ находится по токену.
    second = shop.checkout(
        conn, user_id, "Получатель", "Адрес", points_to_spend=100, checkout_token=token
    )

    assert second["id"] == first["id"]
    assert _order_count(conn, user_id) == 1
    assert _stock(conn, variant_id) == 3
    assert _balance(conn, user_id) == 900
    assert _ledger(conn, first["id"]) == [{"kind": "spend", "amount": -100}]


def test_concurrent_same_token_returns_single_order(dsn: str) -> None:
    """Два одновременных запроса с одним токеном дают ровно один заказ.

    Первый держит транзакцию открытой; второй ждёт на FOR UPDATE, а после
    коммита находит заказ по токену и возвращает его же (не «корзина пуста»).
    """
    conn1 = psycopg.connect(dsn, row_factory=dict_row)
    try:
        user_id = _add_user(conn1, points=1000)
        _product_id, variant_id = _add_product(conn1, price="200.00", stock=5)
        _put_in_cart(conn1, user_id, variant_id, 1)
        token = str(uuid.uuid4())
        conn1.commit()

        conn1.execute("SELECT 1")
        first = shop.checkout(
            conn1, user_id, "Получатель", "Адрес", checkout_token=token
        )

        outcome: dict = {}
        connected = threading.Event()

        def duplicate() -> None:
            worker = psycopg.connect(dsn, row_factory=dict_row)
            try:
                connected.set()
                outcome["order"] = shop.checkout(
                    worker, user_id, "Получатель", "Адрес", checkout_token=token
                )
            except Exception as exc:  # noqa: BLE001 — проверяется ниже
                outcome["error"] = exc
            finally:
                worker.rollback()
                worker.close()

        thread = threading.Thread(target=duplicate)
        thread.start()
        try:
            assert connected.wait(timeout=5)
            time.sleep(0.6)
            assert thread.is_alive(), "дубль не заблокировался на FOR UPDATE"
        finally:
            conn1.commit()
        thread.join(timeout=10)
        assert not thread.is_alive()

        assert "error" not in outcome
        assert outcome["order"]["id"] == first["id"]
        assert _order_count(conn1, user_id) == 1
        assert _stock(conn1, variant_id) == 4
    finally:
        conn1.close()


def test_checkout_token_of_another_buyer_is_rejected(conn) -> None:
    owner = _add_user(conn)
    stranger = _add_user(conn)
    _product_id, variant_id = _add_product(conn, stock=5)
    _put_in_cart(conn, owner, variant_id, 1)
    token = str(uuid.uuid4())

    shop.checkout(conn, owner, "Владелец", "Адрес", checkout_token=token)

    _put_in_cart(conn, stranger, variant_id, 1)
    with pytest.raises(ValueError, match="другим покупателем"):
        shop.checkout(conn, stranger, "Чужой", "Адрес", checkout_token=token)

    assert _order_count(conn, stranger) == 0
    assert _stock(conn, variant_id) == 4


def test_malformed_checkout_token_raises(conn) -> None:
    user_id = _add_user(conn)
    _product_id, variant_id = _add_product(conn)
    _put_in_cart(conn, user_id, variant_id, 1)

    with pytest.raises(ValueError, match="checkout_token"):
        shop.checkout(conn, user_id, "Получатель", "Адрес", checkout_token="not-a-uuid")

    assert _order_count(conn, user_id) == 0


# --- Начисление при completed ----------------------------------------------


def test_earn_only_on_completed_and_floors(conn) -> None:
    user_id = _add_user(conn)
    _product_id, variant_id = _add_product(conn, price="199.00", stock=5)
    _put_in_cart(conn, user_id, variant_id, 1)

    order = shop.checkout(conn, user_id, "Получатель", "Адрес")
    order_id = order["id"]

    # floor(5 % от 199) = floor(9.95) = 9, но пока заказ не выполнен — 0.
    assert order["points_earned"] == 9
    assert _balance(conn, user_id) == 0
    assert _ledger(conn, order_id) == []

    assert shop.admin_set_status(conn, order_id, "accepted") is True
    assert _balance(conn, user_id) == 0

    assert shop.admin_set_status(conn, order_id, "completed") is True
    assert _balance(conn, user_id) == 9
    assert _ledger(conn, order_id) == [{"kind": "earn", "amount": 9}]

    # Повторное completed невалидно — второго начисления нет.
    assert shop.admin_set_status(conn, order_id, "completed") is False
    assert _balance(conn, user_id) == 9
    assert len(_ledger(conn, order_id)) == 1


def test_admin_invalid_transitions(conn) -> None:
    user_id = _add_user(conn)
    _product_id, variant_id = _add_product(conn)
    _put_in_cart(conn, user_id, variant_id, 1)
    order_id = shop.checkout(conn, user_id, "Получатель", "Адрес")["id"]

    # new нельзя сразу завершить или вернуть в new.
    assert shop.admin_set_status(conn, order_id, "completed") is False
    assert shop.admin_set_status(conn, order_id, "new") is False
    assert shop.admin_set_status(conn, 999_999, "accepted") is False
    assert _status(conn, order_id) == "new"

    assert shop.admin_set_status(conn, order_id, "accepted") is True
    assert shop.admin_set_status(conn, order_id, "new") is False
    assert shop.admin_set_status(conn, order_id, "accepted") is False


# --- Отмена покупателем -----------------------------------------------------


def test_customer_cancel_new_refunds_once(conn) -> None:
    user_id = _add_user(conn, points=1000)
    stranger = _add_user(conn)
    _product_id, variant_id = _add_product(conn, price="200.00", stock=5)
    _put_in_cart(conn, user_id, variant_id, 2)

    order = shop.checkout(
        conn, user_id, "Получатель", "Адрес", points_to_spend=100
    )
    order_id = order["id"]
    assert _stock(conn, variant_id) == 3
    assert _balance(conn, user_id) == 900

    # Чужой покупатель отменить не может.
    assert shop.cancel_order(conn, order_id, stranger) is False
    assert _status(conn, order_id) == "new"
    assert _stock(conn, variant_id) == 3

    assert shop.cancel_order(conn, order_id, user_id) is True
    assert _status(conn, order_id) == "cancelled"
    assert _stock(conn, variant_id) == 5
    assert _balance(conn, user_id) == 1000
    assert _ledger(conn, order_id) == [
        {"kind": "spend", "amount": -100},
        {"kind": "refund", "amount": 100},
    ]

    # Повторная отмена — False, двойного возврата нет.
    assert shop.cancel_order(conn, order_id, user_id) is False
    assert _stock(conn, variant_id) == 5
    assert _balance(conn, user_id) == 1000
    assert len(_ledger(conn, order_id)) == 2


def test_customer_cannot_cancel_accepted_order(conn) -> None:
    user_id = _add_user(conn)
    _product_id, variant_id = _add_product(conn, stock=5)
    _put_in_cart(conn, user_id, variant_id, 1)
    order_id = shop.checkout(conn, user_id, "Получатель", "Адрес")["id"]
    shop.admin_set_status(conn, order_id, "accepted")

    assert shop.cancel_order(conn, order_id, user_id) is False
    assert _status(conn, order_id) == "accepted"
    assert _stock(conn, variant_id) == 4


# --- Отклонение и отмена администратором -----------------------------------


def test_admin_reject_refunds_once(conn) -> None:
    user_id = _add_user(conn, points=1000)
    _product_id, variant_id = _add_product(conn, price="200.00", stock=5)
    _put_in_cart(conn, user_id, variant_id, 2)
    order_id = shop.checkout(
        conn, user_id, "Получатель", "Адрес", points_to_spend=100
    )["id"]

    assert shop.admin_set_status(conn, order_id, "accepted") is True
    assert shop.admin_set_status(conn, order_id, "rejected") is True

    assert _status(conn, order_id) == "rejected"
    assert _stock(conn, variant_id) == 5
    assert _balance(conn, user_id) == 1000
    assert _ledger(conn, order_id) == [
        {"kind": "spend", "amount": -100},
        {"kind": "refund", "amount": 100},
    ]

    # Отклонённый заказ закрыт: ни повторный rejected, ни отмена не проходят.
    assert shop.admin_set_status(conn, order_id, "rejected") is False
    assert shop.cancel_order(conn, order_id, by_admin=True) is False
    assert _stock(conn, variant_id) == 5
    assert _balance(conn, user_id) == 1000
    assert len(_ledger(conn, order_id)) == 2


def test_admin_cancel_accepted_refunds(conn) -> None:
    user_id = _add_user(conn, points=500)
    _product_id, variant_id = _add_product(conn, price="100.00", stock=5)
    _put_in_cart(conn, user_id, variant_id, 1)
    order_id = shop.checkout(
        conn, user_id, "Получатель", "Адрес", points_to_spend=30
    )["id"]

    assert shop.admin_set_status(conn, order_id, "accepted") is True
    assert shop.cancel_order(conn, order_id, by_admin=True) is True

    assert _status(conn, order_id) == "cancelled"
    assert _stock(conn, variant_id) == 5
    assert _balance(conn, user_id) == 500
    assert _ledger(conn, order_id)[-1] == {"kind": "refund", "amount": 30}


# --- Ограничения ledger -----------------------------------------------------


def test_ledger_unique_and_check_constraints(conn) -> None:
    user_id = _add_user(conn, points=1000)
    _product_id, variant_id = _add_product(conn)
    _put_in_cart(conn, user_id, variant_id, 1)
    # Списываем баллы, чтобы в ledger уже была проводка spend.
    order_id = shop.checkout(
        conn, user_id, "Получатель", "Адрес", points_to_spend=10
    )["id"]

    # Вторая проводка того же вида запрещена UNIQUE (order_id, kind).
    with pytest.raises(psycopg.errors.UniqueViolation):
        with conn.transaction():
            conn.execute(
                "INSERT INTO points_ledger (order_id, kind, amount) "
                "VALUES (%s, 'spend', -1)",
                (order_id,),
            )

    # Начисление не может быть отрицательным, вид — только из списка.
    with pytest.raises(psycopg.errors.CheckViolation):
        with conn.transaction():
            conn.execute(
                "INSERT INTO points_ledger (order_id, kind, amount) "
                "VALUES (%s, 'earn', -1)",
                (order_id,),
            )
    with pytest.raises(psycopg.errors.CheckViolation):
        with conn.transaction():
            conn.execute(
                "INSERT INTO points_ledger (order_id, kind, amount) "
                "VALUES (%s, 'gift', 1)",
                (order_id,),
            )

    # После отката savepoint транзакция жива, заказ по-прежнему читается.
    assert _status(conn, order_id) == "new"


# --- Изоляция заказов -------------------------------------------------------


def test_orders_are_visible_only_to_their_owner(conn) -> None:
    first = _add_user(conn)
    second = _add_user(conn)
    _product_id, variant_id = _add_product(conn, stock=10)

    _put_in_cart(conn, first, variant_id, 1)
    first_order = shop.checkout(conn, first, "Первый", "Адрес")["id"]
    _put_in_cart(conn, second, variant_id, 1)
    second_order = shop.checkout(conn, second, "Второй", "Адрес")["id"]

    assert [o["id"] for o in shop.get_user_orders(conn, first)] == [first_order]
    assert [o["id"] for o in shop.get_user_orders(conn, second)] == [second_order]
    assert shop.get_order(conn, first_order, second) is None
    assert shop.get_order(conn, second_order, first) is None
    assert shop.get_order(conn, 999_999, first) is None
    assert len(shop.order_positions(conn, second_order)) == 1
