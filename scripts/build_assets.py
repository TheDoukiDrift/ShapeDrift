#!/usr/bin/env python3
"""Сборка фронтенд-ассетов: Tailwind CSS 4 из input.css -> app.css.

Запуск:  python scripts/build_assets.py

Берёт локальный бинарник tools/tailwindcss (4.3.3, кладётся вручную, см.
README/методичку). Если его нет или он не запускается — падает на
`npx @tailwindcss/cli@4.3.3`. Все пути считаются от расположения этого файла,
поэтому скрипт можно вызывать из любого каталога.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INPUT = ROOT / "frontend" / "static" / "css" / "input.css"
OUTPUT = ROOT / "frontend" / "static" / "css" / "app.css"
LOCAL_CLI = ROOT / "tools" / "tailwindcss"
TAILWIND_VERSION = "4.3.3"


def _build_command() -> list[str]:
    """Локальный бинарник, иначе npx. Возвращает готовую команду сборки."""
    if LOCAL_CLI.is_file():
        try:
            probe = subprocess.run(
                [str(LOCAL_CLI), "--help"],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if probe.returncode == 0:
                print(f"[build] Tailwind CLI: {LOCAL_CLI} (локальный бинарник)")
                return [str(LOCAL_CLI)]
            print(f"[build] локальный бинарник не запускается (exit {probe.returncode}), "
                  f"переход на npx", file=sys.stderr)
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"[build] локальный бинарник не запускается ({exc}), переход на npx",
                  file=sys.stderr)
    else:
        print(f"[build] {LOCAL_CLI} отсутствует, переход на npx", file=sys.stderr)

    if shutil.which("npx") is None:
        sys.exit("[build] ОШИБКА: нет ни tools/tailwindcss, ни npx")

    print(f"[build] Tailwind CLI: npx @tailwindcss/cli@{TAILWIND_VERSION}")
    return ["npx", "--yes", f"@tailwindcss/cli@{TAILWIND_VERSION}"]


def main() -> int:
    if not INPUT.is_file():
        print(f"[build] ОШИБКА: нет входного файла {INPUT}", file=sys.stderr)
        return 1

    cli = _build_command()
    cmd = [
        *cli,
        "--input", str(INPUT),
        "--output", str(OUTPUT),
        "--minify",
    ]
    print(f"[build] вход:  {INPUT.relative_to(ROOT)}")
    print(f"[build] выход: {OUTPUT.relative_to(ROOT)}")
    print(f"[build] команда: {' '.join(cmd)}")

    result = subprocess.run(cmd, cwd=ROOT)
    if result.returncode != 0:
        print(f"[build] ОШИБКА: сборка завершилась с кодом {result.returncode}",
              file=sys.stderr)
        return result.returncode

    if not OUTPUT.is_file() or OUTPUT.stat().st_size == 0:
        print("[build] ОШИБКА: app.css не создан или пуст", file=sys.stderr)
        return 1

    size_kb = OUTPUT.stat().st_size / 1024
    print(f"[build] готово: {OUTPUT.relative_to(ROOT)} — {size_kb:.1f} КБ")
    return 0


if __name__ == "__main__":
    sys.exit(main())
