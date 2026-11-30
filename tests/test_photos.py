"""Тесты конвейера фотографий (backend.photos).

Изображения генерируются в памяти через Pillow, поэтому тесты не зависят от
файлов проекта и сети. Сохранение подменяется на временный каталог в
/tmp/opencode, чтобы не засорять frontend/static/uploads.

Проверяется контракт process_photo:
    * JPEG/PNG/WebP принимаются, на выходе — .webp не длиннее 1600 px;
    * альфа PNG/WebP сохраняется;
    * EXIF-ориентация применяется (стороны меняются местами);
    * слишком большой файл, битые данные, чужое расширение и стороны вне
      32..4096 px дают ValueError с понятным текстом.
"""

from __future__ import annotations

import io
import shutil
import uuid
from pathlib import Path

import pytest
from PIL import Image

from backend import photos

TMP_ROOT = Path("/tmp/opencode")


@pytest.fixture()
def upload_dir(monkeypatch) -> Path:
    """Временный каталог загрузок в /tmp/opencode, удаляется после теста."""
    TMP_ROOT.mkdir(parents=True, exist_ok=True)
    target = TMP_ROOT / f"uploads-{uuid.uuid4().hex}"
    target.mkdir()
    monkeypatch.setattr(photos, "UPLOAD_DIR", target)
    try:
        yield target
    finally:
        shutil.rmtree(target, ignore_errors=True)


def _image_bytes(
    image: Image.Image, fmt: str, **save_kwargs
) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, format=fmt, **save_kwargs)
    return buffer.getvalue()


def test_jpeg_is_converted_and_downscaled(upload_dir: Path) -> None:
    data = _image_bytes(Image.new("RGB", (2000, 1000), (200, 40, 40)), "JPEG")

    stored = photos.process_photo(data, "photo.jpg")

    assert stored.endswith(".webp")
    assert (upload_dir / stored).is_file()
    with Image.open(upload_dir / stored) as result:
        assert result.format == "WEBP"
        assert max(result.size) == 1600
        assert result.size == (1600, 800)


def test_png_alpha_is_preserved(upload_dir: Path) -> None:
    image = Image.new("RGBA", (400, 300), (10, 20, 30, 255))
    image.putpixel((0, 0), (0, 0, 0, 0))
    data = _image_bytes(image, "PNG")

    stored = photos.process_photo(data, "vase.png")

    with Image.open(upload_dir / stored) as result:
        assert result.mode == "RGBA"
        assert result.getchannel("A").getextrema()[0] == 0


def test_webp_alpha_is_preserved(upload_dir: Path) -> None:
    image = Image.new("RGBA", (200, 200), (0, 0, 0, 0))
    data = _image_bytes(image, "WEBP", lossless=True)

    stored = photos.process_photo(data, "render.webp")

    assert stored.endswith(".webp")
    with Image.open(upload_dir / stored) as result:
        assert result.mode == "RGBA"
        assert result.getchannel("A").getextrema() == (0, 0)


def test_exif_orientation_is_applied(upload_dir: Path) -> None:
    image = Image.new("RGB", (200, 100), (0, 128, 255))
    exif = Image.Exif()
    exif[0x0112] = 6  # повернуть на 90° по часовой стрелке
    data = _image_bytes(image, "JPEG", exif=exif)

    stored = photos.process_photo(data, "rotated.jpg")

    with Image.open(upload_dir / stored) as result:
        assert result.size == (100, 200)


def test_two_uploads_get_unique_names(upload_dir: Path) -> None:
    data = _image_bytes(Image.new("RGB", (64, 64), (1, 2, 3)), "PNG")

    first = photos.process_photo(data, "a.png")
    second = photos.process_photo(data, "b.png")

    assert first != second


def test_file_over_limit_is_rejected(upload_dir: Path) -> None:
    oversized = b"\xff" * (photos.MAX_FILE_BYTES + 1)

    with pytest.raises(ValueError, match="5 МиБ"):
        photos.process_photo(oversized, "huge.jpg")


def test_wrong_extension_is_rejected(upload_dir: Path) -> None:
    data = _image_bytes(Image.new("RGB", (100, 100), (0, 0, 0)), "PNG")

    with pytest.raises(ValueError, match="JPEG, PNG и WebP"):
        photos.process_photo(data, "image.gif")


def test_broken_data_is_rejected(upload_dir: Path) -> None:
    with pytest.raises(ValueError, match="повреждён"):
        photos.process_photo(b"not really an image", "broken.png")


def test_too_small_dimensions_are_rejected(upload_dir: Path) -> None:
    data = _image_bytes(Image.new("RGB", (10, 10), (0, 0, 0)), "PNG")

    with pytest.raises(ValueError, match="32 до 4096"):
        photos.process_photo(data, "tiny.png")


def test_too_large_dimensions_are_rejected(upload_dir: Path) -> None:
    data = _image_bytes(Image.new("RGB", (4097, 64), (0, 0, 0)), "PNG")

    with pytest.raises(ValueError, match="32 до 4096"):
        photos.process_photo(data, "wide.png")
