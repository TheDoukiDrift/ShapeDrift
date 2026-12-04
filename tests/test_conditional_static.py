"""Условные запросы к реальной статике через локальный TestClient.

Starlette StaticFiles уже отдаёт ETag/Last-Modified и сам отвечает 304 на
``If-None-Match``, поэтому middleware не должно это дублировать. Здесь
фиксируется связка: успешный GET без ``?v`` получает ETag, повторный запрос
с этим ETag — 304, а Cache-Control остаётся парным (no-cache у обычного
адреса, immutable у версионированного). Ошибки статики не кэшируются как
immutable, HTML по-прежнему no-store.
"""

from __future__ import annotations

from fastapi.testclient import TestClient

import backend.main as main

client = TestClient(main.app)

STATIC_PATH = "/static/css/app.css"
VERSIONED_PATH = STATIC_PATH + "?v=deadbeefcafe"


def test_unversioned_static_revalidates_with_etag() -> None:
    first = client.get(STATIC_PATH)

    assert first.status_code == 200
    assert first.content
    etag = first.headers.get("etag")
    assert etag, "StaticFiles должен отдавать ETag"
    assert first.headers["cache-control"] == "public, no-cache"

    second = client.get(STATIC_PATH, headers={"If-None-Match": etag})

    # 304 готовит сам StaticFiles, а не middleware.
    assert second.status_code == 304
    assert second.content == b""
    assert second.headers.get("etag") == etag
    assert second.headers["cache-control"] == "public, no-cache"


def test_versioned_static_stays_immutable_and_revalidates() -> None:
    first = client.get(VERSIONED_PATH)

    assert first.status_code == 200
    etag = first.headers.get("etag")
    assert etag
    assert (
        first.headers["cache-control"]
        == "public, max-age=31536000, immutable"
    )

    second = client.get(VERSIONED_PATH, headers={"If-None-Match": etag})

    assert second.status_code == 304
    assert (
        second.headers["cache-control"]
        == "public, max-age=31536000, immutable"
    )


def test_missing_static_is_never_immutable() -> None:
    for url in ("/static/nope.css", "/static/nope.css?v=deadbeefcafe"):
        response = client.get(url)

        assert response.status_code == 404
        assert "immutable" not in response.headers.get("cache-control", "")


def test_html_keeps_no_store() -> None:
    response = client.get("/")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"
