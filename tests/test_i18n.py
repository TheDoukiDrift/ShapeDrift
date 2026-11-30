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
    assert len(ru) == 16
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
