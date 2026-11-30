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
    text/html          -> Cache-Control: private, no-store

Для HTML выбран ``no-store``: страницы содержат CSRF-токен и корзину
покупателя, поэтому их нельзя отдавать из общего кэша. Юридические страницы
публичны, но и для них ``private, no-store`` допустим и проще одного правила.
"""

from __future__ import annotations

import hashlib
import threading
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "frontend" / "static"

STATIC_URL_PREFIX = "/static/"
VERSION_LENGTH = 12
IMMUTABLE_CACHE = "public, max-age=31536000, immutable"
HTML_CACHE = "private, no-store"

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


def add_cache_headers(request, response) -> None:
    """Проставить Cache-Control для статики с версией и для HTML."""
    if request.url.path.startswith(STATIC_URL_PREFIX):
        if request.query_params.get("v"):
            response.headers["Cache-Control"] = IMMUTABLE_CACHE
        return

    content_type = response.headers.get("content-type", "")
    if content_type.startswith("text/html"):
        response.headers["Cache-Control"] = HTML_CACHE


async def cache_middleware(request, call_next):
    """HTTP-middleware: заголовки кэширования для статики и HTML."""
    response = await call_next(request)
    add_cache_headers(request, response)
    return response
