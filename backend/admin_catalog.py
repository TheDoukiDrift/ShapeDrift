"""Управление каталогом из панели администратора.

Модуль даёт администратору CRUD над товарами и их вариантами «материал ×
цвет». В отличие от backend.catalog он видит и скрытые товары (is_published =
FALSE): панель должна показывать всё, что есть в базе, чтобы скрытое можно
было вернуть в каталог.

Контракт (имя — назначение):

    list_admin_products(conn) -> list[dict]
        Все товары, включая скрытые, по возрастанию id.
    create_product(conn, data) -> int
        Создать товар, вернуть его id. Дубль sku → ValueError.
    update_product(conn, product_id, data) -> bool
        Частичное обновление: меняются только переданные поля. True, если
        строка обновлена; False, если товара нет или менять нечего.
    delete_product(conn, product_id) -> bool
        Если у товара есть позиции в заказах — скрыть (is_published=FALSE) и
        вернуть True. Иначе удалить физически. Ошибка FK → False.
    add_variant(conn, product_id, material, color, stock, price=None) -> int
        Добавить вариант, вернуть id. Дубль (product_id, material, color) →
        ValueError; несуществующий товар → ValueError.
    update_variant(conn, variant_id, data) -> bool
        Частичное обновление варианта. Дубль сочетания → ValueError.
    delete_variant(conn, variant_id) -> bool
        Удалить вариант, если на него не ссылаются позиции заказов. FK
        RESTRICT (вариант уже продавали) → False.

Все запросы параметризованы. price варианта = NULL означает «действует
базовая цена товара» (COALESCE(v.price, p.price)), а не бесплатный вариант.

Назначение модуля по методичке: отделить запись каталога от витрины, чтобы
страницы панели не содержали SQL, а витрина (backend.catalog) оставалась
только для чтения опубликованного.
"""

from __future__ import annotations

from typing import Any

import psycopg
from psycopg import Connection
from psycopg.rows import dict_row

# Поля товара, которые разрешено писать из панели. Список же используется
# для сборки частичного UPDATE: поля вне его игнорируются.
_PRODUCT_FIELDS = (
    "name",
    "name_en",
    "description",
    "description_en",
    "category",
    "brand",
    "sku",
    "price",
    "photo",
    "is_published",
)

# Поля варианта для частичного UPDATE.
_VARIANT_FIELDS = ("material", "color", "stock", "price")

# Обязательные при создании товара: NOT NULL и CHECK в схеме.
_PRODUCT_REQUIRED = ("name", "category", "sku", "price")


def _row_id(row: Any) -> int:
    """Достать id из строки RETURNING при dict_row и обычном кортеже."""
    if isinstance(row, dict):
        return int(row["id"])
    return int(row[0])


def _row_exists(row: Any) -> bool:
    """Прочитать булев EXISTS из строки при dict_row и обычном кортеже."""
    if isinstance(row, dict):
        return bool(next(iter(row.values())))
    return bool(row[0])


def list_admin_products(conn: Connection) -> list[dict]:
    """Вернуть все товары, включая скрытые, по возрастанию id."""
    sql = """
        SELECT
            id, name, name_en, description, description_en,
            category, brand, sku, price, photo, is_published, created_at
        FROM products
        ORDER BY id
    """
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(sql)
        return cur.fetchall()


def create_product(conn: Connection, data: dict) -> int:
    """Создать товар и вернуть его id. Дубль sku → ValueError."""
    missing = [field for field in _PRODUCT_REQUIRED if field not in data]
    if missing:
        raise ValueError("Не заполнены обязательные поля: " + ", ".join(missing))

    fields = [field for field in _PRODUCT_FIELDS if field in data]
    placeholders = ", ".join(["%s"] * len(fields))
    sql = (
        f"INSERT INTO products ({', '.join(fields)}) "
        f"VALUES ({placeholders}) RETURNING id"
    )
    params = [data[field] for field in fields]

    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return _row_id(cur.fetchone())
    except psycopg.errors.UniqueViolation as exc:
        raise ValueError("Товар с таким SKU уже существует") from exc


def update_product(conn: Connection, product_id: int, data: dict) -> bool:
    """Частично обновить товар. True — если строка изменена."""
    fields = [field for field in _PRODUCT_FIELDS if field in data]
    if not fields:
        return False

    assignments = ", ".join(f"{field} = %s" for field in fields)
    sql = f"UPDATE products SET {assignments} WHERE id = %s"
    params = [data[field] for field in fields] + [product_id]

    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.rowcount > 0
    except psycopg.errors.UniqueViolation as exc:
        raise ValueError("Товар с таким SKU уже существует") from exc


def delete_product(conn: Connection, product_id: int) -> bool:
    """Скрыть товар с историей заказов либо удалить товар без ссылок.

    Физическое удаление допустимо, только когда ни один вариант товара не
    упомянут в order_items. Если товар уже продавали — он скрывается, чтобы
    история заказов и снимки позиций остались целы.
    """
    has_orders_sql = """
        SELECT EXISTS (
            SELECT 1
            FROM order_items AS oi
            JOIN product_variants AS v ON v.id = oi.variant_id
            WHERE v.product_id = %s
        )
    """
    with conn.cursor() as cur:
        cur.execute(has_orders_sql, (product_id,))
        has_orders = _row_exists(cur.fetchone())

        if has_orders:
            cur.execute(
                "UPDATE products SET is_published = FALSE WHERE id = %s",
                (product_id,),
            )
            return cur.rowcount > 0

        # SAVEPOINT, а не общий rollback: при FK-ошибке транзакция иначе
        # становится aborted и вызывающий не сможет продолжить работу.
        cur.execute("SAVEPOINT delete_product")
        try:
            cur.execute("DELETE FROM products WHERE id = %s", (product_id,))
            deleted = cur.rowcount > 0
            cur.execute("RELEASE SAVEPOINT delete_product")
            return deleted
        except psycopg.errors.IntegrityError:
            # ON DELETE RESTRICT даёт RestrictViolation (23001), а NO ACTION —
            # ForeignKeyViolation (23503); оба означают «удалять нельзя».
            cur.execute("ROLLBACK TO SAVEPOINT delete_product")
            return False


def add_variant(
    conn: Connection,
    product_id: int,
    material: str,
    color: str,
    stock: int,
    price: Any | None = None,
) -> int:
    """Добавить вариант товара и вернуть его id.

    price=None означает базовую цену товара. Дубль сочетания материал+цвет
    и несуществующий товар поднимаются как ValueError.
    """
    sql = """
        INSERT INTO product_variants (product_id, material, color, stock, price)
        VALUES (%s, %s, %s, %s, %s)
        RETURNING id
    """
    try:
        with conn.cursor() as cur:
            cur.execute(sql, (product_id, material, color, stock, price))
            return _row_id(cur.fetchone())
    except psycopg.errors.UniqueViolation as exc:
        raise ValueError(
            "Вариант с таким материалом и цветом уже существует"
        ) from exc
    except psycopg.errors.ForeignKeyViolation as exc:
        raise ValueError("Товар не найден") from exc


def update_variant(conn: Connection, variant_id: int, data: dict) -> bool:
    """Частично обновить вариант. True — если строка изменена."""
    fields = [field for field in _VARIANT_FIELDS if field in data]
    if not fields:
        return False

    assignments = ", ".join(f"{field} = %s" for field in fields)
    sql = f"UPDATE product_variants SET {assignments} WHERE id = %s"
    params = [data[field] for field in fields] + [variant_id]

    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.rowcount > 0
    except psycopg.errors.UniqueViolation as exc:
        raise ValueError(
            "Вариант с таким материалом и цветом уже существует"
        ) from exc


def delete_variant(conn: Connection, variant_id: int) -> bool:
    """Удалить вариант, если он не упомянут в позициях заказов.

    order_items.variant_id объявлен ON DELETE RESTRICT, поэтому проданный
    вариант удалить нельзя — возвращаем False, а не роняем страницу.
    """
    with conn.cursor() as cur:
        cur.execute("SAVEPOINT delete_variant")
        try:
            cur.execute(
                "DELETE FROM product_variants WHERE id = %s", (variant_id,)
            )
            deleted = cur.rowcount > 0
            cur.execute("RELEASE SAVEPOINT delete_variant")
            return deleted
        except psycopg.errors.IntegrityError:
            # RESTRICT поднимает RestrictViolation (23001), а не
            # ForeignKeyViolation (23503) — ловим общий IntegrityError.
            cur.execute("ROLLBACK TO SAVEPOINT delete_variant")
            return False
