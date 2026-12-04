"""Тесты выбора языка, словарей и подстановок.

FastAPI-приложение не поднимается: запрос собирается вручную через
``starlette.requests.Request``, поэтому тесты не зависят от базы и статики.
"""

from __future__ import annotations

import pytest
from fastapi import Response
from starlette.requests import Request

import backend.i18n as i18n
from backend.i18n import (
    DEFAULT_LANGUAGE,
    SUPPORTED,
    load_translations,
    resolve_language,
    set_language_cookie,
    t,
)


def make_request(headers: dict[str, str] | None = None) -> Request:
    """Собирает GET-запрос с заданными заголовками (включая cookie)."""
    raw_headers = [
        (name.lower().encode("latin-1"), value.encode("latin-1"))
        for name, value in (headers or {}).items()
    ]
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "headers": raw_headers,
        }
    )


# --------------------------------------------------------------------------
# resolve_language: cookie → Accept-Language → ru
# --------------------------------------------------------------------------


def test_cookie_wins_over_accept_language() -> None:
    request = make_request(
        {"cookie": "language=en", "accept-language": "ru-RU,ru;q=0.9"}
    )

    assert resolve_language(request) == "en"


def test_cookie_with_region_maps_to_supported_language() -> None:
    request = make_request({"cookie": "language=en-GB"})

    assert resolve_language(request) == "en"


def test_unknown_cookie_falls_back_to_header() -> None:
    request = make_request(
        {"cookie": "language=de", "accept-language": "en-US,en;q=0.9,ru;q=0.8"}
    )

    assert resolve_language(request) == "en"


def test_accept_language_respects_quality_order() -> None:
    request = make_request({"accept-language": "en-US,en;q=0.9,ru;q=0.8"})

    assert resolve_language(request) == "en"


def test_accept_language_russian_first() -> None:
    request = make_request({"accept-language": "ru-RU,ru;q=0.9,en;q=0.8"})

    assert resolve_language(request) == "ru"


def test_accept_language_quality_beats_position() -> None:
    request = make_request({"accept-language": "ru;q=0.5,en;q=0.9"})

    assert resolve_language(request) == "en"


def test_unsupported_header_falls_back_to_russian() -> None:
    request = make_request({"accept-language": "de-DE,fr;q=0.8"})

    assert resolve_language(request) == DEFAULT_LANGUAGE == "ru"


def test_no_hints_defaults_to_russian() -> None:
    assert resolve_language(make_request()) == "ru"


# --------------------------------------------------------------------------
# t: перевод, подстановки, отсутствующий ключ
# --------------------------------------------------------------------------


def test_translation_returns_russian_and_english_text() -> None:
    assert t("ru", "nav.catalog") == "Каталог"
    assert t("en", "nav.catalog") == "Catalog"


def test_translation_substitutes_placeholders() -> None:
    assert t("ru", "catalog.results_count", count=7) == "Найдено: 7"
    assert t("en", "catalog.results_count", count=7) == "Found: 7"


def test_missing_key_returns_key_itself() -> None:
    assert t("ru", "no.such.key") == "no.such.key"


def test_unknown_language_uses_default_dictionary() -> None:
    assert t("de", "nav.catalog") == "Каталог"


# --------------------------------------------------------------------------
# Словари
# --------------------------------------------------------------------------


def test_translations_are_cached() -> None:
    assert load_translations("ru") is load_translations("ru")


def test_unsupported_language_raises() -> None:
    with pytest.raises(ValueError):
        load_translations("de")


def test_russian_and_english_have_same_keys() -> None:
    ru = load_translations("ru")
    en = load_translations("en")

    assert set(ru) == set(en)
    assert len(ru) >= 16
    assert all(key.count(".") >= 1 for key in ru)


def test_placeholder_names_match_across_dictionaries() -> None:
    ru = load_translations("ru")
    en = load_translations("en")

    for key in ru:
        assert i18n._placeholders(ru[key]) == i18n._placeholders(en[key])


def test_all_values_are_non_empty() -> None:
    for lang in SUPPORTED:
        assert all(value.strip() for value in load_translations(lang).values())


# --------------------------------------------------------------------------
# set_language_cookie
# --------------------------------------------------------------------------


def test_set_language_cookie_attributes() -> None:
    response = Response()
    set_language_cookie(response, "en")

    header = response.headers["set-cookie"]
    assert header.startswith("language=en")
    assert "Max-Age=31536000" in header
    assert "HttpOnly" in header
    assert "SameSite=lax" in header
    assert "Path=/" in header


def test_set_language_cookie_rejects_unknown_language() -> None:
    with pytest.raises(ValueError):
        set_language_cookie(Response(), "de")


def test_language_form_sets_cookie_and_persists_on_next_page() -> None:
    from fastapi.testclient import TestClient
    import backend.main as main

    client = TestClient(main.app)
    page = client.get("/", headers={"accept-language": "ru"})
    assert 'lang="ru"' in page.text
    assert 'name="lang" value="en"' in page.text
    token = page.text.split('name="csrf_token" value="', 1)[1].split('"', 1)[0]

    response = client.post(
        "/language", data={"lang": "en", "csrf_token": token},
        headers={"referer": "http://testserver/"}, follow_redirects=True,
    )
    assert response.status_code == 200
    assert client.cookies.get("language") == "en"
    assert 'lang="en"' in response.text
    assert "Sign in" in response.text


def test_language_form_requires_csrf() -> None:
    from fastapi.testclient import TestClient
    import backend.main as main

    response = TestClient(main.app).post("/language", data={"lang": "en"})
    assert response.status_code == 403


def test_customer_logout_form_is_present_for_signed_in_user(monkeypatch) -> None:
    from fastapi.testclient import TestClient
    import backend.main as main
    from backend import security

    # Значок корзины для подписанного сеанса пошёл бы в базу; тест про
    # форму выхода, поэтому соединение запрещено, а витрина переживает
    # недоступную базу так же, как в жизни (db_error).
    def no_database(*_args, **_kwargs):
        raise RuntimeError("тест без базы")

    monkeypatch.setattr(main, "connection", no_database)

    client = TestClient(main.app)
    client.cookies.set(
        security.SESSION_COOKIE_NAME,
        security.sign_payload({"uid": 17, "role": "customer"}),
    )
    response = client.get("/")
    assert 'action="/logout"' in response.text
    assert 'name="csrf_token"' in response.text


def test_catalog_renders_english_name_and_russian_name_fallback(monkeypatch) -> None:
    from contextlib import contextmanager
    from fastapi.testclient import TestClient
    import backend.main as main

    @contextmanager
    def fake_connection():
        yield object()

    monkeypatch.setattr(main, "connection", fake_connection)
    monkeypatch.setattr(
        main.catalog,
        "list_products",
        lambda *_args, **_kwargs: [
            {"id": 1, "name": "Русское имя", "name_en": "English name",
             "sku": "A1", "category": "Украшения", "brand": None,
             "price_min": 1, "price_max": 1, "photo": None},
            {"id": 2, "name": "Резервное имя", "name_en": None,
             "sku": "A2", "category": "Украшения", "brand": None,
             "price_min": 1, "price_max": 1, "photo": None},
        ],
    )
    monkeypatch.setattr(
        main.catalog, "list_filters",
        lambda *_args: {"categories": [], "materials": []},
    )
    client = TestClient(main.app)
    client.cookies.set("language", "en")

    response = client.get("/")

    assert "English name" in response.text
    assert "Резервное имя" in response.text
    assert "Русское имя" not in response.text


@pytest.mark.parametrize("path", ["/login", "/legal/terms"])
def test_content_language_header_matches_rendered_storefront_language(path) -> None:
    """Content-Language отражает фактический язык витрины, а не всегда ru."""
    from fastapi.testclient import TestClient
    import backend.main as main

    client = TestClient(main.app)
    russian = client.get(path)
    assert russian.status_code == 200
    assert russian.headers["content-language"] == "ru"
    assert 'lang="ru"' in russian.text

    client.cookies.set("language", "en")
    english = client.get(path)
    assert english.status_code == 200
    assert english.headers["content-language"] == "en"
    assert 'lang="en"' in english.text

    # Accept-Language тоже выбирает язык, если cookie ещё нет.
    fresh = TestClient(main.app)
    from_header = fresh.get(path, headers={"accept-language": "en-US,en;q=0.9"})
    assert from_header.headers["content-language"] == "en"


def test_product_renders_english_name_and_description_with_russian_fallback(
    monkeypatch,
) -> None:
    from contextlib import contextmanager
    from fastapi.testclient import TestClient
    import backend.main as main

    @contextmanager
    def fake_connection():
        yield object()

    monkeypatch.setattr(main, "connection", fake_connection)
    monkeypatch.setattr(
        main.catalog,
        "get_product",
        lambda *_args: {
            "id": 1, "name": "Русское имя", "name_en": "English name",
            "description": "Русское описание", "description_en": "English description",
            "category": "Украшения", "brand": None, "sku": "A1",
            "price": 1, "photo": None, "variants": [],
        },
    )
    client = TestClient(main.app)
    client.cookies.set("language", "en")
    response = client.get("/products/1")

    assert "English name" in response.text
    assert "English description" in response.text
    assert "Русское описание" not in response.text

    monkeypatch.setattr(
        main.catalog,
        "get_product",
        lambda *_args: {
            "id": 1, "name": "Русское имя", "name_en": None,
            "description": "Русское описание", "description_en": None,
            "category": "Украшения", "brand": None, "sku": "A1",
            "price": 1, "photo": None, "variants": [],
        },
    )
    fallback = client.get("/products/1")
    assert "Русское имя" in fallback.text
    assert "Русское описание" in fallback.text
