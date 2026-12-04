#!/usr/bin/env python3
"""Opt-in демонстрационное наполнение каталога ShapeDrift.

Скрипт добавлен вручную и не вызывается при старте приложения: никакого
автосида нет. Он добавляет три реальных изделия ShapeDrift — геометрический
стакан для ручек, органайзер для кабеля и держатель наушников — вместе с
вариантами «материал × цвет» и остатками.

Запуск из корня проекта:

    python scripts/seed_demo.py

DATABASE_URL читается из .env (backend.config). Фотографии скрипт не создаёт
и не скачивает: картинки кладутся отдельно в frontend/static/demo под именами
pen-pot.webp, cable-organizer.webp и headphone-stand.webp. Значение
products.photo — относительный путь demo/<файл>.webp, абсолютных локальных
путей в базе нет.

Свойства:

    * re-run safe: повторный запуск ничего не дублирует;
    * независимость: товар ищется по SKU, существующий товар с тем же SKU
      не перезаписывается, его остатки и фото не меняются;
    * чужие данные не затрагиваются: другие товары, их остатки, корзины и
      ранее созданные заказы скрипт только читает;
    * одна транзакция: сбой в середине откатывает все вставки целиком;
    * opt-in: без явного запуска в базе ничего не появляется.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterable

from psycopg import Connection

# Корень проекта определяется от файла, поэтому скрипт работает из любого
# текущего каталога. Корень нужен в sys.path до импорта backend.
BASE_DIR = Path(__file__).resolve().parents[1]
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from backend.database import connection  # noqa: E402

# Бренд демонстрационных изделий и их категория в витрине.
BRAND = "ShapeDrift"
CATEGORY = "Для стола"

# Каталог статики с демонстрационными фотографиями. Скрипт его не создаёт.
DEMO_PHOTO_DIR = BASE_DIR / "frontend" / "static" / "demo"


@dataclass(frozen=True)
class DemoVariant:
    """Вариант демонстрационного изделия: материал, цвет и остаток."""

    material: str
    color: str
    stock: int


@dataclass(frozen=True)
class DemoProduct:
    """Описание демонстрационного изделия для вставки в products."""

    sku: str
    name: str
    name_en: str
    description: str
    description_en: str
    category: str
    price: Decimal
    photo: str
    variants: tuple[DemoVariant, ...]


DEMO_PRODUCTS: tuple[DemoProduct, ...] = (
    DemoProduct(
        sku="DEMO-PEN-POT",
        name="Геометрический стакан для ручек",
        name_en="Geometric pen pot",
        description=(
            "Стакан с гранёными стенками под ручки, карандаши и маркеры. "
            "Печатается без поддержек, устойчиво стоит на столе."
        ),
        description_en=(
            "Faceted pen pot for pens, pencils and markers. Prints without "
            "supports and sits steady on a desk."
        ),
        category=CATEGORY,
        price=Decimal("690.00"),
        photo="demo/pen-pot.webp",
        variants=(
            DemoVariant("PLA", "графит", 8),
            DemoVariant("PLA", "белый", 6),
            DemoVariant("PETG", "прозрачный", 4),
        ),
    ),
    DemoProduct(
        sku="DEMO-CABLE-ORGANIZER",
        name="Органайзер для кабеля",
        name_en="Cable organizer",
        description=(
            "Настольный держатель с прорезями для зарядных и USB-кабелей: "
            "не даёт им соскальзывать со стола и путаться."
        ),
        description_en=(
            "Desk holder with slots for charging and USB cables so they stop "
            "sliding off the desk and tangling."
        ),
        category=CATEGORY,
        price=Decimal("490.00"),
        photo="demo/cable-organizer.webp",
        variants=(
            DemoVariant("PLA", "чёрный", 10),
            DemoVariant("PETG", "серый", 5),
        ),
    ),
    DemoProduct(
        sku="DEMO-HEADPHONE-STAND",
        name="Держатель наушников",
        name_en="Headphone stand",
        description=(
            "Подставка для полноразмерных наушников с широким основанием. "
            "Держит форму оголовья и освобождает место на столе."
        ),
        description_en=(
            "Full-size headphone stand with a wide base. Keeps the headband "
            "shape and frees up desk space."
        ),
        category=CATEGORY,
        price=Decimal("1290.00"),
        photo="demo/headphone-stand.webp",
        variants=(
            DemoVariant("PLA", "графит", 3),
            DemoVariant("PETG", "белый", 2),
        ),
    ),
)

_INSERT_PRODUCT_SQL = """
INSERT INTO products
    (name, name_en, description, description_en, category, brand,
     sku, price, photo, is_published)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, TRUE)
ON CONFLICT (sku) DO NOTHING
RETURNING id
"""

_INSERT_VARIANT_SQL = """
INSERT INTO product_variants (product_id, material, color, stock)
VALUES (%s, %s, %s, %s)
ON CONFLICT (product_id, material, color) DO NOTHING
"""


def _row_id(row: Any) -> int:
    """Достать id из строки RETURNING при dict_row и обычном кортеже."""
    if isinstance(row, dict):
        return int(row["id"])
    return int(row[0])


def seed_demo(
    conn: Connection,
    items: Iterable[DemoProduct] = DEMO_PRODUCTS,
) -> dict[str, Any]:
    """Добавить отсутствующие демо-изделия и вернуть отчёт о работе.

    Все вставки выполняются одной транзакцией: либо появляются все
    недостающие товары с вариантами, либо (при ошибке) не появляется ничего.

    Товар, у которого уже есть такой SKU, пропускается целиком — скрипт не
    меняет ни его поля, ни остатки вариантов. Поэтому повторный запуск ничего
    не дублирует, а чужие записи и заказы остаются нетронутыми.

    ``items`` — параметр для тестов; по умолчанию используются DEMO_PRODUCTS.
    """
    created: list[str] = []
    skipped: list[str] = []
    variants_created = 0

    with conn.transaction():
        for item in items:
            with conn.cursor() as cur:
                cur.execute(
                    _INSERT_PRODUCT_SQL,
                    (
                        item.name,
                        item.name_en,
                        item.description,
                        item.description_en,
                        item.category,
                        BRAND,
                        item.sku,
                        item.price,
                        item.photo,
                    ),
                )
                row = cur.fetchone()

            if row is None:
                # SKU уже занят (демо-товар из прошлого запуска или чужой
                # товар) — не трогаем запись и связанные с ней остатки.
                skipped.append(item.sku)
                continue

            product_id = _row_id(row)
            with conn.cursor() as cur:
                for variant in item.variants:
                    cur.execute(
                        _INSERT_VARIANT_SQL,
                        (product_id, variant.material, variant.color, variant.stock),
                    )
                    variants_created += cur.rowcount

            created.append(item.sku)

    return {
        "products_created": created,
        "products_skipped": skipped,
        "variants_created": variants_created,
    }


def _missing_photo_names() -> list[str]:
    """Относительные пути demo-картинок, которых ещё нет на диске."""
    missing: list[str] = []
    for item in DEMO_PRODUCTS:
        name = item.photo[len("demo/"):]
        if not (DEMO_PHOTO_DIR / name).is_file():
            missing.append(item.photo)
    return missing


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Добавить в каталог три демонстрационных изделия ShapeDrift. "
            "Повторный запуск безопасен и ничего не перезаписывает."
        )
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    # На Windows консоль по умолчанию не в UTF-8, а сообщения на русском.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    parse_args(argv)

    try:
        with connection() as conn:
            result = seed_demo(conn)
    except RuntimeError as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 — понятное сообщение вместо стека
        print(f"Ошибка наполнения: {exc}", file=sys.stderr)
        return 1

    for sku in result["products_created"]:
        print(f"добавлен товар: {sku}")
    for sku in result["products_skipped"]:
        print(f"уже существует, пропущен: {sku}")
    print(
        f"Итог: товаров добавлено {len(result['products_created'])}, "
        f"пропущено {len(result['products_skipped'])}, "
        f"вариантов добавлено {result['variants_created']}."
    )

    missing = _missing_photo_names()
    if missing:
        # Картинки готовятся отдельно; это предупреждение, а не ошибка.
        print(
            "Внимание: нет файлов фотографий "
            + ", ".join(missing)
            + ". Положите их в frontend/static/demo/.",
            file=sys.stderr,
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
