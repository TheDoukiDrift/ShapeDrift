"""Поиск и фильтры каталога.

Модуль собирает условия поиска по названию, бренду и коду модели через
ILIKE, фильтры по категории, цене и наличию. Все значения передаются в
psycopg параметрами (%s), поэтому ввод покупателя не попадает в текст SQL и
запросы остаются параметризованными.

Назначение модуля по методичке: выполнять поиск силами PostgreSQL на
небольшом учебном каталоге, сохраняя выбранные условия в адресе страницы и
возвращая их в форму, чтобы фильтры не сбрасывались при переходе по ссылкам.
Гость ищет по названию, бренду или коду модели (docs/refs-methodology.md, §2).
"""

from __future__ import annotations

from typing import Any

# PostgreSQL в LIKE/ILIKE по умолчанию считает обратную косую черту
# управляющим символом шаблона, поэтому её тоже нужно экранировать.
LIKE_ESCAPE = "\\"


def escape_like(term: str) -> str:
    """Экранирует ``%``, ``_`` и ``\\``, чтобы они искались буквально.

    Порядок важен: сначала удваивается сама обратная косая черта, иначе
    экранирующие слэши, добавленные для ``%`` и ``_``, были бы удвоены.
    """
    return (
        term.replace(LIKE_ESCAPE, LIKE_ESCAPE * 2)
        .replace("%", LIKE_ESCAPE + "%")
        .replace("_", LIKE_ESCAPE + "_")
    )


def _clean(value: str | None) -> str | None:
    """Пустая строка и строка из пробелов означают «условие не задано»."""
    if value is None:
        return None
    value = value.strip()
    return value or None


def build_search_condition(
    q: str | None,
    category: str | None,
    material: str | None,
) -> tuple[str, list[Any]]:
    """Собирает WHERE-условие и параметры для запроса каталога.

    Возвращает пару ``(sql, params)``: ``sql`` начинается с ``WHERE`` либо
    пуст, ``params`` — список значений для подстановки вместо ``%s``.
    Текст покупателя нигде не склеивается с SQL: он попадает только в
    ``params`` в виде шаблона ``%...%`` с экранированными спецсимволами.
    Условия объединяются через ``AND`` — все выбранные фильтры действуют
    одновременно.
    """
    conditions: list[str] = []
    params: list[Any] = []

    term = _clean(q)
    if term is not None:
        pattern = f"%{escape_like(term)}%"
        # Бренд тоже ищется (методичка: название, бренд или код модели).
        # p.brand допускает NULL — в OR это даёт NULL, а не ложное совпадение.
        conditions.append(
            "(p.name ILIKE %s OR p.name_en ILIKE %s"
            " OR p.brand ILIKE %s OR p.sku ILIKE %s)"
        )
        params.extend((pattern, pattern, pattern, pattern))

    category_value = _clean(category)
    if category_value is not None:
        conditions.append("p.category = %s")
        params.append(category_value)

    material_value = _clean(material)
    if material_value is not None:
        # Отдельный псевдоним pv, чтобы не затенять v из JOIN в catalog.py.
        conditions.append(
            "EXISTS ("
            "SELECT 1 FROM product_variants AS pv "
            "WHERE pv.product_id = p.id AND pv.material = %s"
            ")"
        )
        params.append(material_value)

    if not conditions:
        return "", []

    return "WHERE " + " AND ".join(conditions), params
