"""Тесты сборки условий поиска каталога.

Тесты не требуют PostgreSQL: проверяется только текст условия и список
параметров, которые получает psycopg. Главное свойство — ввод покупателя
никогда не попадает в SQL, а передаётся отдельными параметрами.
"""

from __future__ import annotations

from backend.catalog_search import build_search_condition, escape_like


def test_escape_like_percent() -> None:
    assert escape_like("50%") == "50\\%"


def test_escape_like_underscore() -> None:
    assert escape_like("a_b") == "a\\_b"


def test_escape_like_backslash_first() -> None:
    # Слэш удваивается раньше, чем добавляются экранирующие слэши для % и _.
    assert escape_like("\\") == "\\\\"
    assert escape_like("\\%") == "\\\\\\%"


def test_escape_like_leaves_plain_text_untouched() -> None:
    assert escape_like("City White") == "City White"
    assert escape_like("ваза") == "ваза"


def test_empty_filters_produce_no_condition() -> None:
    assert build_search_condition(None, None, None) == ("", [])


def test_blank_values_are_ignored() -> None:
    assert build_search_condition("   ", "", "  ") == ("", [])


def test_query_matches_four_columns_and_passes_parameters() -> None:
    sql, params = build_search_condition("ваза", None, None)

    assert sql.startswith("WHERE ")
    assert sql.count("ILIKE %s") == 4
    assert "p.name " in sql
    assert "p.name_en" in sql
    assert "p.brand" in sql
    assert "p.sku" in sql
    # Текст покупателя не склеен с SQL — только параметр-шаблон.
    assert "ваза" not in sql
    assert params == ["%ваза%", "%ваза%", "%ваза%", "%ваза%"]


def test_query_searches_brand() -> None:
    # Регрессия: методичка требует поиск по бренду, а не только по
    # названию/коду модели (docs/refs-methodology.md, §2).
    sql, params = build_search_condition("ShapeDrift", None, None)

    assert "p.brand ILIKE %s" in sql
    assert "%ShapeDrift%" in params


def test_query_is_escaped_before_becoming_pattern() -> None:
    sql, params = build_search_condition("50%_off", None, None)

    assert "50%" not in sql
    assert params == ["%50\\%\\_off%"] * 4


def test_query_with_category_and_material_combine_with_and() -> None:
    sql, params = build_search_condition("ваза", "декор", "PLA")

    # Три условия, склеенные AND: поиск, категория, материал. Внутри EXISTS
    # тоже есть AND, поэтому проверяется именно верхний уровень склейки.
    assert ") AND p.category = %s AND EXISTS (" in sql
    assert "p.category = %s" in sql
    assert "EXISTS" in sql
    assert "product_variants" in sql
    # 4 параметра шаблона + категория + материал.
    assert len(params) == 6
    assert params[0] == params[1] == params[2] == params[3] == "%ваза%"
    assert params[4] == "декор"
    assert params[5] == "PLA"
    # Пользовательские значения не попали в текст SQL.
    assert "декор" not in sql
    assert "PLA" not in sql


def test_material_filter_alone_uses_exists() -> None:
    sql, params = build_search_condition(None, None, "PETG")

    assert sql == (
        "WHERE EXISTS ("
        "SELECT 1 FROM product_variants AS pv "
        "WHERE pv.product_id = p.id AND pv.material = %s"
        ")"
    )
    assert params == ["PETG"]


def test_category_filter_alone_is_exact_match() -> None:
    sql, params = build_search_condition(None, "вазы", None)

    assert sql == "WHERE p.category = %s"
    assert params == ["вазы"]
