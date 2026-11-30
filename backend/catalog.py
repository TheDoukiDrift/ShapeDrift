"""Каталог и карточка товара.

Модуль читает опубликованные товары (products.is_published = TRUE) и услуги
из PostgreSQL, готовит данные для списка каталога (название, бренд, цена,
изображение, остаток) и для карточки одного товара с вариантами
«материал × цвет». Запросы выполняются через модуль database, изображения
подставляются из frontend/static/uploads (загруженные через админку файлы).

Назначение модуля по методичке: отделить чтение каталога от поиска и от
корзины, чтобы страницы каталога и карточки получали готовые структуры данных
и не содержали SQL.
"""

from __future__ import annotations

from typing import Any

from psycopg import Connection
from psycopg.rows import dict_row

from backend.catalog_search import build_search_condition

# Список каталога. LEFT JOIN сохраняет товары без вариантов: тогда
# COALESCE(v.price, p.price) берёт базовую цену, а MIN/MAX дают её же.
# GROUP BY p.id допустим, потому что остальные поля p функционально зависят
# от первичного ключа.
_LIST_SQL = """
SELECT
    p.id,
    p.name,
    p.name_en,
    p.sku,
    p.category,
    p.brand,
    p.price,
    MIN(COALESCE(v.price, p.price)) AS price_min,
    MAX(COALESCE(v.price, p.price)) AS price_max,
    p.photo
FROM products AS p
LEFT JOIN product_variants AS v ON v.product_id = p.id
WHERE p.is_published = TRUE
{search}
GROUP BY p.id
ORDER BY p.id
"""

_PRODUCT_SQL = """
SELECT
    p.id,
    p.name,
    p.name_en,
    p.description,
    p.description_en,
    p.category,
    p.brand,
    p.sku,
    p.price,
    p.photo
FROM products AS p
WHERE p.id = %s AND p.is_published = TRUE
"""

_VARIANTS_SQL = """
SELECT
    v.id,
    v.material,
    v.color,
    v.stock,
    COALESCE(v.price, p.price) AS effective_price
FROM product_variants AS v
JOIN products AS p ON p.id = v.product_id
WHERE v.product_id = %s
ORDER BY v.id
"""

# Псевдонимы явные: соединение открывается с row_factory=dict_row, поэтому
# строки читаются по имени, а не по индексу (row[0] дал бы KeyError).
_CATEGORIES_SQL = """
SELECT DISTINCT category AS category
FROM products
WHERE is_published = TRUE
ORDER BY category
"""

_MATERIALS_SQL = """
SELECT DISTINCT v.material AS material
FROM product_variants AS v
JOIN products AS p ON p.id = v.product_id
WHERE p.is_published = TRUE
ORDER BY v.material
"""


def list_products(
    conn: Connection,
    q: str | None = None,
    category: str | None = None,
    material: str | None = None,
) -> list[dict[str, Any]]:
    """Возвращает опубликованные товары с диапазоном цен.

    Условия поиска и фильтры собирает :func:`catalog_search.build_search_condition`;
    здесь к ним добавляется обязательная проверка ``is_published``.
    Каждая строка — обычный ``dict`` (``RealDictRow`` уже распакован), чтобы
    шаблон работал с ним как с mapping.
    """
    where_sql, params = build_search_condition(q, category, material)
    search = ""
    if where_sql:
        # Отрезаем ведущий WHERE: основной запрос уже содержит своё условие.
        search = "AND " + where_sql[len("WHERE "):]

    sql = _LIST_SQL.format(search=search)
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(sql, params)
        return [dict(row) for row in cur.fetchall()]


def get_product(conn: Connection, product_id: int) -> dict[str, Any] | None:
    """Читает карточку опубликованного товара вместе с вариантами.

    Возвращает ``None``, если товара нет или он скрыт. Каждый вариант
    содержит действующую цену ``effective_price``, подпись ``label``
    («материал / цвет») и признак ``available`` (остаток больше нуля).
    Варианты без остатка не выбрасываются: карточка показывает их как
    недоступные для выбора.
    """
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(_PRODUCT_SQL, (product_id,))
        row = cur.fetchone()
        if row is None:
            return None

        product = dict(row)

        cur.execute(_VARIANTS_SQL, (product_id,))
        variants: list[dict[str, Any]] = []
        for raw in cur.fetchall():
            variant = dict(raw)
            variant["label"] = f"{variant['material']} / {variant['color']}"
            variant["available"] = variant["stock"] > 0
            variants.append(variant)

    product["variants"] = variants
    return product


def list_filters(conn: Connection) -> dict[str, list[str]]:
    """Возвращает уникальные категории и материалы опубликованных товаров.

    Списки отсортированы по алфавиту и не содержат NULL: категория в схеме
    обязательна, а материал берётся только из существующих вариантов.
    """
    with conn.cursor() as cur:
        cur.execute(_CATEGORIES_SQL)
        categories = [row["category"] for row in cur.fetchall()]

        cur.execute(_MATERIALS_SQL)
        materials = [row["material"] for row in cur.fetchall()]

    return {"categories": categories, "materials": materials}
