"""Регресс: значения по умолчанию в форме /stl проходят нативную валидацию.

Браузер блокирует отправку формы, если значение не совпадает с сеткой
``step`` относительно ``min`` (HTML ``stepMismatch``). Шаблон отдаёт
``layer_height=0.2`` при ``min=0.08``: с шагом 0.05 это даёт 0.18/0.23,
поэтому штатная кнопка не могла отправить форму вовсе. Тест ловит это
без браузера — по атрибутам реально отрендеренной страницы.
"""

from __future__ import annotations

import re
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

pytest.importorskip("backend.stl_calc")

import backend.main as main  # noqa: E402 — импорт после проверки модуля


def _field(body: str, name: str) -> dict[str, str]:
    """Вытащить атрибуты одного input по name из HTML страницы."""
    match = re.search(r"<input\b[^>]*\bname=\"%s\"[^>]*>" % re.escape(name), body)
    assert match, f"input name={name} не найден"
    tag = match.group(0)
    attrs = dict(re.findall(r'([a-zA-Z_-]+)="([^"]*)"', tag))
    # Булевы атрибуты (required) идут без значения — отмечаем их отдельно.
    attrs["_tag"] = tag
    for flag in re.findall(r"\s([a-zA-Z_-]+)(?=[\s>/])", tag):
        attrs.setdefault(flag, "")
    return attrs


def _step_mismatch(value: Decimal, minimum: Decimal, step: Decimal) -> bool:
    """HTML stepMismatch: (value - min) должен делиться на step без остатка."""
    if step <= 0:
        return False
    return (value - minimum) % step != 0


@pytest.mark.parametrize("name", ["layer_height", "infill"])
def test_default_value_fits_step_grid(name: str) -> None:
    """Значение по умолчанию в пределах min/max и кратно step — иначе форма мертва."""
    client = TestClient(main.app)

    response = client.get("/stl")

    assert response.status_code == 200
    attrs = _field(response.text, name)

    assert attrs.get("type") == "number", attrs
    assert attrs.get("required") is not None, attrs

    value = Decimal(attrs["value"].replace(",", "."))
    minimum = Decimal(attrs.get("min", "0").replace(",", "."))
    maximum = Decimal(attrs["max"].replace(",", "."))
    step = Decimal(attrs["step"].replace(",", "."))

    assert minimum <= value <= Decimal(maximum), (name, attrs)
    assert not _step_mismatch(value, minimum, step), (
        f"{name}: value={value} min={minimum} step={step} — "
        "браузер сочтёт значение невалидным и заблокирует отправку"
    )


def test_stl_page_includes_scripts_block() -> None:
    """Блок scripts базового шаблона отрендерен: без него нет fetch-обработчика."""
    client = TestClient(main.app)

    response = client.get("/stl")

    assert response.status_code == 200
    body = response.text
    assert 'id="stl-form"' in body
    assert "addEventListener('submit'" in body.replace('"', "'")
    assert "new FormData(form)" in body
