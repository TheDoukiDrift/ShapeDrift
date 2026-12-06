#!/usr/bin/env python3
"""Удалить файлы STL из просроченных гостевых корзин, не трогая заказы."""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.database import connection  # noqa: E402
from backend.stl_orders import prune_expired_guests  # noqa: E402


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Подтвердить удаление")
    if not parser.parse_args().apply:
        parser.exit(message="Укажите --apply, чтобы удалить просроченные гостевые файлы.\n")
    with connection() as conn:
        removed = prune_expired_guests(conn)
    print(f"Удалено гостевых STL: {removed}")
