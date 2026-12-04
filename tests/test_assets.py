"""Тесты версионирования статики (backend.assets).

Проверяется контракт:

    asset_url(path)   — /static/<path>?v=<12 hex> для существующего файла,
                        URL без ?v для отсутствующего, хеш стабилен и
                        меняется вместе с содержимым файла;
    middleware        — Cache-Control: immutable для /static/...?v= и
                        private, no-store для HTML.

Файлы создаются во временном каталоге (tmp_path), реальная статика проекта
не изменяется: тесты подменяют backend.assets.STATIC_DIR.
"""

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

import backend.main as main
from backend import assets

client = TestClient(main.app)

VERSION_RE = re.compile(r"^/static/(?P<path>[^?]+)\?v=(?P<hash>[0-9a-f]{12})$")


@pytest.fixture()
def static_dir(monkeypatch, tmp_path):
    """Временный STATIC_DIR и пустой кэш хешей на время теста."""
    monkeypatch.setattr(assets, "STATIC_DIR", tmp_path)
    monkeypatch.setattr(assets, "_hash_cache", {})
    return tmp_path


def test_asset_url_has_stable_content_hash(static_dir) -> None:
    target = static_dir / "css" / "app.css"
    target.parent.mkdir(parents=True)
    target.write_text("body { color: black; }", encoding="utf-8")

    first = assets.asset_url("css/app.css")
    second = assets.asset_url("css/app.css")

    assert first == second
    match = VERSION_RE.match(first)
    assert match is not None
    assert match.group("path") == "css/app.css"


def test_asset_url_changes_when_file_changes(static_dir) -> None:
    target = static_dir / "js" / "app.js"
    target.parent.mkdir(parents=True)
    target.write_text("console.log('one');", encoding="utf-8")
    before = assets.asset_url("js/app.js")

    # Содержимое другой длины: ключ кэша (mtime, size) заведомо изменится.
    target.write_text("console.log('two, and longer');", encoding="utf-8")
    after = assets.asset_url("js/app.js")

    assert before != after
    assert VERSION_RE.match(after) is not None


def test_asset_url_without_version_for_missing_file(static_dir) -> None:
    assert assets.asset_url("uploads/nope.webp") == "/static/uploads/nope.webp"


def test_photo_url_keeps_uploaded_files_in_uploads(static_dir) -> None:
    assert assets.photo_url("0f8a.webp") == "/static/uploads/0f8a.webp"


def test_photo_url_serves_demo_images_from_static_demo(static_dir) -> None:
    target = static_dir / "demo" / "pen-pot.webp"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"RIFF0000WEBP")

    url = assets.photo_url("demo/pen-pot.webp")

    match = VERSION_RE.match(url)
    assert match is not None
    assert match.group("path") == "demo/pen-pot.webp"


def test_photo_url_rejects_path_traversal_and_absolute_paths(static_dir) -> None:
    # Значение не из demo/ трактуется как имя загруженного файла: путь
    # обрезается до базового имени и остаётся внутри /static/uploads/.
    assert assets.photo_url("../../etc/passwd") == "/static/uploads/passwd"
    assert assets.photo_url("/etc/passwd") == "/static/uploads/passwd"
    # Выход из demo/ запрещён: такие значения не превращаются в ссылку.
    assert assets.photo_url("demo/../../secret.webp") == ""
    assert assets.photo_url("") == ""



def test_static_middleware_sets_immutable_cache_for_versioned_url() -> None:
    response = client.get("/static/css/app.css?v=abc123")

    assert response.status_code == 200
    assert (
        response.headers["cache-control"]
        == "public, max-age=31536000, immutable"
    )


def test_static_middleware_keeps_default_cache_for_unversioned_url() -> None:
    response = client.get("/static/css/app.css")

    assert response.status_code == 200
    assert "immutable" not in response.headers.get("cache-control", "")


def test_html_middleware_sets_no_store() -> None:
    response = client.get("/")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"
