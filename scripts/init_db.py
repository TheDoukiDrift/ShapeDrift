#!/usr/bin/env python3
"""Создание базы данных ShapeDrift и её таблиц.

Скрипт читает DATABASE_URL из .env в корне проекта, подключается через
psycopg и выполняет database/schema.sql и database/admin_schema.sql.
Если в окружении включён PAYMENTS_ENABLED=true, дополнительно применяется
database/payments_schema.sql — таблица платежей ЮKassa из дополнительной
главы 4.

Запуск из корня проекта:
    python scripts/init_db.py              # применить SQL-файлы к базе из .env
    python scripts/init_db.py --create-db  # сначала создать саму базу, если её нет

Повторный запуск безопасен: все объекты создаются через IF NOT EXISTS,
существующие таблицы и данные не изменяются.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

try:
    import psycopg
    from dotenv import load_dotenv
    from psycopg import sql
    from psycopg.conninfo import conninfo_to_dict, make_conninfo
except ModuleNotFoundError as exc:  # понятное сообщение вместо трассировки
    raise SystemExit(
        f"Не установлена зависимость {exc.name!r}. Установите её командой:\n"
        "    pip install 'psycopg[binary]' python-dotenv"
    ) from exc


# Корень проекта определяется от самого файла, поэтому скрипт работает
# из любого текущего каталога: python scripts/init_db.py.
BASE_DIR = Path(__file__).resolve().parents[1]
ENV_FILE = BASE_DIR / ".env"
DATABASE_DIR = BASE_DIR / "database"

# config.py читает .env и знает флаг PAYMENTS_ENABLED. При запуске
# `python scripts/init_db.py` корень проекта не попадает в sys.path,
# поэтому добавляем его до импорта пакета backend.
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from backend import config  # noqa: E402 — импорт после правки sys.path

# Таблицы магазина (schema.sql) и служебные таблицы админки (admin_schema.sql).
SHOP_TABLES = (
    "users",
    "products",
    "product_variants",
    "cart_items",
    "guest_carts",
    "guest_cart_items",
    "orders",
    "order_items",
    "stl_prints",
    "points_ledger",
)

ADMIN_TABLES = (
    "admin_auth_state",
    "admin_login_challenges",
    "admin_sessions",
)

# Таблица платежей применяется только при PAYMENTS_ENABLED=true.
PAYMENTS_TABLES = ("payments",)

SQL_FILES = (
    ("schema.sql", SHOP_TABLES),
    ("admin_schema.sql", ADMIN_TABLES),
)

PAYMENTS_SQL_FILE = ("payments_schema.sql", PAYMENTS_TABLES)

EXPECTED_TABLES = SHOP_TABLES + ADMIN_TABLES


def fail(message: str) -> None:
    """Печатает сообщение об ошибке и завершает скрипт с кодом 1."""
    print(f"Ошибка: {message}", file=sys.stderr)
    raise SystemExit(1)


def load_database_url() -> str:
    """Читает DATABASE_URL из .env и переменных окружения."""
    load_dotenv(ENV_FILE)
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        fail(
            f"в {ENV_FILE} не задан DATABASE_URL.\n"
            "       Добавьте строку вида:\n"
            "       DATABASE_URL=postgresql://user:password@localhost:5432/shapedrift"
        )
    return url


def database_name(dsn: str) -> str:
    """Возвращает имя базы из строки подключения."""
    try:
        params = conninfo_to_dict(dsn)
    except psycopg.Error as exc:
        # Битый DSN psycopg отвергает ещё при разборе строки (ProgrammingError),
        # до любого подключения: показываем подсказку, а не трассировку.
        fail(
            f"не удалось разобрать DATABASE_URL: {str(exc).strip()}\n"
            "       Ожидается строка вида:\n"
            "       postgresql://user:password@localhost:5432/shapedrift"
        )
    name = params.get("dbname") or params.get("database")
    if not name:
        fail("в DATABASE_URL не указано имя базы данных (dbname)")
    return name


def admin_dsn(dsn: str) -> str:
    """Строка подключения к служебной базе postgres на том же сервере."""
    params = dict(conninfo_to_dict(dsn))
    params["dbname"] = "postgres"
    return make_conninfo(**params)


def database_exists(conn: psycopg.Connection, name: str) -> bool:
    """Проверяет наличие базы через pg_database."""
    row = conn.execute(
        "SELECT 1 FROM pg_database WHERE datname = %s", (name,)
    ).fetchone()
    return row is not None


def create_database(dsn: str) -> None:
    """Создаёт базу из DATABASE_URL через служебную базу postgres.

    CREATE DATABASE нельзя выполнить внутри транзакции, поэтому соединение
    открывается в режиме autocommit и отправляет ровно один оператор.
    """
    name = database_name(dsn)

    # Ошибки ловятся по фазам: подключение к служебной базе и выполнение
    # CREATE DATABASE — разные причины с разными подсказками. Ловится
    # psycopg.Error целиком: битый DSN даёт ProgrammingError, а нехватка
    # прав на CREATE DATABASE — InsufficientPrivilege, и ни то, ни другое
    # не является OperationalError.
    try:
        conn = psycopg.connect(admin_dsn(dsn), autocommit=True)
    except psycopg.Error as exc:
        fail(
            f"не удалось подключиться к служебной базе postgres: {exc}\n"
            "       Проверьте, что сервер PostgreSQL запущен, а строка подключения\n"
            "       DATABASE_URL в .env указана верно."
        )

    try:
        with conn:
            if database_exists(conn, name):
                print(f"База {name}: уже существует")
                return
            conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
            print(f"База {name}: создана")
    except psycopg.Error as exc:
        fail(
            f"не удалось создать базу {name}: {exc}\n"
            "       Нужны права CREATEDB у пользователя из DATABASE_URL,\n"
            "       либо создайте базу вручную и запустите скрипт без --create-db."
        )


def table_names(conn: psycopg.Connection) -> set[str]:
    """Список таблиц текущей схемы (обычно public)."""
    rows = conn.execute(
        "SELECT tablename FROM pg_tables WHERE schemaname = current_schema()"
    ).fetchall()
    return {row[0] for row in rows}


def apply_sql_file(
    conn: psycopg.Connection, filename: str, expected_tables: tuple[str, ...]
) -> None:
    """Выполняет один SQL-файл и печатает, что было создано, а что уже было."""
    path = DATABASE_DIR / filename
    if not path.is_file():
        fail(f"не найден файл {path}")

    script = path.read_text(encoding="utf-8")
    before = table_names(conn)

    # Параметры не передаются, поэтому psycopg отправляет файл простым
    # запросом и PostgreSQL выполняет все операторы за один вызов.
    try:
        conn.execute(script)
    except psycopg.OperationalError as exc:
        fail(
            f"соединение с базой потеряно при применении {path.name}: {exc}\n"
            "       Проверьте, что сервер PostgreSQL работает и не перезапускался,\n"
            "       затем запустите скрипт ещё раз."
        )
    except psycopg.Error as exc:
        fail(f"ошибка применения схемы {path.name}: {exc}")

    after = table_names(conn)
    created = sorted(after - before)
    existed = sorted(before.intersection(expected_tables))

    print(f"{path.name}: применён")
    if created:
        print(f"  созданы таблицы: {', '.join(created)}")
    if existed:
        print(f"  уже существовали: {', '.join(existed)}")


def verify(
    conn: psycopg.Connection,
    expected_tables: tuple[str, ...] = EXPECTED_TABLES,
) -> None:
    """Проверяет, что после выполнения SQL на месте все ожидаемые таблицы."""
    present = table_names(conn)
    missing = [name for name in expected_tables if name not in present]
    if missing:
        fail(f"после выполнения SQL не созданы таблицы: {', '.join(missing)}")
    print(f"Проверка: все {len(expected_tables)} таблиц на месте")


def report_connection_error(exc: psycopg.Error, dsn: str, name: str) -> None:
    """Понятное сообщение для ошибки подключения к рабочей базе.

    Отдельно подсказываем про --create-db: у ошибок соединения psycopg
    не заполняет sqlstate, поэтому спрашиваем pg_database напрямую.
    """
    try:
        with psycopg.connect(admin_dsn(dsn), autocommit=True) as admin_conn:
            missing = not database_exists(admin_conn, name)
    except psycopg.Error:
        missing = False  # служебная база тоже недоступна, причина другая

    if missing:
        fail(
            f"базы {name} не существует.\n"
            "       Создайте её командой: python scripts/init_db.py --create-db"
        )
    fail(f"не удалось подключиться к базе {name}: {exc}")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Создаёт таблицы учебного магазина ShapeDrift в PostgreSQL."
    )
    parser.add_argument(
        "--create-db",
        action="store_true",
        help="создать базу из DATABASE_URL, если её ещё нет",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    # На Windows консоль по умолчанию не в UTF-8, а сообщения на русском.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    args = parse_args(argv)
    dsn = load_database_url()
    name = database_name(dsn)

    if args.create_db:
        create_database(dsn)

    # Фазы разделены намеренно: разорванное соединение посреди SQL не должно
    # выглядеть как «не удалось подключиться» — это разные проблемы и разные
    # подсказки пользователю.
    try:
        conn = psycopg.connect(dsn)
    except psycopg.Error as exc:
        report_connection_error(exc, dsn, name)

    try:
        with conn:
            print(f"Подключение к базе {name}: установлено")
            sql_files = list(SQL_FILES)
            expected_tables = EXPECTED_TABLES
            if config.PAYMENTS_ENABLED:
                print(
                    "Оплата включена (PAYMENTS_ENABLED=true): "
                    "применяю payments_schema.sql"
                )
                sql_files.append(PAYMENTS_SQL_FILE)
                expected_tables = EXPECTED_TABLES + PAYMENTS_TABLES
            else:
                print(
                    "Оплата выключена (PAYMENTS_ENABLED=false): "
                    "таблица payments не создаётся"
                )
            for filename, tables in sql_files:
                apply_sql_file(conn, filename, tables)
            verify(conn, expected_tables)
    except psycopg.OperationalError as exc:
        # Соединение оборвалось уже после успешного подключения.
        fail(
            f"соединение с базой {name} потеряно при применении схемы: {exc}\n"
            "       Проверьте, что сервер PostgreSQL работает и не перезапускался."
        )
    except psycopg.Error as exc:
        fail(f"ошибка применения схемы к базе {name}: {exc}")

    print(f"База {name}: таблицы готовы")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
