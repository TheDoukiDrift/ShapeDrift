"""Тесты opt-in демонстрационного наполнения (scripts/seed_demo.py).

Набор поднимает изолированный временный кластер PostgreSQL в уникальном
каталоге pytest ``tmp_path_factory`` и подключается только через Unix socket:
TCP выключен, фиксированных путей и общего порта нет, поэтому прогон не
конфликтует с другими тестами и не требует сетевых загрузок. Используются
установленные в системе ``initdb``/``pg_ctl``/``createdb``; если их нет,
модуль пропускается. Пользовательская база из .env не читается и не
изменяется: DSN собирается здесь же и передаётся явно.

Проверяется контракт seed_demo(conn, items=...):

    * добавляет три демо-изделия с вариантами «материал × цвет»;
    * photo указывает на относительный путь demo/<файл>.webp, без абсолютных
      локальных путей;
    * повторный запуск ничего не создаёт и не трогает остатки;
    * существующий товар с тем же SKU, чужие товары, их остатки и ранее
      созданные заказы не изменяются;
    * сбой в середине наполнения откатывает всё целиком (одна транзакция).

Кластер останавливается в teardown фикстуры, а временный каталог удаляет сам
pytest: фиксированные пути не создаются и не удаляются вручную.
"""

from __future__ import annotations

import shutil
import subprocess
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row

from scripts import seed_demo as seed

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PG_USER = "postgres"
PG_DB = "seeddemo_test"
# Порт нужен только как часть имени Unix-socket файла: TCP отключён, а каталог
# сокета уникален для каждого запуска pytest, поэтому конфликтов нет.
PG_PORT = "5432"
PG_UTILITIES = ("initdb", "pg_ctl", "createdb")


def _run(
    executable: str, *args: str, timeout: int = 120
) -> subprocess.CompletedProcess[str]:
    """Выполнить утилиту PostgreSQL с перехватом вывода."""
    return subprocess.run(
        [executable, *args],
        capture_output=True,
        text=True,
        timeout=timeout,
    )


@pytest.fixture(scope="session")
def dsn(tmp_path_factory) -> str:
    """Поднять кластер на Unix socket, применить схему и вернуть DSN."""
    binaries = {name: shutil.which(name) for name in PG_UTILITIES}
    missing = [name for name, path in binaries.items() if path is None]
    if missing:
        pytest.skip("не найдены утилиты PostgreSQL: " + ", ".join(missing))

    # В nix-профиле /run/current-system/sw/bin/* — симлинки в /nix/store, а
    # служебные файлы (postgres.bki, timezonesets) initdb ищет относительно
    # настоящего каталога бинарника. resolve() даёт рабочий путь без сети.
    resolved = {name: str(Path(path).resolve()) for name, path in binaries.items()}

    root = tmp_path_factory.mktemp("pg-seed-demo")
    data = root / "data"
    socket_dir = root / "socket"
    socket_dir.mkdir()
    log_file = root / "server.log"

    initdb = _run(
        resolved["initdb"],
        "-D",
        str(data),
        "-U",
        PG_USER,
        "-A",
        "trust",
        "--encoding=UTF8",
        "--locale=C",
    )
    if initdb.returncode != 0:
        pytest.skip(f"initdb не удался: {initdb.stderr.strip()[-300:]}")

    # Сервер слушает только Unix socket в уникальном каталоге pytest:
    # listen_addresses пустой, значит TCP не открывается вовсе.
    socket_literal = str(socket_dir).replace("'", "''")
    with (data / "postgresql.conf").open("a", encoding="utf-8") as conf:
        conf.write(
            "\nlisten_addresses = ''\n"
            f"unix_socket_directories = '{socket_literal}'\n"
            f"port = {PG_PORT}\n"
        )

    started = False
    try:
        start = _run(
            resolved["pg_ctl"],
            "-D",
            str(data),
            "-l",
            str(log_file),
            "-w",
            "start",
        )
        if start.returncode != 0:
            pytest.skip(f"pg_ctl start не удался: {start.stderr.strip()[-300:]}")
        started = True

        createdb = _run(
            resolved["createdb"],
            "-h",
            str(socket_dir),
            "-p",
            PG_PORT,
            "-U",
            PG_USER,
            PG_DB,
        )
        if createdb.returncode != 0:
            pytest.skip(f"createdb не удался: {createdb.stderr.strip()[-300:]}")

        url = make_conninfo(
            host=str(socket_dir),
            port=PG_PORT,
            user=PG_USER,
            dbname=PG_DB,
        )
        schema = (PROJECT_ROOT / "database" / "schema.sql").read_text(
            encoding="utf-8"
        )
        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute(schema)

        yield url
    finally:
        if started:
            _run(
                resolved["pg_ctl"],
                "-D",
                str(data),
                "-m",
                "fast",
                "stop",
                "-w",
            )


@pytest.fixture()
def conn(dsn: str):
    """Соединение, чьи изменения всегда откатываются в конце теста.

    Внешняя транзакция с force_rollback держит тест изолированным: внутренняя
    транзакция seed_demo становится SAVEPOINT, поэтому база кластера остаётся
    чистой для следующего теста.
    """
    connection = psycopg.connect(dsn, row_factory=dict_row)
    try:
        with connection.transaction(force_rollback=True):
            yield connection
    finally:
        connection.close()


def _products(conn) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM products ORDER BY id")
        return cur.fetchall()


def _variants(conn) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM product_variants ORDER BY id")
        return cur.fetchall()


def _demo_product(conn, sku: str) -> dict | None:
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM products WHERE sku = %s", (sku,))
        return cur.fetchone()


def test_seed_creates_three_products_with_variants(conn) -> None:
    result = seed.seed_demo(conn)

    products = _products(conn)
    assert {p["sku"] for p in products} == {
        "DEMO-PEN-POT",
        "DEMO-CABLE-ORGANIZER",
        "DEMO-HEADPHONE-STAND",
    }
    assert set(result["products_created"]) == {p["sku"] for p in products}
    assert result["products_skipped"] == []

    pen_pot = _demo_product(conn, "DEMO-PEN-POT")
    assert pen_pot["name"] == "Геометрический стакан для ручек"
    assert pen_pot["category"] == "Для стола"
    assert pen_pot["price"] == Decimal("690.00")
    assert pen_pot["is_published"] is True
    # Путь относительный и указывает в статический каталог demo/, а не
    # на абсолютный локальный файл.
    assert pen_pot["photo"] == "demo/pen-pot.webp"
    assert not Path(pen_pot["photo"]).is_absolute()

    assert _demo_product(conn, "DEMO-CABLE-ORGANIZER")["photo"] == (
        "demo/cable-organizer.webp"
    )
    assert _demo_product(conn, "DEMO-HEADPHONE-STAND")["photo"] == (
        "demo/headphone-stand.webp"
    )

    variants = _variants(conn)
    assert len(variants) == sum(len(item.variants) for item in seed.DEMO_PRODUCTS)
    assert result["variants_created"] == len(variants)
    assert all(variant["stock"] > 0 for variant in variants)


def test_second_run_changes_nothing(conn) -> None:
    first = seed.seed_demo(conn)
    products_before = _products(conn)
    variants_before = _variants(conn)

    second = seed.seed_demo(conn)

    assert second["products_created"] == []
    assert second["variants_created"] == 0
    assert second["products_skipped"] == first["products_created"]
    assert _products(conn) == products_before
    assert _variants(conn) == variants_before


def test_existing_sku_and_foreign_records_are_untouched(conn) -> None:
    # «Чужой» товар с тем же SKU: наполнение не должно его переписать.
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO products (name, category, sku, price, photo)
            VALUES ('Мой стакан', 'Декор', 'DEMO-PEN-POT', 1500, 'mine.webp')
            RETURNING id
            """
        )
        existing_id = cur.fetchone()["id"]
        cur.execute(
            """
            INSERT INTO product_variants (product_id, material, color, stock, price)
            VALUES (%s, 'PLA', 'красный', 42, 1700)
            RETURNING id
            """,
            (existing_id,),
        )
        variant_id = cur.fetchone()["id"]
        # Покупатель, заказ и позиция заказа на существующий вариант.
        cur.execute(
            "INSERT INTO users (phone) VALUES ('+79990000002') RETURNING id"
        )
        user_id = cur.fetchone()["id"]
        cur.execute(
            """
            INSERT INTO orders (user_id, recipient_name, address, total, checkout_token)
            VALUES (%s, 'Иван', 'Рига', 1700, gen_random_uuid())
            RETURNING id
            """,
            (user_id,),
        )
        order_id = cur.fetchone()["id"]
        cur.execute(
            """
            INSERT INTO order_items
                (order_id, variant_id, product_name, variant_label, price, qty)
            VALUES (%s, %s, 'Мой стакан', 'PLA / красный', 1700, 1)
            """,
            (order_id, variant_id),
        )
        # Несвязанный чужой товар, который тоже должен пережить наполнение.
        cur.execute(
            """
            INSERT INTO products (name, category, sku, price)
            VALUES ('Чужая ваза', 'Декор', 'OTHER-VASE', 990)
            RETURNING id
            """
        )
        other_id = cur.fetchone()["id"]
        cur.execute(
            """
            INSERT INTO product_variants (product_id, material, color, stock)
            VALUES (%s, 'PETG', 'белый', 7)
            """,
            (other_id,),
        )

    result = seed.seed_demo(conn)

    assert result["products_skipped"] == ["DEMO-PEN-POT"]
    assert len(_products(conn)) == 4  # 2 новых демо + чужой с тем же SKU + ваза

    preserved = _demo_product(conn, "DEMO-PEN-POT")
    assert preserved["id"] == existing_id
    assert preserved["name"] == "Мой стакан"
    assert preserved["price"] == Decimal("1500.00")
    assert preserved["photo"] == "mine.webp"

    with conn.cursor() as cur:
        cur.execute(
            "SELECT * FROM product_variants WHERE id = %s", (variant_id,)
        )
        variant = cur.fetchone()
    assert variant["stock"] == 42
    assert variant["price"] == Decimal("1700.00")

    with conn.cursor() as cur:
        cur.execute("SELECT status, total FROM orders WHERE id = %s", (order_id,))
        order = cur.fetchone()
        cur.execute("SELECT count(*) AS n FROM order_items WHERE order_id = %s", (order_id,))
        assert cur.fetchone()["n"] == 1
    assert order["status"] == "new"
    assert order["total"] == Decimal("1700.00")

    other = _demo_product(conn, "OTHER-VASE")
    assert other["id"] == other_id
    assert other["name"] == "Чужая ваза"


def test_failure_midway_rolls_back_everything(conn) -> None:
    broken = seed.DemoProduct(
        sku="DEMO-BROKEN",
        name="Сломанный товар",
        name_en="Broken",
        description="Цена ниже допустимой",
        description_en="Invalid price",
        category="Для стола",
        price=Decimal("0"),
        photo="demo/broken.webp",
        variants=(seed.DemoVariant("PLA", "белый", 1),),
    )

    with pytest.raises(psycopg.errors.CheckViolation):
        seed.seed_demo(conn, items=(*seed.DEMO_PRODUCTS, broken))

    assert _products(conn) == []
    assert _variants(conn) == []
