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


def test_returns_page_discloses_request_flow_is_not_implemented() -> None:
    response = client.get("/legal/returns")

    assert response.status_code == 200
    assert "подать заявку на возврат" in response.text.lower()
    assert "эти функции не реализованы" in response.text.lower()
    assert "Откройте заказ в разделе" not in response.text


def test_terms_page_does_not_claim_customer_contact_channel() -> None:
    response = client.get("/legal/terms")

    assert response.status_code == 200
    assert "заявки и контакты не реализованы" in response.text.lower()
    assert "связаться с мастерской можно со страницы заказа или через кабинет" not in response.text.lower()


def test_privacy_page_does_not_claim_data_request_channel_or_blanket_nondisclosure() -> None:
    response = client.get("/legal/privacy")

    assert response.status_code == 200
    assert "запросы на доступ к данным, их исправление или удаление" in response.text.lower()
    assert "не реализованы" in response.text.lower()
    assert "не передаём третьим лицам" not in response.text.lower()
    assert "отзыв согласия и контакты не реализованы" in response.text.lower()


def test_timetables_and_processes_are_labeled_as_hypothetical_examples() -> None:
    for path in ("/legal/returns", "/legal/terms", "/legal/delivery"):
        response = client.get(path)

        assert response.status_code == 200
        assert "условные учебные примеры" in response.text.lower(), path
        assert "не реальные обязательства проекта" in response.text.lower(), path
