"""Выбор языка интерфейса и словари переводов.

Модуль загружает frontend/locales/ru.json и en.json один раз при старте
процесса и сверяет набор ключей и имён подстановок. LanguageMiddleware
выбирает язык для каждого запроса по цепочке cookie → заголовок
Accept-Language → ru, не меняя язык соседних запросов. Функция t возвращает
текст по ключу, product_name и product_description выбирают русское или
английское поле товара из базы.

Назначение модуля по методичке: держать подписи интерфейса вне шаблонов,
чтобы правка ru.json меняла текст без изменения HTML и ключей.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from fastapi import Request, Response

BASE_DIR = Path(__file__).resolve().parent.parent
LOCALES_DIR = BASE_DIR / "frontend" / "locales"

SUPPORTED = ("ru", "en")
DEFAULT_LANGUAGE = "ru"

COOKIE_NAME = "language"
COOKIE_MAX_AGE = 365 * 24 * 60 * 60  # 365 дней

# Словари читаются с диска один раз за процесс и дальше отдаются из памяти.
_TRANSLATIONS: dict[str, dict[str, str]] = {}

_PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")


def load_translations(lang: str) -> dict[str, str]:
    """Читает и кэширует словарь языка ``lang`` (``ru`` или ``en``).

    Путь считается от корня проекта (``__file__``), а не от текущего каталога
    процесса, чтобы запуск через uvicorn из любого места находил файлы.
    """
    if lang not in SUPPORTED:
        raise ValueError(
            f"Неподдерживаемый язык {lang!r}; ожидался один из {SUPPORTED}"
        )

    cached = _TRANSLATIONS.get(lang)
    if cached is None:
        path = LOCALES_DIR / f"{lang}.json"
        with path.open(encoding="utf-8") as handle:
            data = json.load(handle)
        if not isinstance(data, dict):
            raise ValueError(f"{path} должен содержать JSON-объект ключ → текст")
        cached = {str(key): str(value) for key, value in data.items()}
        _TRANSLATIONS[lang] = cached
    return cached


def _placeholders(text: str) -> set[str]:
    return set(_PLACEHOLDER_RE.findall(text))


def validate_translations() -> None:
    """Сверяет наборы ключей и имён подстановок во всех словарях.

    Ошибка ``KeyError`` называет расхождение, чтобы его можно было сразу
    исправить в JSON: пропущенный ключ в шаблоне иначе всплыл бы только на
    странице.
    """
    dictionaries = {lang: load_translations(lang) for lang in SUPPORTED}
    base_lang = SUPPORTED[0]
    base = dictionaries[base_lang]

    for lang in SUPPORTED[1:]:
        other = dictionaries[lang]
        missing = sorted(set(base) - set(other))
        extra = sorted(set(other) - set(base))
        if missing or extra:
            raise KeyError(
                f"Наборы ключей {base_lang} и {lang} различаются: "
                f"нет в {lang}: {missing}; лишние в {lang}: {extra}"
            )

        for key, text in base.items():
            base_names = _placeholders(text)
            other_names = _placeholders(other[key])
            if base_names != other_names:
                raise KeyError(
                    f"Подстановки ключа {key!r} различаются: "
                    f"{base_lang}: {sorted(base_names)}; "
                    f"{lang}: {sorted(other_names)}"
                )


def _primary_subtag(tag: str) -> str | None:
    """``en-US`` → ``en``; возвращает язык, только если он поддерживается."""
    primary = tag.strip().lower().split("-")[0]
    return primary if primary in SUPPORTED else None


def _parse_accept_language(header: str) -> list[str]:
    """Разбирает ``Accept-Language`` в порядок предпочтений.

    ``en-US,en;q=0.9,ru;q=0.8`` → ``["en-US", "en", "ru"]``. Параметр ``q``
    задаёт относительный вес; записи с ``q=0`` неприемлемы и отбрасываются.
    При равном весе сохраняется порядок в заголовке.
    """
    entries: list[tuple[float, int, str]] = []
    for index, part in enumerate(header.split(",")):
        chunk = part.strip()
        if not chunk:
            continue

        tag, _, raw_params = chunk.partition(";")
        quality = 1.0
        for param in raw_params.split(";"):
            name, _, value = param.strip().partition("=")
            if name.strip().lower() == "q":
                try:
                    quality = float(value)
                except ValueError:
                    quality = 0.0

        tag = tag.strip()
        if tag and quality > 0:
            entries.append((-quality, index, tag))

    entries.sort()
    return [tag for _, _, tag in entries]


def resolve_language(request: Request) -> str:
    """Выбирает язык запроса: cookie → ``Accept-Language`` → русский.

    Ручной выбор в cookie имеет приоритет над настройками браузера. Язык
    с региональным вариантом (``en-GB``, ``ru-RU``) сопоставляется с
    поддерживаемым основным (``en``, ``ru``).
    """
    cookie_value = request.cookies.get(COOKIE_NAME)
    if cookie_value:
        from_cookie = _primary_subtag(cookie_value)
        if from_cookie is not None:
            return from_cookie

    header = request.headers.get("accept-language", "")
    for tag in _parse_accept_language(header):
        language = _primary_subtag(tag)
        if language is not None:
            return language

    return DEFAULT_LANGUAGE


def t(lang: str, key: str, **kwargs: Any) -> str:
    """Возвращает текст по ключу, подставляя ``{name}`` из ``kwargs``.

    Если перевода нет, возвращается сам ключ: страница не падает, а
    пропущенная подпись сразу видна. Неизвестный язык безопасно сводится к
    русскому.
    """
    if lang not in SUPPORTED:
        lang = DEFAULT_LANGUAGE

    text = load_translations(lang).get(key)
    if text is None:
        return key

    if kwargs:
        return text.format(**kwargs)
    return text


def set_language_cookie(response: Response, lang: str) -> None:
    """Запоминает ручной выбор языка на 365 дней.

    ``HttpOnly`` включён: язык читает только сервер, JavaScript cookie не
    нужен. ``SameSite=Lax`` не мешает обычным переходам внутри магазина.
    """
    if lang not in SUPPORTED:
        raise ValueError(
            f"Неподдерживаемый язык {lang!r}; ожидался один из {SUPPORTED}"
        )

    response.set_cookie(
        COOKIE_NAME,
        lang,
        max_age=COOKIE_MAX_AGE,
        httponly=True,
        samesite="lax",
        path="/",
    )


# Сверка словарей при старте процесса: расхождение ключей — ошибка сборки,
# а не сюрприз на странице.
validate_translations()
