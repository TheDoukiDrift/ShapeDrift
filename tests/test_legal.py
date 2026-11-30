"""Тесты юридических страниц, ссылок в подвале и ключей словарей.

Страницы документов не ходят в базу: маршруты только отдают шаблон,
поэтому набор работает и на машине без PostgreSQL.
"""

from __future__ import annotations

from fastapi.testclient import TestClient

import backend.main as main
from backend.i18n import SUPPORTED, load_translations

client = TestClient(main.app)

# URL → ожидаемый заголовок h1 при языке по умолчанию (ru).
LEGAL_PAGES = [
    ("/legal/terms", "Условия заказа"),
    ("/legal/seller", "Сведения о продавце"),
    ("/legal/delivery", "Доставка"),
    ("/legal/returns", "Возврат"),
    ("/legal/privacy", "Персональные данные"),
    ("/legal/cookies", "Файлы cookie"),
]


def test_all_legal_pages_render() -> None:
    """Каждая страница отвечает 200 и содержит свой заголовок."""
    for path, heading in LEGAL_PAGES:
        response = client.get(path)

        assert response.status_code == 200, path
        assert heading in response.text, path


def test_legal_pages_link_back_to_catalog() -> None:
    """Со страницы документа можно вернуться в каталог."""
    for path, _ in LEGAL_PAGES:
        response = client.get(path)

        assert response.status_code == 200, path
        assert "Назад в каталог" in response.text, path
        assert 'href="/"' in response.text, path


def test_footer_contains_all_legal_links() -> None:
    """Подвал на любой странице ссылается на все шесть документов."""
    response = client.get("/")

    assert response.status_code == 200
    for path, _ in LEGAL_PAGES:
        assert f'href="{path}"' in response.text, path


def test_legal_locale_keys_match() -> None:
    """Набор ключей ru и en совпадает, включая раздел legal.*."""
    dictionaries = {lang: load_translations(lang) for lang in SUPPORTED}

    assert set(dictionaries["ru"]) == set(dictionaries["en"])

    legal_ru = {key for key in dictionaries["ru"] if key.startswith("legal.")}
    legal_en = {key for key in dictionaries["en"] if key.startswith("legal.")}

    assert legal_ru == legal_en
    assert legal_ru, "в словарях нет ключей legal.*"
    # Названия всех шести разделов должны быть переведены.
    for key in (
        "legal.heading",
        "legal.terms",
        "legal.seller",
        "legal.delivery",
        "legal.returns",
        "legal.privacy",
        "legal.cookies",
        "legal.back_to_catalog",
    ):
        assert key in legal_ru, key
        assert dictionaries["en"][key], key
