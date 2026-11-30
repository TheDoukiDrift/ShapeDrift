"""Тесты CRUD каталога администратора на живом PostgreSQL.

Поднимается временный кластер (nix shell nixpkgs#postgresql_18) на порту
55446 в каталоге /tmp/opencode/pg-admincat, применяется database/schema.sql.
Если nix или initdb недоступны, весь модуль пропускается: без базы проверять
SQL, UNIQUE и FK RESTRICT бессмысленно.

Проверяется контракт backend/admin_catalog.py:
    * создание товара и варианта, частичное обновление;
    * дубли sku и сочетания материал+цвет → ValueError;
    * удаление товара с заказом скрывает его, без заказов — удаляет;
    * вариант, упомянутый в order_items, удалить нельзя (False);
    * список панели видит скрытые товары.

Кластер останавливается и каталог удаляется в фикстуре-обёртке, поэтому
тесты не оставляют после себя ни процессов, ни файлов.
"""

from __future__ import annotations

import shutil
import subprocess
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest
from psycopg.rows import dict_row

from backend import admin_catalog

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PG_ROOT = Path("/tmp/opencode/pg-admincat")
PG_DATA = PG_ROOT / "data"
PG_SOCKET = PG_ROOT / "socket"
PG_LOG_FILE = PG_ROOT / "server.log"
PG_PORT = 55446
PG_USER = "postgres"
PG_DB = "admincat_test"
NIX_PACKAGE = "nixpkgs#postgresql_18"


def _pg(*args: str) -> subprocess.CompletedProcess[str]:
    """Выполнить команду PostgreSQL из nix-окружения."""
    return subprocess.run(
        ["nix", "shell", NIX_PACKAGE, "-c", *args],
        capture_output=True,
        text=True,
        timeout=300,
        cwd=PROJECT_ROOT,
    )


@pytest.fixture(scope="session")
def dsn() -> str:
    """Поднять временный кластер, применить схему и вернуть DSN."""
    if shutil.which("nix") is None:
        pytest.skip("nix не найден — тесты PostgreSQL пропущены")

    shutil.rmtree(PG_ROOT, ignore_errors=True)
    PG_SOCKET.mkdir(parents=True)

    started = False
    try:
        initdb = _pg(
            "initdb",
            "-D",
            str(PG_DATA),
            "-U",
            PG_USER,
            "-A",
            "trust",
            "--encoding=UTF8",
            "--locale=C",
        )
        if initdb.returncode != 0:
            pytest.skip(f"initdb не удался: {initdb.stderr.strip()[-300:]}")

        start = _pg(
            "pg_ctl",
            "-D",
            str(PG_DATA),
            "-o",
            f"-p {PG_PORT} -k {PG_SOCKET} -c listen_addresses=127.0.0.1",
            "-l",
            str(PG_LOG_FILE),
            "-w",
            "start",
        )
        if start.returncode != 0:
            pytest.skip(f"pg_ctl start не удался: {start.stderr.strip()[-300:]}")
        started = True

        createdb = _pg(
            "createdb",
            "-h",
            "127.0.0.1",
            "-p",
            str(PG_PORT),
            "-U",
            PG_USER,
            PG_DB,
        )
        if createdb.returncode != 0:
            pytest.skip(f"createdb не удался: {createdb.stderr.strip()[-300:]}")

        url = f"postgresql://{PG_USER}@127.0.0.1:{PG_PORT}/{PG_DB}"
        schema = (PROJECT_ROOT / "database" / "schema.sql").read_text(
            encoding="utf-8"
        )
        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute(schema)

        yield url
    finally:
        if started:
            _pg("pg_ctl", "-D", str(PG_DATA), "-m", "fast", "stop", "-w")
        shutil.rmtree(PG_ROOT, ignore_errors=True)


@pytest.fixture()
def conn(dsn: str):
    """Соединение на один тест; в конце откат, чтобы база осталась чистой."""
    connection = psycopg.connect(dsn, row_factory=dict_row)
    try:
        yield connection
    finally:
        connection.rollback()
        connection.close()


def _product_data(sku: str = "VASE-001", **overrides) -> dict:
    data = {
        "name": "Ваза Drift",
        "name_en": "Drift vase",
        "description": "Матовая ваза",
        "description_en": "Matte vase",
        "category": "ваза",
        "brand": "ShapeDrift",
        "sku": sku,
        "price": Decimal("1200.00"),
        "photo": "drift.webp",
        "is_published": True,
    }
    data.update(overrides)
    return data


def _add_order_item(conn, variant_id: int) -> None:
    """Создать покупателя, заказ и позицию, ссылающуюся на вариант."""
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO users (phone) VALUES ('+79990000001') RETURNING id"
        )
        user_id = cur.fetchone()["id"]
        cur.execute(
            """
            INSERT INTO orders (user_id, recipient_name, address, total, checkout_token)
            VALUES (%s, 'Иван', 'Рига', 1200, gen_random_uuid())
            RETURNING id
            """,
            (user_id,),
        )
        order_id = cur.fetchone()["id"]
        cur.execute(
            """
            INSERT INTO order_items
                (order_id, variant_id, product_name, variant_label, price, qty)
            VALUES (%s, %s, 'Ваза Drift', 'PLA / белый', 1200, 1)
            """,
            (order_id, variant_id),
        )


def test_create_product_and_list_includes_hidden(conn) -> None:
    product_id = admin_catalog.create_product(conn, _product_data())
    hidden_id = admin_catalog.create_product(
        conn, _product_data(sku="VASE-002", is_published=False)
    )

    rows = admin_catalog.list_admin_products(conn)
    by_id = {row["id"]: row for row in rows}

    assert by_id[product_id]["sku"] == "VASE-001"
    assert by_id[product_id]["is_published"] is True
    assert by_id[hidden_id]["is_published"] is False


def test_duplicate_sku_raises_value_error(conn) -> None:
    admin_catalog.create_product(conn, _product_data())

    with pytest.raises(ValueError, match="SKU"):
        admin_catalog.create_product(conn, _product_data(name="Другая ваза"))


def test_update_product_is_partial(conn) -> None:
    product_id = admin_catalog.create_product(conn, _product_data())

    assert admin_catalog.update_product(conn, product_id, {"name": "Новая ваза"})

    row = conn.execute(
        "SELECT name, price FROM products WHERE id = %s", (product_id,)
    ).fetchone()
    assert row["name"] == "Новая ваза"
    assert row["price"] == Decimal("1200.00")


def test_update_product_unknown_id_returns_false(conn) -> None:
    assert admin_catalog.update_product(conn, 999_999, {"name": "Нет"}) is False


def test_add_and_update_variant(conn) -> None:
    product_id = admin_catalog.create_product(conn, _product_data())

    variant_id = admin_catalog.add_variant(
        conn, product_id, "PLA", "белый", 5, Decimal("1500.00")
    )
    assert admin_catalog.update_variant(conn, variant_id, {"stock": 7, "price": None})

    row = conn.execute(
        "SELECT stock, price FROM product_variants WHERE id = %s", (variant_id,)
    ).fetchone()
    assert row["stock"] == 7
    assert row["price"] is None  # NULL — базовая цена товара


def test_duplicate_variant_combo_raises_value_error(conn) -> None:
    product_id = admin_catalog.create_product(conn, _product_data())
    admin_catalog.add_variant(conn, product_id, "PLA", "белый", 1)

    with pytest.raises(ValueError, match="материалом и цветом"):
        admin_catalog.add_variant(conn, product_id, "PLA", "белый", 3)


def test_delete_product_without_orders_removes_it(conn) -> None:
    product_id = admin_catalog.create_product(conn, _product_data())
    admin_catalog.add_variant(conn, product_id, "PLA", "белый", 1)

    assert admin_catalog.delete_product(conn, product_id) is True

    row = conn.execute(
        "SELECT 1 FROM products WHERE id = %s", (product_id,)
    ).fetchone()
    assert row is None


def test_delete_product_with_order_hides_it(conn) -> None:
    product_id = admin_catalog.create_product(conn, _product_data())
    variant_id = admin_catalog.add_variant(conn, product_id, "PLA", "белый", 1)
    _add_order_item(conn, variant_id)

    assert admin_catalog.delete_product(conn, product_id) is True

    row = conn.execute(
        "SELECT is_published FROM products WHERE id = %s", (product_id,)
    ).fetchone()
    assert row is not None
    assert row["is_published"] is False


def test_delete_variant_referenced_by_order_returns_false(conn) -> None:
    product_id = admin_catalog.create_product(conn, _product_data())
    variant_id = admin_catalog.add_variant(conn, product_id, "PLA", "белый", 1)
    _add_order_item(conn, variant_id)

    assert admin_catalog.delete_variant(conn, variant_id) is False

    row = conn.execute(
        "SELECT 1 FROM product_variants WHERE id = %s", (variant_id,)
    ).fetchone()
    assert row is not None


def test_delete_unused_variant_removes_it(conn) -> None:
    product_id = admin_catalog.create_product(conn, _product_data())
    variant_id = admin_catalog.add_variant(conn, product_id, "PETG", "чёрный", 2)

    assert admin_catalog.delete_variant(conn, variant_id) is True
    assert admin_catalog.delete_variant(conn, variant_id) is False
