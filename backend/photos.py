"""Приём и обработка фотографий товаров.

Модуль принимает байты загруженного файла и приводит изображение к единому
формату хранения: WebP с сохранением альфы. По методичке конвейер такой:
проверить расширение и размер файла, открыть картинку через Pillow, развернуть
её по EXIF, привести к RGB/RGBA, уменьшить до 1600 px по длинной стороне и
сохранить в frontend/static/uploads под случайным UUID-именем.

Контракт (имя — назначение):

    process_photo(data, filename) -> str
        Проверить и обработать загруженный файл. Возвращает имя сохранённого
        файла (без пути) в frontend/static/uploads. Любая проблема с входными
        данными поднимается как ValueError с понятным пользователю текстом.

Назначение модуля по методичке: не пускать в статику произвольные файлы и
хранить все фотографии товаров в одном формате — так каталог, карточка и
корзина отдают предсказуемые размеры и прозрачный фон без белых квадратов.
Внешние сервисы не используются: обработка целиком локальная.
"""

from __future__ import annotations

import io
import uuid
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError

# Путь считается от корня проекта, а не от текущего каталога: модуль одинаково
# работает при запуске из корня, из tests/ и из systemd-юнита.
PROJECT_ROOT = Path(__file__).resolve().parents[1]
UPLOAD_DIR = PROJECT_ROOT / "frontend" / "static" / "uploads"

# Ограничения загрузки. Расширения проверяются по имени файла до открытия:
# Pillow всё равно распознал бы формат по содержимому, но пользователю нужен
# понятный отказ ещё до чтения многомегабайтного файла.
ALLOWED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
MAX_FILE_BYTES = 5 * 1024 * 1024
MIN_DIMENSION = 32
MAX_DIMENSION = 4096
MAX_LONG_SIDE = 1600
WEBP_QUALITY = 85


def _has_alpha(image: Image.Image) -> bool:
    """Есть ли у картинки прозрачность, которую нужно сохранить в WebP."""
    return image.mode in {"RGBA", "LA", "PA"} or (
        image.mode == "P" and "transparency" in image.info
    )


def process_photo(data: bytes, filename: str) -> str:
    """Обработать загруженное изображение и сохранить его как WebP.

    Возвращает имя файла в frontend/static/uploads. ValueError поднимается,
    если расширение не поддерживается, файл больше 5 МиБ, картинка битая или
    её стороны выходят за пределы 32..4096 px.
    """
    suffix = Path(filename or "").suffix.lower()
    if suffix not in ALLOWED_EXTENSIONS:
        raise ValueError(
            "Поддерживаются только изображения JPEG, PNG и WebP"
        )

    if not data:
        raise ValueError("Файл пустой")

    if len(data) > MAX_FILE_BYTES:
        raise ValueError("Размер файла не должен превышать 5 МиБ")

    try:
        with Image.open(io.BytesIO(data)) as source:
            source.load()
            width, height = source.size
            if not (MIN_DIMENSION <= width <= MAX_DIMENSION) or not (
                MIN_DIMENSION <= height <= MAX_DIMENSION
            ):
                raise ValueError(
                    "Стороны изображения должны быть от 32 до 4096 px"
                )

            # Разворот по EXIF до конвертации: фото с телефона иначе ляжет
            # набок, а после transpose размеры уже соответствуют картинке.
            image = ImageOps.exif_transpose(source)

            if _has_alpha(image):
                image = image.convert("RGBA")
            else:
                image = image.convert("RGB")

            # thumbnail уменьшает только если картинка больше лимита и
            # сохраняет пропорции; LANCZOS даёт чистый край без «лестницы».
            image.thumbnail((MAX_LONG_SIDE, MAX_LONG_SIDE), Image.LANCZOS)

            UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
            stored_name = f"{uuid.uuid4().hex}.webp"
            target = UPLOAD_DIR / stored_name
            image.save(target, format="WEBP", quality=WEBP_QUALITY, method=6)
            return stored_name
    except ValueError:
        raise
    except UnidentifiedImageError as exc:
        raise ValueError("Файл не является изображением или повреждён") from exc
    except (OSError, Image.DecompressionBombError) as exc:
        raise ValueError("Не удалось прочитать изображение") from exc
