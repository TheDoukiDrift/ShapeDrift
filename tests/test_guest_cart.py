"""Тесты гостевой корзины на живом PostgreSQL.

Тесты поднимают временный кластер (nix shell nixpkgs#postgresql_18) на порту
55442 в каталоге /tmp/opencode/pg-guest, применяют database/schema.sql и
работают с настоящими таблицами guest_carts / guest_cart_items / cart_items.
Каталог bin берётся из SHOP_PG_BINDIR, если переменная задана и в ней есть
initdb; иначе — через nix shell. Если ни того, ни другого нет, весь модуль
пропускается: без базы проверять SQL и блокировки бессмысленно.

Проверяется контракт backend/guest_cart.py:
    * выдача и повторное использование подписанного токена;
    * подделка, просроченная подпись и просроченная запись → новая корзина;
    * границы количества (1..99 и остаток варианта с учётом лежащего);
    * скрытый товар (is_published = FALSE) не добавляется, но виден в
      корзине, удаляется и не теряется при входе;
    * слияние при входе, сложение количеств с лимитом и однократность;
    * сериализация переноса с add_item и checkout: перенос ждёт добавление
      и держит остаток варианта, а добавление не пишет в уже слитую корзину;
    * find_guest_cart ничего не создаёт (нужен для /cart/remove).

Кластер останавливается и каталог удаляется в фикстуре-обёртке, поэтому
тесты не оставляют после себя ни процессов, ни файлов.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest
from itsdangerous.timed import TimestampSigner
from psycopg.rows import dict_row

from backend import guest_cart, shop
from backend.security import read_payload, sign_payload

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PG_ROOT = Path("/tmp/opencode/pg-guest")
PG_DATA = PG_ROOT / "data"
PG_SOCKET = PG_ROOT / "socket"
PG_LOG_FILE = PG_ROOT / "server.log"
PG_PORT = 55442
PG_USER = "postgres"
PG_DB = "guest_cart_test"
NIX_PACKAGE = "nixpkgs#postgresql_18"


def _postgres_bindir() -> Path | None:
    """Каталог bin из SHOP_PG_BINDIR, если он задан и содержит initdb."""
    override = os.environ.get("SHOP_PG_BINDIR")
    if override and (Path(override) / "initdb").is_file():
        return Path(override)
    return None


def _pg(*args: str) -> subprocess.CompletedProcess[str]:
    """Выполнить команду PostgreSQL из nix-окружения или SHOP_PG_BINDIR."""
    bindir = _postgres_bindir()
    if bindir is not None:
        binary = bindir / args[0]
        if binary.is_file():
            return subprocess.run(
                [str(binary), *args[1:]],
                capture_output=True,
                text=True,
                timeout=300,
                cwd=PROJECT_ROOT,
            )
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
    if _postgres_bindir() is None and shutil.which("nix") is None:
        pytest.skip(
            "ни SHOP_PG_BINDIR, ни nix не заданы — тесты PostgreSQL пропущены"
        )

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


# --- Вспомогательные запросы -------------------------------------------------


def _add_product(
    conn,
    *,
    price: str = "100.00",
    stock: int = 10,
    variant_price: str | None = None,
    name: str = "Ваза",
    published: bool = True,
) -> tuple[int, int]:
    """Вставить товар и один вариант, вернуть (product_id, variant_id)."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "INSERT INTO products (name, category, sku, price, is_published) "
            "VALUES (%s, %s, %s, %s, %s) RETURNING id",
            (name, "декор", f"SKU-{uuid.uuid4().hex[:12]}", price, published),
        )
        product_id = cur.fetchone()["id"]
        cur.execute(
            "INSERT INTO product_variants "
            "(product_id, material, color, stock, price) "
            "VALUES (%s, %s, %s, %s, %s) RETURNING id",
            (product_id, "PLA", "White", stock, variant_price),
        )
        variant_id = cur.fetchone()["id"]
    return product_id, variant_id


def _add_user(conn) -> int:
    """Вставить покупателя с уникальным телефоном, вернуть id."""
    phone = f"+79{uuid.uuid4().int % 10**9:09d}"
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "INSERT INTO users (phone) VALUES (%s) RETURNING id", (phone,)
        )
        return cur.fetchone()["id"]


def _cart_row(conn, cart_id: str) -> dict | None:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT * FROM guest_carts WHERE id = %s", (cart_id,))
        return cur.fetchone()


def _qty(conn, cart_id: str, variant_id: int) -> int | None:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT qty FROM guest_cart_items "
            "WHERE cart_id = %s AND variant_id = %s",
            (cart_id, variant_id),
        )
        row = cur.fetchone()
        return row["qty"] if row else None


def _user_qty(conn, user_id: int, variant_id: int) -> int | None:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT qty FROM cart_items "
            "WHERE user_id = %s AND variant_id = %s",
            (user_id, variant_id),
        )
        row = cur.fetchone()
        return row["qty"] if row else None


def _stock(conn, variant_id: int) -> int:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT stock FROM product_variants WHERE id = %s", (variant_id,)
        )
        return cur.fetchone()["stock"]


def _set_guest_qty(conn, cart_id: str, variant_id: int, qty: int) -> None:
    """Положить позицию в гостевую корзину напрямую, мимо add_item."""
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO guest_cart_items (cart_id, variant_id, qty) "
            "VALUES (%s, %s, %s)",
            (cart_id, variant_id, qty),
        )


def _set_user_qty(conn, user_id: int, variant_id: int, qty: int) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO cart_items (user_id, variant_id, qty) "
            "VALUES (%s, %s, %s)",
            (user_id, variant_id, qty),
        )


def _new_guest_cart(conn) -> tuple[str, str]:
    return guest_cart.ensure_guest_cart(conn, None)


# --- ensure_guest_cart -------------------------------------------------------


def test_creates_cart_without_token(conn) -> None:
    token, cart_id = _new_guest_cart(conn)

    assert token
    assert read_payload(token)["gid"] == cart_id

    row = _cart_row(conn, cart_id)
    assert row is not None
    assert row["merged_user_id"] is None
    # Срок — 8 часов с момента создания (оба DEFAULT в одном операторе).
    assert row["expires_at"] - row["created_at"] == timedelta(hours=8)


def test_reuses_valid_token(conn) -> None:
    token, cart_id = _new_guest_cart(conn)

    same_token, same_cart = guest_cart.ensure_guest_cart(conn, token)

    assert (same_token, same_cart) == (token, cart_id)
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM guest_carts")
        assert cur.fetchone()["count"] == 1


def _tamper_signature(token: str) -> str:
    """Детерминированно испортить подпись токена.

    Меняется ПЕРВЫЙ символ подписи: последний в base64 может кодировать лишь
    неиспользуемые биты, и подмена иногда декодируется в те же байты —
    подпись остаётся валидной. Первый символ всегда значащий.
    """
    payload, sep, signature = token.rpartition(".")
    assert sep and len(signature) >= 2, f"токен без полноценной подписи: {token!r}"
    replacement = "A" if signature[0] != "A" else "B"
    return f"{payload}.{replacement}{signature[1:]}"


def test_tampered_token_creates_new_cart(conn) -> None:
    token, cart_id = _new_guest_cart(conn)
    tampered = _tamper_signature(token)

    assert tampered != token
    new_token, new_cart = guest_cart.ensure_guest_cart(conn, tampered)

    assert new_cart != cart_id
    assert read_payload(new_token)["gid"] == new_cart


def test_garbage_token_creates_new_cart(conn) -> None:
    _token, new_cart = guest_cart.ensure_guest_cart(conn, "not-a-signed-token")

    assert _cart_row(conn, new_cart) is not None


def test_expired_token_creates_new_cart(conn, monkeypatch) -> None:
    token, cart_id = _new_guest_cart(conn)

    # Часы подписанта уезжают в будущее: подпись перестаёт проходить проверку
    # срока, хотя сама корзина в базе ещё жива.
    future = int(time.time()) + guest_cart.GUEST_CART_TTL + 60
    monkeypatch.setattr(TimestampSigner, "get_timestamp", lambda self: future)

    _new_token, new_cart = guest_cart.ensure_guest_cart(conn, token)

    assert new_cart != cart_id


def test_expired_cart_row_creates_new_cart(conn) -> None:
    token, cart_id = _new_guest_cart(conn)
    with conn.cursor() as cur:
        # Подпись ещё годна, но запись просрочена: constraint требует
        # expires_at > created_at, поэтому сдвигаются обе отметки.
        cur.execute(
            "UPDATE guest_carts "
            "SET created_at = now() - INTERVAL '9 hours', "
            "    expires_at = now() - INTERVAL '1 hour' "
            "WHERE id = %s",
            (cart_id,),
        )

    _new_token, new_cart = guest_cart.ensure_guest_cart(conn, token)

    assert new_cart != cart_id


# --- add_item ----------------------------------------------------------------


def test_add_item_rejects_qty_out_of_range(conn) -> None:
    _token, cart_id = _new_guest_cart(conn)
    _product, variant_id = _add_product(conn, stock=50)

    for bad_qty in (0, -1, 100):
        with pytest.raises(ValueError):
            guest_cart.add_item(conn, cart_id, variant_id, bad_qty)

    assert _qty(conn, cart_id, variant_id) is None


def test_add_item_checks_stock_of_sum(conn) -> None:
    _token, cart_id = _new_guest_cart(conn)
    _product, variant_id = _add_product(conn, stock=5)

    guest_cart.add_item(conn, cart_id, variant_id, 3)
    guest_cart.add_item(conn, cart_id, variant_id, 2)
    assert _qty(conn, cart_id, variant_id) == 5

    # Лежащие 5 плюс ещё 1 уже не помещаются в остаток.
    with pytest.raises(ValueError):
        guest_cart.add_item(conn, cart_id, variant_id, 1)
    assert _qty(conn, cart_id, variant_id) == 5


def test_add_item_renews_guest_cart_expiry(conn) -> None:
    token, cart_id = _new_guest_cart(conn)
    _product, variant_id = _add_product(conn, stock=5)
    conn.execute(
        "UPDATE guest_carts SET expires_at = now() + INTERVAL '1 hour' WHERE id = %s",
        (cart_id,),
    )

    refreshed_token = guest_cart.add_item(conn, cart_id, variant_id, 1)

    assert _cart_row(conn, cart_id)["expires_at"] > datetime.now(timezone.utc) + timedelta(
        hours=7, minutes=59
    )
    assert read_payload(refreshed_token)["gid"] == cart_id


def test_add_item_caps_at_99_even_with_large_stock(conn) -> None:
    _token, cart_id = _new_guest_cart(conn)
    _product, variant_id = _add_product(conn, stock=500)

    guest_cart.add_item(conn, cart_id, variant_id, 99)
    with pytest.raises(ValueError):
        guest_cart.add_item(conn, cart_id, variant_id, 1)
    assert _qty(conn, cart_id, variant_id) == 99


def test_add_item_rejects_unknown_variant(conn) -> None:
    _token, cart_id = _new_guest_cart(conn)

    with pytest.raises(ValueError):
        guest_cart.add_item(conn, cart_id, 999_999, 1)


def test_add_item_rejects_sold_out_variant(conn) -> None:
    _token, cart_id = _new_guest_cart(conn)
    _product, variant_id = _add_product(conn, stock=0)

    with pytest.raises(ValueError):
        guest_cart.add_item(conn, cart_id, variant_id, 1)


def test_add_item_rejects_unpublished_product(conn) -> None:
    """Скрытый товар в корзину не добавляется даже при наличии остатка."""
    _token, cart_id = _new_guest_cart(conn)
    _product, variant_id = _add_product(conn, stock=10, published=False)

    with pytest.raises(ValueError, match="снят с продажи"):
        guest_cart.add_item(conn, cart_id, variant_id, 1)

    assert _qty(conn, cart_id, variant_id) is None


def test_add_item_holds_product_lock_against_unpublish(dsn: str) -> None:
    """FOR SHARE держит товар до коммита добавления.

    Пока add_item не зафиксирован, конкурентное ``UPDATE products SET
    is_published = FALSE`` обязано ждать: иначе товар мог бы стать скрытым
    между проверкой is_published и INSERT в guest_cart_items.
    """
    conn1 = psycopg.connect(dsn, row_factory=dict_row)
    try:
        _token, cart_id = _new_guest_cart(conn1)
        product_id, variant_id = _add_product(conn1, stock=10)
        conn1.commit()

        conn1.execute("SELECT 1")
        guest_cart.add_item(conn1, cart_id, variant_id, 1)

        hidden = threading.Event()
        connected = threading.Event()
        outcome: dict = {}

        def hide_product() -> None:
            worker = psycopg.connect(dsn)
            try:
                connected.set()
                worker.execute(
                    "UPDATE products SET is_published = FALSE WHERE id = %s",
                    (product_id,),
                )
                worker.commit()
                hidden.set()
            except Exception as exc:  # noqa: BLE001 — проверяется ниже
                outcome["error"] = exc
            finally:
                worker.close()

        thread = threading.Thread(target=hide_product, daemon=True)
        thread.start()
        try:
            assert connected.wait(timeout=5), "соединение не открылось"
            assert not hidden.wait(timeout=0.6), (
                "UPDATE products не заблокировался на FOR SHARE из add_item"
            )
        finally:
            conn1.commit()
        assert hidden.wait(timeout=10), f"UPDATE не прошёл после коммита: {outcome}"
        thread.join(timeout=10)
        assert not thread.is_alive()
        assert "error" not in outcome
        assert _qty(conn1, cart_id, variant_id) == 1
        conn1.rollback()
    finally:
        conn1.close()


# --- get_items ---------------------------------------------------------------


def test_get_items_returns_effective_price_and_variant_fields(conn) -> None:
    _token, cart_id = _new_guest_cart(conn)
    _product, variant_id = _add_product(
        conn, price="300.00", variant_price=None, stock=10
    )
    guest_cart.add_item(conn, cart_id, variant_id, 2)

    items = guest_cart.get_items(conn, cart_id)

    assert len(items) == 1
    item = items[0]
    assert item["variant_id"] == variant_id
    assert item["qty"] == 2
    # Своей цены у варианта нет — берётся базовая цена товара.
    assert item["price"] == Decimal("300.00")
    assert item["product_name"] == "Ваза"
    assert item["material"] == "PLA"
    assert item["color"] == "White"


def test_get_items_prefers_variant_price(conn) -> None:
    _token, cart_id = _new_guest_cart(conn)
    _product, variant_id = _add_product(
        conn, price="300.00", variant_price="250.00"
    )
    guest_cart.add_item(conn, cart_id, variant_id, 1)

    items = guest_cart.get_items(conn, cart_id)

    assert items[0]["price"] == Decimal("250.00")


def test_get_items_of_empty_cart_is_empty(conn) -> None:
    _token, cart_id = _new_guest_cart(conn)

    assert guest_cart.get_items(conn, cart_id) == []


def test_get_items_includes_unpublished_product(conn) -> None:
    """Скрытый товар виден в корзине как недоступный, а не пропадает."""
    _token, cart_id = _new_guest_cart(conn)
    _product, variant_id = _add_product(conn, stock=10, published=False)
    _set_guest_qty(conn, cart_id, variant_id, 1)

    items = guest_cart.get_items(conn, cart_id)

    assert [item["variant_id"] for item in items] == [variant_id]
    assert items[0]["is_published"] is False


# --- count_items -------------------------------------------------------------


def test_count_items_sums_all_positions_including_unpublished(conn) -> None:
    """Значок в шапке считает штуки, как cart_count страницы /cart."""
    _token, cart_id = _new_guest_cart(conn)
    _product, first = _add_product(conn, stock=10)
    _hidden_product, hidden = _add_product(conn, stock=10, published=False)
    _set_guest_qty(conn, cart_id, first, 2)
    _set_guest_qty(conn, cart_id, hidden, 3)

    assert guest_cart.count_items(conn, cart_id) == 5


def test_count_items_of_empty_cart_is_zero(conn) -> None:
    _token, cart_id = _new_guest_cart(conn)

    assert guest_cart.count_items(conn, cart_id) == 0


# --- remove_item -------------------------------------------------------------


def test_remove_item_deletes_unpublished_position(conn) -> None:
    """Недоступную позицию гостевой корзины можно удалить."""
    _token, cart_id = _new_guest_cart(conn)
    _product, variant_id = _add_product(conn, stock=10, published=False)
    _set_guest_qty(conn, cart_id, variant_id, 1)

    guest_cart.remove_item(conn, cart_id, variant_id)

    assert _qty(conn, cart_id, variant_id) is None


def test_remove_item_is_noop_for_missing_position(conn) -> None:
    """Повторное удаление или чужой variant_id не считаются ошибкой."""
    _token, cart_id = _new_guest_cart(conn)

    guest_cart.remove_item(conn, cart_id, 999_999)

    assert guest_cart.get_items(conn, cart_id) == []


def test_set_quantity_updates_guest_cart_and_rejects_unavailable(conn) -> None:
    """Количество заменяется точно, но недоступную позицию нельзя менять."""
    token, cart_id = _new_guest_cart(conn)
    _product, variant_id = _add_product(conn, stock=5)
    guest_cart.add_item(conn, cart_id, variant_id, 1)

    guest_cart.set_quantity(conn, cart_id, variant_id, 3)

    assert _qty(conn, cart_id, variant_id) == 3

    with conn.cursor() as cur:
        cur.execute(
            "UPDATE products SET is_published = FALSE "
            "WHERE id = (SELECT product_id FROM product_variants WHERE id = %s)",
            (variant_id,),
        )
    with pytest.raises(ValueError, match="снят с продажи"):
        guest_cart.set_quantity(conn, cart_id, variant_id, 2)

    assert _qty(conn, cart_id, variant_id) == 3


def test_set_quantity_rejects_zero_and_stock_overrun_without_change(conn) -> None:
    _token, cart_id = _new_guest_cart(conn)
    _product, variant_id = _add_product(conn, stock=3)
    guest_cart.add_item(conn, cart_id, variant_id, 2)

    for quantity in (0, 4):
        with pytest.raises(ValueError):
            guest_cart.set_quantity(conn, cart_id, variant_id, quantity)
        assert _qty(conn, cart_id, variant_id) == 2


# --- merge_on_login ----------------------------------------------------------


def test_merge_sums_quantities_and_marks_cart(conn) -> None:
    token, cart_id = _new_guest_cart(conn)
    _product, variant_id = _add_product(conn, stock=20)
    user_id = _add_user(conn)
    guest_cart.add_item(conn, cart_id, variant_id, 3)
    _set_user_qty(conn, user_id, variant_id, 2)

    moved = guest_cart.merge_on_login(conn, token, user_id)

    assert moved == 1
    assert _user_qty(conn, user_id, variant_id) == 5
    assert _cart_row(conn, cart_id)["merged_user_id"] == user_id


def test_merge_into_empty_user_cart(conn) -> None:
    token, _cart_id = _new_guest_cart(conn)
    _product, variant_id = _add_product(conn, stock=20)
    user_id = _add_user(conn)
    guest_cart.add_item(conn, _cart_id, variant_id, 4)

    assert guest_cart.merge_on_login(conn, token, user_id) == 1
    assert _user_qty(conn, user_id, variant_id) == 4


def test_merge_is_idempotent(conn) -> None:
    token, cart_id = _new_guest_cart(conn)
    _product, variant_id = _add_product(conn, stock=20)
    user_id = _add_user(conn)
    guest_cart.add_item(conn, cart_id, variant_id, 3)

    assert guest_cart.merge_on_login(conn, token, user_id) == 1
    # Повторный вход с той же cookie ничего не добавляет второй раз.
    assert guest_cart.merge_on_login(conn, token, user_id) == 0
    assert _user_qty(conn, user_id, variant_id) == 3


def test_merge_clamps_to_stock(conn) -> None:
    token, cart_id = _new_guest_cart(conn)
    _product, variant_id = _add_product(conn, stock=4)
    user_id = _add_user(conn)
    guest_cart.add_item(conn, cart_id, variant_id, 3)
    _set_user_qty(conn, user_id, variant_id, 2)

    assert guest_cart.merge_on_login(conn, token, user_id) == 1
    # 2 + 3 = 5, но остаток 4 — позиция урезается до лимита.
    assert _user_qty(conn, user_id, variant_id) == 4


def test_merge_clamps_to_99(conn) -> None:
    token, cart_id = _new_guest_cart(conn)
    _product, variant_id = _add_product(conn, stock=500)
    user_id = _add_user(conn)
    guest_cart.add_item(conn, cart_id, variant_id, 99)
    _set_user_qty(conn, user_id, variant_id, 50)

    assert guest_cart.merge_on_login(conn, token, user_id) == 1
    assert _user_qty(conn, user_id, variant_id) == 99


def test_merge_counts_each_variant_and_skips_sold_out(conn) -> None:
    token, cart_id = _new_guest_cart(conn)
    _product, first_variant = _add_product(conn, stock=20, name="Ваза")
    _product, second_variant = _add_product(conn, stock=20, name="Подставка")
    _product, sold_out = _add_product(conn, stock=0, name="Снят с продажи")
    user_id = _add_user(conn)
    guest_cart.add_item(conn, cart_id, first_variant, 1)
    guest_cart.add_item(conn, cart_id, second_variant, 1)
    # Распроданный вариант мог остаться в корзине с прошлого раза.
    _set_guest_qty(conn, cart_id, sold_out, 1)

    moved = guest_cart.merge_on_login(conn, token, user_id)

    assert moved == 2
    assert _user_qty(conn, user_id, first_variant) == 1
    assert _user_qty(conn, user_id, second_variant) == 1
    assert _user_qty(conn, user_id, sold_out) is None


def test_merge_keeps_unpublished_product(conn) -> None:
    """Скрытый товар не теряется при входе: он переносится в корзину.

    В корзине покупателя позиция видна как недоступная и удаляется, поэтому
    вход не выбрасывает выбор гостя молча.
    """
    token, cart_id = _new_guest_cart(conn)
    _product, visible = _add_product(conn, stock=20, name="Ваза")
    _product, hidden = _add_product(
        conn, stock=20, name="Скрытая ваза", published=False
    )
    user_id = _add_user(conn)
    guest_cart.add_item(conn, cart_id, visible, 1)
    # Позиция могла остаться в корзине с тех пор, когда товар был опубликован.
    _set_guest_qty(conn, cart_id, hidden, 1)

    moved = guest_cart.merge_on_login(conn, token, user_id)

    assert moved == 2
    assert _user_qty(conn, user_id, visible) == 1
    assert _user_qty(conn, user_id, hidden) == 1


def test_merge_holds_product_lock_against_unpublish(dsn: str) -> None:
    """FOR SHARE держит товар до коммита переноса.

    Пока merge_on_login не зафиксирован, конкурентное
    ``UPDATE products SET is_published = FALSE`` обязано ждать: иначе
    is_published мог бы измениться между чтением и вставкой в cart_items.
    """
    conn1 = psycopg.connect(dsn, row_factory=dict_row)
    try:
        token, cart_id = _new_guest_cart(conn1)
        product_id, variant_id = _add_product(conn1, stock=10)
        user_id = _add_user(conn1)
        guest_cart.add_item(conn1, cart_id, variant_id, 1)
        conn1.commit()

        conn1.execute("SELECT 1")
        assert guest_cart.merge_on_login(conn1, token, user_id) == 1

        hidden = threading.Event()
        connected = threading.Event()
        outcome: dict = {}

        def hide_product() -> None:
            worker = psycopg.connect(dsn)
            try:
                connected.set()
                worker.execute(
                    "UPDATE products SET is_published = FALSE WHERE id = %s",
                    (product_id,),
                )
                worker.commit()
                hidden.set()
            except Exception as exc:  # noqa: BLE001 — проверяется ниже
                outcome["error"] = exc
            finally:
                worker.close()

        thread = threading.Thread(target=hide_product, daemon=True)
        thread.start()
        try:
            assert connected.wait(timeout=5), "соединение не открылось"
            assert not hidden.wait(timeout=0.6), (
                "UPDATE products не заблокировался на FOR SHARE из merge_on_login"
            )
        finally:
            conn1.commit()
        assert hidden.wait(timeout=10), f"UPDATE не прошёл после коммита: {outcome}"
        thread.join(timeout=10)
        assert not thread.is_alive()
        assert "error" not in outcome
        assert _user_qty(conn1, user_id, variant_id) == 1
        conn1.rollback()
    finally:
        conn1.close()


def test_merge_without_valid_token_returns_zero(conn) -> None:
    user_id = _add_user(conn)

    assert guest_cart.merge_on_login(conn, None, user_id) == 0
    assert guest_cart.merge_on_login(conn, "garbage", user_id) == 0


def test_merge_of_unknown_cart_returns_zero(conn) -> None:
    # Подпись валидна, но записи в базе нет: чужой или убранный кластером id.
    foreign_token = sign_payload(
        {guest_cart.GUEST_ID_KEY: str(uuid.uuid4())},
        max_age=guest_cart.GUEST_CART_TTL,
    )
    user_id = _add_user(conn)

    assert guest_cart.merge_on_login(conn, foreign_token, user_id) == 0


def test_merge_keeps_other_users_cart_untouched(conn) -> None:
    token, cart_id = _new_guest_cart(conn)
    _product, variant_id = _add_product(conn, stock=20)
    other_user = _add_user(conn)
    user_id = _add_user(conn)
    guest_cart.add_item(conn, cart_id, variant_id, 2)

    guest_cart.merge_on_login(conn, token, user_id)

    assert _user_qty(conn, other_user, variant_id) is None


# --- Слитая корзина закрыта для записи ---------------------------------------


def test_add_item_refuses_merged_cart(conn) -> None:
    """После переноса в слитую корзину больше не пишут."""
    token, cart_id = _new_guest_cart(conn)
    _product, variant_id = _add_product(conn, stock=10)
    user_id = _add_user(conn)
    guest_cart.add_item(conn, cart_id, variant_id, 1)
    assert guest_cart.merge_on_login(conn, token, user_id) == 1

    with pytest.raises(guest_cart.GuestCartMerged):
        guest_cart.add_item(conn, cart_id, variant_id, 2)

    # Ни гостевая позиция, ни корзина покупателя не изменились.
    assert _qty(conn, cart_id, variant_id) == 1
    assert _user_qty(conn, user_id, variant_id) == 1


def test_ensure_replaces_merged_cart(conn) -> None:
    """Слитый токен получает новую корзину, а старая остаётся помеченной."""
    token, cart_id = _new_guest_cart(conn)
    _product, variant_id = _add_product(conn, stock=10)
    user_id = _add_user(conn)
    guest_cart.add_item(conn, cart_id, variant_id, 1)
    guest_cart.merge_on_login(conn, token, user_id)

    new_token, new_cart = guest_cart.ensure_guest_cart(conn, token)

    assert new_cart != cart_id
    assert read_payload(new_token)["gid"] == new_cart
    assert _cart_row(conn, new_cart)["merged_user_id"] is None
    assert _cart_row(conn, cart_id)["merged_user_id"] == user_id


def test_remove_item_of_merged_cart_is_noop(conn) -> None:
    """Удаление в слитой корзине ничего не меняет: она уже перенесена."""
    token, cart_id = _new_guest_cart(conn)
    _product, variant_id = _add_product(conn, stock=10)
    user_id = _add_user(conn)
    guest_cart.add_item(conn, cart_id, variant_id, 1)
    guest_cart.merge_on_login(conn, token, user_id)

    guest_cart.remove_item(conn, cart_id, variant_id)

    assert _qty(conn, cart_id, variant_id) == 1
    assert _user_qty(conn, user_id, variant_id) == 1


def test_find_guest_cart_does_not_create(dsn: str) -> None:
    """find_guest_cart возвращает только действующую корзину и не пишет."""
    conn = psycopg.connect(dsn, row_factory=dict_row)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM guest_carts")
            before = cur.fetchone()["count"]

        token, cart_id = _new_guest_cart(conn)
        assert guest_cart.find_guest_cart(conn, token) == cart_id
        assert guest_cart.find_guest_cart(conn, None) is None
        assert guest_cart.find_guest_cart(conn, "garbage") is None

        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM guest_carts")
            # Одна корзина — созданная самим тестом; find ничего не добавил.
            assert cur.fetchone()["count"] == before + 1
        conn.rollback()
    finally:
        conn.close()


# --- Сериализация переноса с add_item и checkout -----------------------------


def test_add_waits_for_merge_and_does_not_write_into_merged_cart(dsn: str) -> None:
    """add_item ждёт перенос на блокировке guest_carts и не пишет в слитую.

    merge_on_login держит строку guest_carts с FOR UPDATE. Добавление,
    пришедшее в этот момент, висит на FOR SHARE и после коммита видит
    merged_user_id: количество не теряется в переносе и не дописывается
    в закрытую корзину.
    """
    conn1 = psycopg.connect(dsn, row_factory=dict_row)
    try:
        token, cart_id = _new_guest_cart(conn1)
        _product, variant_id = _add_product(conn1, stock=10)
        user_id = _add_user(conn1)
        guest_cart.add_item(conn1, cart_id, variant_id, 1)
        conn1.commit()

        conn1.execute("SELECT 1")
        assert guest_cart.merge_on_login(conn1, token, user_id) == 1

        connected = threading.Event()
        done = threading.Event()
        outcome: dict = {}

        def late_add() -> None:
            worker = psycopg.connect(dsn, row_factory=dict_row)
            try:
                connected.set()
                guest_cart.add_item(worker, cart_id, variant_id, 2)
                outcome["ok"] = True
            except Exception as exc:  # noqa: BLE001 — проверяется ниже
                outcome["error"] = exc
            finally:
                done.set()
                worker.rollback()
                worker.close()

        thread = threading.Thread(target=late_add, daemon=True)
        thread.start()
        try:
            assert connected.wait(timeout=5), "соединение не открылось"
            assert not done.wait(timeout=0.6), (
                "add_item не заблокировался на FOR UPDATE из merge_on_login"
            )
        finally:
            conn1.commit()
        assert done.wait(timeout=10), "add_item не дождался коммита переноса"
        thread.join(timeout=10)
        assert not thread.is_alive()

        assert isinstance(outcome.get("error"), guest_cart.GuestCartMerged)
        assert "ok" not in outcome
        # Перенесённое количество не удвоилось, гостевая строка не изменилась.
        assert _user_qty(conn1, user_id, variant_id) == 1
        assert _qty(conn1, cart_id, variant_id) == 1
        conn1.rollback()
    finally:
        conn1.close()


def test_merge_waits_for_add_and_keeps_qty(dsn: str) -> None:
    """Перенос ждёт добавление и включает его количество, ничего не теряя.

    add_item держит guest_carts с FOR SHARE. merge_on_login ждёт на FOR
    UPDATE, затем читает уже зафиксированную позицию — количество не
    пропадает между выборкой и переносом.
    """
    conn1 = psycopg.connect(dsn, row_factory=dict_row)
    try:
        token, cart_id = _new_guest_cart(conn1)
        _product, variant_id = _add_product(conn1, stock=10)
        user_id = _add_user(conn1)
        conn1.commit()

        conn1.execute("SELECT 1")
        guest_cart.add_item(conn1, cart_id, variant_id, 2)

        connected = threading.Event()
        done = threading.Event()
        outcome: dict = {}

        def merge() -> None:
            worker = psycopg.connect(dsn, row_factory=dict_row)
            try:
                connected.set()
                outcome["moved"] = guest_cart.merge_on_login(
                    worker, token, user_id
                )
                worker.commit()
            except Exception as exc:  # noqa: BLE001 — проверяется ниже
                outcome["error"] = exc
            finally:
                done.set()
                worker.close()

        thread = threading.Thread(target=merge, daemon=True)
        thread.start()
        try:
            assert connected.wait(timeout=5), "соединение не открылось"
            assert not done.wait(timeout=0.6), (
                "merge_on_login не заблокировался на FOR SHARE из add_item"
            )
        finally:
            conn1.commit()
        assert done.wait(timeout=10), "merge_on_login не дождался коммита"
        thread.join(timeout=10)
        assert not thread.is_alive()

        assert "error" not in outcome, outcome
        assert outcome["moved"] == 1
        assert _user_qty(conn1, user_id, variant_id) == 2
        assert _cart_row(conn1, cart_id)["merged_user_id"] == user_id
        conn1.rollback()
    finally:
        conn1.close()


def test_merge_waits_for_checkout_variant_lock(dsn: str) -> None:
    """Перенос берёт остаток под FOR UPDATE и ждёт незавершённый заказ.

    shop.checkout держит product_variants с FOR UPDATE. merge_on_login
    ждёт ту же строку, поэтому читает уже уменьшенный остаток и не
    вписывает в корзину количество, которого на складе нет.
    """
    conn1 = psycopg.connect(dsn, row_factory=dict_row)
    try:
        _product, variant_id = _add_product(conn1, stock=10)
        buyer = _add_user(conn1)
        merging_user = _add_user(conn1)
        token, cart_id = _new_guest_cart(conn1)
        guest_cart.add_item(conn1, cart_id, variant_id, 2)
        _set_user_qty(conn1, buyer, variant_id, 3)
        conn1.commit()

        conn1.execute("SELECT 1")
        order = shop.checkout(conn1, buyer, "Покупатель", "Адрес")
        assert order["id"]

        connected = threading.Event()
        done = threading.Event()
        outcome: dict = {}

        def merge() -> None:
            worker = psycopg.connect(dsn, row_factory=dict_row)
            try:
                connected.set()
                outcome["moved"] = guest_cart.merge_on_login(
                    worker, token, merging_user
                )
                worker.commit()
            except Exception as exc:  # noqa: BLE001 — проверяется ниже
                outcome["error"] = exc
            finally:
                done.set()
                worker.close()

        thread = threading.Thread(target=merge, daemon=True)
        thread.start()
        try:
            assert connected.wait(timeout=5), "соединение не открылось"
            assert not done.wait(timeout=0.6), (
                "merge_on_login не заблокировался на FOR UPDATE варианта "
                "из checkout"
            )
        finally:
            conn1.commit()
        assert done.wait(timeout=10), "merge_on_login не дождался коммита"
        thread.join(timeout=10)
        assert not thread.is_alive()

        assert "error" not in outcome, outcome
        assert outcome["moved"] == 1
        assert _stock(conn1, variant_id) == 7
        assert _user_qty(conn1, merging_user, variant_id) == 2
        conn1.rollback()
    finally:
        conn1.close()


def test_merge_does_not_reduce_existing_user_qty(conn) -> None:
    """Перенос не урезает уже лежащее количество, даже если остаток меньше."""
    token, cart_id = _new_guest_cart(conn)
    _product, variant_id = _add_product(conn, stock=2)
    user_id = _add_user(conn)
    guest_cart.add_item(conn, cart_id, variant_id, 1)
    # Покупатель набрал 5, пока остаток был больше; склад уменьшился до 2.
    _set_user_qty(conn, user_id, variant_id, 5)

    assert guest_cart.merge_on_login(conn, token, user_id) == 1

    assert _user_qty(conn, user_id, variant_id) == 5
