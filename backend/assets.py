"""Версионирование статики и заголовки кэширования.

Браузер может держать файл из ``/static/`` в кэше год, только если URL
меняется вместе с содержимым файла. Для этого к адресу добавляется короткий
хеш содержимого: ``/static/css/app.css?v=1a2b3c4d5e6f``.

    asset_url("css/app.css") -> "/static/css/app.css?v=<12 hex>"

Хеш считается по SHA-256 содержимого файла и кэшируется по
``(путь, mtime, размер)``: повторные вызовы на каждом рендере не перечитывают
файл, а правка файла автоматически даёт новый URL. Если файла нет (например,
загрузка ещё не создана), возвращается обычный URL без ``?v=``.

Заголовки:

    /static/...?v=...  -> Cache-Control: public, max-age=31536000, immutable
    /static/...        -> Cache-Control: public, no-cache
    text/html          -> Cache-Control: private, no-store

Условные запросы (ETag/Last-Modified и 304 на ``If-None-Match``) уже
реализует Starlette StaticFiles; middleware их не дублирует, а только
сопровождает парным Cache-Control. ``no-cache`` у неверсионированного
адреса не запрещает хранить копию, но требует перепроверки: браузер
шлёт ``If-None-Match`` и получает дешёвый 304 вместо эвристического
кэша. Ошибочные ответы (404 и т. п.) не получают ни ``immutable``, ни
долгого срока: 404 с ``?v=`` иначе застрял бы в кэше на год.

Для HTML выбран ``no-store``: страницы содержат CSRF-токен и корзину
покупателя, поэтому их нельзя отдавать из общего кэша. Юридические страницы
публичны, но и для них ``private, no-store`` допустим и проще одного правила.
"""

from __future__ import annotations

import hashlib
import re
import threading
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "frontend" / "static"

STATIC_URL_PREFIX = "/static/"
VERSION_LENGTH = 12
IMMUTABLE_CACHE = "public, max-age=31536000, immutable"
REVALIDATE_CACHE = "public, no-cache"
HTML_CACHE = "private, no-store"

# Демонстрационные фотографии лежат в frontend/static/demo и указываются в
# products.photo относительным путём demo/<файл>.webp. Загруженные через
# админку файлы, как и раньше, — просто имя файла в frontend/static/uploads.
DEMO_PHOTO_PREFIX = "demo/"
_DEMO_PHOTO_RE = re.compile(r"^demo/[A-Za-z0-9][A-Za-z0-9._-]*$")

# Ключ — (относительный путь, mtime_ns, размер). Значение — полный hex-хеш.
_hash_cache: dict[tuple[str, int, int], str] = {}
_cache_lock = threading.Lock()


def _normalize(path: str) -> str | None:
    """Привести путь к виду ``css/app.css``; None — недопустимый путь."""
    rel = path.strip().lstrip("/")
    if rel.startswith("static/"):
        rel = rel[len("static/") :]
    parts = [part for part in rel.split("/") if part not in ("", ".")]
    if not parts or ".." in parts:
        return None
    return "/".join(parts)


def _file_hash(rel: str) -> str | None:
    """SHA-256 файла из STATIC_DIR с кэшем по (путь, mtime, размер)."""
    file_path = STATIC_DIR / rel
    try:
        stat = file_path.stat()
    except OSError:
        return None

    key = (rel, stat.st_mtime_ns, stat.st_size)
    with _cache_lock:
        cached = _hash_cache.get(key)
    if cached is not None:
        return cached

    digest = hashlib.sha256()
    try:
        with file_path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(64 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return None

    value = digest.hexdigest()
    with _cache_lock:
        _hash_cache[key] = value
    return value


def asset_url(path: str) -> str:
    """URL статического файла с версией содержимого в query-строке.

    ``path`` — путь относительно ``frontend/static`` (можно с ведущим
    ``/static/``). Для отсутствующего файла возвращается URL без ``?v=``.
    """
    rel = _normalize(path)
    if rel is None:
        return path if path.startswith("/") else STATIC_URL_PREFIX + path

    url = STATIC_URL_PREFIX + rel
    digest = _file_hash(rel)
    if digest is None:
        return url
    return f"{url}?v={digest[:VERSION_LENGTH]}"


def photo_url(photo: str | None) -> str:
    """URL фотографии товара для ``products.photo``.

    Поддерживаются два вида значений:

    * ``demo/<файл>.webp`` — демонстрационное изображение из
      ``frontend/static/demo`` (путь уже отсчитывается от статики);
    * имя файла загруженного фото — оно, как и раньше, отдаётся из
      ``frontend/static/uploads``.

    Любое значение вне ``demo/`` трактуется как имя загруженного файла:
    каталог и ``..`` отбрасываются, поэтому абсолютные пути и переходы на
    уровень выше не попадают в ссылку. Внутри ``demo/`` разрешён только
    безопасный относительный путь, иначе возвращается пустая строка.
    Схемы URL и ослабление ``photos.process_photo`` здесь не появляются.
    """
    value = (photo or "").strip()
    if not value:
        return ""

    if value.startswith(DEMO_PHOTO_PREFIX):
        if _DEMO_PHOTO_RE.match(value) is None:
            return ""
        return asset_url(value)

    name = value.replace("\\", "/").rsplit("/", 1)[-1]
    if name in {"", ".", ".."}:
        return ""
    return asset_url("uploads/" + name)


def _cacheable_static_status(status_code: int) -> bool:
    """Успешный ответ статики или 304 на условный запрос.

    Ошибки (404, 405) сюда не попадают: их нельзя помечать ``immutable``,
    иначе промах по адресу с ``?v=`` осел бы в кэше браузера на год.
    """
    return 200 <= status_code < 300 or status_code == 304


def add_cache_headers(request, response) -> None:
    """Проставить Cache-Control для статики с версией и для HTML."""
    if request.url.path.startswith(STATIC_URL_PREFIX):
        if _cacheable_static_status(response.status_code):
            if request.query_params.get("v"):
                response.headers["Cache-Control"] = IMMUTABLE_CACHE
            else:
                # ETag/304 уже даёт StaticFiles; no-cache лишь требует
                # перепроверки вместо эвристического срока жизни.
                response.headers["Cache-Control"] = REVALIDATE_CACHE
            return

    content_type = response.headers.get("content-type", "")
    if content_type.startswith("text/html"):
        response.headers["Cache-Control"] = HTML_CACHE


async def cache_middleware(request, call_next):
    """HTTP-middleware: заголовки кэширования для статики и HTML."""
    response = await call_next(request)
    add_cache_headers(request, response)
    return response
