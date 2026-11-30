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


def test_query_matches_three_columns_and_passes_parameters() -> None:
    sql, params = build_search_condition("ваза", None, None)

    assert sql.startswith("WHERE ")
    assert sql.count("ILIKE %s") == 3
    assert "p.name" in sql
    assert "p.name_en" in sql
    assert "p.sku" in sql
    # Текст покупателя не склеен с SQL — только параметр-шаблон.
    assert "ваза" not in sql
    assert params == ["%ваза%", "%ваза%", "%ваза%"]


def test_query_is_escaped_before_becoming_pattern() -> None:
    sql, params = build_search_condition("50%_off", None, None)

    assert "50%" not in sql
    assert params == ["%50\\%\\_off%"] * 3


def test_query_with_category_and_material_combine_with_and() -> None:
    sql, params = build_search_condition("ваза", "декор", "PLA")

    # Три условия, склеенные AND: поиск, категория, материал. Внутри EXISTS
    # тоже есть AND, поэтому проверяется именно верхний уровень склейки.
    assert ") AND p.category = %s AND EXISTS (" in sql
    assert "p.category = %s" in sql
    assert "EXISTS" in sql
    assert "product_variants" in sql
    # 3 параметра шаблона + категория + материал.
    assert len(params) == 5
    assert params[0] == params[1] == params[2] == "%ваза%"
    assert params[3] == "декор"
    assert params[4] == "PLA"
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
