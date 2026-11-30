"""Тесты списков фильтров каталога (backend.catalog.list_filters).

PostgreSQL не нужен: соединение подменяется заглушкой, которая отдаёт
строки-словари — ровно так, как их возвращает psycopg при row_factory=dict_row.
Тест закрепляет, что list_filters читает значения по имени, а не по индексу:
обращение row[0] к словарю дало бы KeyError.
"""

from __future__ import annotations

from backend import catalog


class _StubCursor:
    """Курсор, который на каждый execute отдаёт заранее заданный набор строк."""

    def __init__(self, results: list[list[dict]]) -> None:
        self._results = list(results)
        self.executed: list[str] = []
        self._current: list[dict] = []

    def __enter__(self) -> "_StubCursor":
        return self

    def __exit__(self, *exc_info) -> bool:
        return False

    def execute(self, sql: str, params: tuple = ()) -> None:
        self.executed.append(sql)
        self._current = self._results.pop(0)

    def fetchall(self) -> list[dict]:
        return list(self._current)


class _StubConnection:
    """Соединение-заглушка: отдаёт один курсор с очередью наборов строк."""

    def __init__(self, results: list[list[dict]]) -> None:
        self._results = results
        self.cursor_obj: _StubCursor | None = None

    def cursor(self, *args, **kwargs) -> _StubCursor:
        self.cursor_obj = _StubCursor(self._results)
        return self.cursor_obj


def test_list_filters_reads_dict_rows_by_name() -> None:
    conn = _StubConnection(
        [
            [{"category": "вазы"}, {"category": "декор"}],
            [{"material": "PETG"}, {"material": "PLA"}],
        ]
    )

    result = catalog.list_filters(conn)

    assert result == {
        "categories": ["вазы", "декор"],
        "materials": ["PETG", "PLA"],
    }


def test_list_filters_queries_use_named_columns() -> None:
    conn = _StubConnection([[], []])

    catalog.list_filters(conn)

    assert conn.cursor_obj is not None
    categories_sql, materials_sql = conn.cursor_obj.executed
    assert "AS category" in categories_sql
    assert "AS material" in materials_sql


def test_list_filters_handles_empty_results() -> None:
    conn = _StubConnection([[], []])

    assert catalog.list_filters(conn) == {"categories": [], "materials": []}
