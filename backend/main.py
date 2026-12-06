"""Точка входа FastAPI-приложения интернет-магазина ShapeDrift.

Фаза 1–2 — рабочие страницы каталога, корзины, входа покупателя, кабинета
с заказами и двухэтапного входа администратора. Маршруты только связывают
URL с модулями backend (catalog, guest_cart, admin_auth, i18n, security):
SQL живёт в доменных модулях, здесь — разбор формы, cookie и рендер.

Запуск: ``python -m backend.main`` (или ``uvicorn backend.main:app``).

Соглашения по cookie:
    session          — подписанный сеанс покупателя (security), {uid, role, _csrf}
    guest_cart       — подписанный идентификатор гостевой корзины, 8 часов
    admin_challenge  — подписанный токен выданного кода подтверждения
    admin_session    — подписанный идентификатор сеанса панели (sid)
    language         — выбранный язык интерфейса (i18n), 365 дней

Все POST-обработчики принимают :func:`backend.security.require_csrf` —
неверный или отсутствующий токен даёт 403 до выполнения бизнес-логики.
"""

from __future__ import annotations

import hmac
import re
import uuid
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import quote, urlparse

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from backend import (
    admin_auth,
    admin_catalog,
    assets,
    catalog,
    config,
    guest_cart,
    i18n,
    payments,
    photos,
    security,
    shop,
    stl_orders,
)
from backend.config import DATABASE_URL, HOST, PORT
from backend.database import connection, health_check

BASE_DIR = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = BASE_DIR / "frontend" / "templates"
STATIC_DIR = BASE_DIR / "frontend" / "static"

app = FastAPI(title="ShapeDrift")
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

# /static/css/app.css появится после сборки Tailwind (frontend/static/css).
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.middleware("http")
async def _cache_headers(request: Request, call_next):
    """Долгий immutable-кэш для /static/...?v= и no-store для HTML."""
    response = await call_next(request)
    assets.add_cache_headers(request, response)
    return response

# --- Константы учебной интеграции ------------------------------------------

# Учебный код входа покупателя: настоящая SMS не отправляется, поэтому
# для любого корректного телефона принимается одно и то же значение.
DEMO_SMS_CODE = "123456"

# Срок жизни cookie гостевой корзины совпадает с guest_carts.expires_at
# (8 часов, см. backend.guest_cart.GUEST_CART_TTL).
GUEST_CART_MAX_AGE = guest_cart.GUEST_CART_TTL

# Код подтверждения администратора живёт 5 минут; cookie чуть дольше, чтобы
# форма успевала доехать, а просроченный токен отсекал get_challenge.
ADMIN_CHALLENGE_COOKIE = "admin_challenge"
ADMIN_CHALLENGE_MAX_AGE = 6 * 60

# Сеанс панели управления — та же длина, что admin_sessions.expires_at.
ADMIN_SESSION_COOKIE = "admin_session"
ADMIN_SESSION_MAX_AGE = 8 * 60 * 60

# Подписи статусов заказа для списков кабинета и админки.
STATUS_LABELS = {
    "new": "Новый",
    "accepted": "Принят",
    "completed": "Выполнен",
    "rejected": "Отклонён",
    "cancelled": "Отменён",
}

# Допустимые переходы статуса для формы админки (совпадают с backend.shop).
# Используются и для проверки поля new_status, и для отрисовки списка.
STATUS_TRANSITIONS = {
    "new": ("accepted", "rejected", "cancelled"),
    "accepted": ("completed", "rejected", "cancelled"),
}

# Подписи статусов платежа (payments.status) для страницы заказа.
# demo — учебный режим без сети; остальные — статусы ЮKassa.
PAYMENT_STATUS_LABELS = {
    "demo": "Демонстрационный (учебный режим)",
    "pending": "Ожидает оплаты",
    "waiting_for_capture": "Ожидает подтверждения",
    "succeeded": "Оплачено",
    "canceled": "Отменена",
}

# Заголовок, которым ЮKassa (или стенд) подтверждает подлинность вебхука.
WEBHOOK_SECRET_HEADER = "X-Webhook-Secret"

# Плоский набор допустимых новых статусов из формы администратора.
ADMIN_STATUS_CHOICES = frozenset(
    status for targets in STATUS_TRANSITIONS.values() for status in targets
)

_PHONE_RE = re.compile(r"^\+7[0-9]{10}$")


def _money(value: Decimal | int | float | None) -> str:
    """Сумма с двумя знаками и неразрывным пробелом между разрядами."""
    if value is None:
        return "0,00"
    return f"{value:,.2f}".replace(",", "\u202f").replace(".", ",")


templates.env.filters["money"] = _money
# asset_url() доступна во всех шаблонах: {{ asset_url('css/app.css') }}.
templates.env.globals["asset_url"] = assets.asset_url
templates.env.globals["photo_url"] = assets.photo_url


# --- Общие помощники --------------------------------------------------------


def _lang(request: Request) -> str:
    return i18n.resolve_language(request)


def _session_payload(request: Request) -> dict:
    """Сеанс покупателя: словарь из cookie или пустой словарь."""
    return security.session_from_request(request) or {}


def _session_csrf(payload: dict) -> str:
    return security.ensure_csrf(payload)


def _template_context(
    request: Request, context: dict | None = None
) -> tuple[dict, dict, dict | None]:
    """Собрать общий контекст шаблона: язык, CSRF и подписи.

    Возвращает (контекст, payload, исходный сеанс). Один и тот же набор
    используется и полной страницей, и HTMX-фрагментом, поэтому токен формы
    в ответе всегда совпадает с cookie сеанса.
    """
    lang = _lang(request)
    existing = security.session_from_request(request)
    payload = dict(existing) if existing else {}
    csrf_token = _session_csrf(payload)

    ctx = {
        "lang": lang,
        "csrf_token": csrf_token,
        "t": lambda key, **kwargs: i18n.t(lang, key, **kwargs),
        "current_user": payload.get("uid"),
        "status_labels": STATUS_LABELS,
        # Учебный код показывается на форме входа: SMS не отправляется.
        "demo_code": DEMO_SMS_CODE,
    }
    if context:
        ctx.update(context)
    # Значок корзины на витрине: страница /cart и HTMX-фрагменты уже несут
    # готовый cart_count, поэтому повторный SQL не выполняется.
    if "cart_count" not in ctx:
        ctx["cart_count"] = _cart_badge_count(request, payload)
    if "points_balance" not in ctx:
        ctx["points_balance"] = _buyer_points(request, payload)
    return ctx, payload, existing


def _refresh_session_cookie(
    request: Request,
    response: Response,
    payload: dict,
    existing: dict | None,
    lang: str,
    status_code: int = 200,
) -> None:
    """Записать сеанс и язык, если их ещё нет в cookie запроса."""
    refresh_buyer_session = (
        bool(payload.get("uid")) and 200 <= status_code < 300
    )
    if (
        existing is None
        or security.CSRF_SESSION_KEY not in existing
        or refresh_buyer_session
    ):
        security.set_session_cookie(response, payload)

    # Язык: ручной выбор не перетираем, при первом визите фиксируем
    # определённый по браузеру, чтобы следующие страницы были теми же.
    if not request.cookies.get(i18n.COOKIE_NAME):
        i18n.set_language_cookie(response, lang)


def _render(
    request: Request,
    template_name: str,
    context: dict | None = None,
    status_code: int = 200,
):
    """Отрисовать шаблон с CSRF-токеном, языком и подписями.

    Если у запроса ещё нет сеанса или в нём нет ``_csrf``, cookie сеанса
    записывается вместе с ответом: иначе форма на странице получила бы
    токен, которого нет в cookie, и следующий POST вернул бы 403.
    """
    ctx, payload, existing = _template_context(request, context)

    response = templates.TemplateResponse(
        request, template_name, ctx, status_code=status_code
    )
    # Content-Language отражает фактический язык витрины (cookie →
    # Accept-Language → ru), который выбрал i18n для этого запроса.
    response.headers["Content-Language"] = ctx["lang"]

    _refresh_session_cookie(
        request, response, payload, existing, ctx["lang"], status_code
    )
    return response


def _render_partial(
    request: Request,
    template_names: list[str] | tuple[str, ...],
    context: dict | None = None,
    status_code: int = 200,
):
    """Отрисовать один или несколько фрагментов без каркаса base.html.

    Нужен HTMX-обработчикам корзины: основной partial и OOB-счётчик
    отдаются одним HTML-ответом, а cookie сеанса и языка сохраняются так
    же, как у полной страницы.
    """
    ctx, payload, existing = _template_context(request, context)
    html = "".join(
        templates.get_template(name).render(ctx) for name in template_names
    )
    response = HTMLResponse(content=html, status_code=status_code)
    response.headers["Content-Language"] = ctx["lang"]

    _refresh_session_cookie(
        request, response, payload, existing, ctx["lang"], status_code
    )
    return response


def _set_cookie(
    response: Response, name: str, value: str, max_age: int
) -> None:
    """Записать cookie с теми же защитными флагами, что у сеанса."""
    response.set_cookie(
        key=name,
        value=value,
        max_age=max_age,
        httponly=True,
        samesite=security.COOKIE_SAMESITE,
        secure=config.COOKIE_SECURE,
        path=security.COOKIE_PATH,
    )


def _set_signed_cookie(
    response: Response, name: str, payload: dict, max_age: int
) -> None:
    _set_cookie(response, name, security.sign_payload(payload, max_age=max_age), max_age)


def _delete_cookie(response: Response, name: str) -> None:
    response.delete_cookie(
        key=name,
        path=security.COOKIE_PATH,
        httponly=True,
        samesite=security.COOKIE_SAMESITE,
        secure=config.COOKIE_SECURE,
    )


def _guest_token(request: Request) -> str | None:
    """Подписанный токен гостевой корзины из cookie (без проверки записи)."""
    return request.cookies.get(guest_cart.GUEST_CART_COOKIE_NAME)


def _buyer_points(request: Request, payload: dict) -> int | None:
    """Баланс баллов для шапки витрины; None — считать нечего.

    Админка не показывает покупательскую шапку, поэтому её страницы не
    делают лишний запрос. Ошибка базы скрывает только число: страница и
    остальные элементы шапки должны оставаться рабочими.
    """
    uid = payload.get("uid")
    if not uid or request.url.path.startswith("/admin"):
        return None
    try:
        with connection() as conn:
            return _points_balance(conn, int(uid))
    except Exception:  # noqa: BLE001 — баланс не должен ломать витрину
        return None


def _cart_badge_count(request: Request, payload: dict) -> int | None:
    """Сколько единиц в корзине для значка в шапке витрины.

    Возвращает None, если считать нечего или нечем: нет ни сеанса
    покупателя, ни cookie гостевой корзины, гостевая cookie не подтверждает
    действующую запись либо база недоступна (значок просто скрыт, страница
    остаётся рабочей). GET никогда не создаёт корзину: для гостя
    используется find_guest_cart, а не ensure_guest_cart.

    Админка значок не показывает, поэтому её страницы не делают лишний
    запрос к корзине даже при наличии гостевой cookie в том же браузере.
    """
    if request.url.path.startswith("/admin"):
        return None

    uid = payload.get("uid")
    token = _guest_token(request)
    if not uid and not token:
        return None

    try:
        with connection() as conn:
            if uid:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT COALESCE(SUM(qty), 0) AS total "
                        "FROM cart_items WHERE user_id = %s",
                        (int(uid),),
                    )
                    row = cur.fetchone()
                return int(row["total"] or 0) + stl_orders.count(conn, uid=int(uid))

            cart_id = guest_cart.find_guest_cart(conn, token)
            if cart_id is None:
                return None
            return guest_cart.count_items(conn, cart_id) + stl_orders.count(conn, cart_id=cart_id)
    except Exception:  # noqa: BLE001 — значок не должен ломать витрину
        return None


def _product_label(row: dict, lang: str) -> str:
    """Название товара с учётом языка: name_en, если он есть."""
    if lang == "en" and row.get("name_en"):
        return row["name_en"]
    return row.get("product_name") or row.get("name") or ""


# --- Каталог ----------------------------------------------------------------


@app.get("/", name="index")
def catalog_index(
    request: Request,
    q: str | None = None,
    category: str | None = None,
    material: str | None = None,
):
    """Список опубликованных товаров с поиском и фильтрами.

    Недоступная база не должна превращать витрину в 500: показываем
    пустой каталог и сообщение о временной недоступности. Так главная
    страница остаётся открытой и на машине без PostgreSQL.
    """
    products: list[dict] = []
    filters: dict[str, list[str]] = {"categories": [], "materials": []}
    db_error = False

    try:
        with connection() as conn:
            products = catalog.list_products(
                conn, q=q, category=category, material=material
            )
            # Списки для фильтров — вспомогательные: без них каталог и поиск
            # работают, поэтому сбой здесь не скрывает сами товары.
            try:
                filters = catalog.list_filters(conn)
            except Exception:  # noqa: BLE001 — фильтры необязательны
                filters = {"categories": [], "materials": []}
    except Exception:  # noqa: BLE001 — витрина без базы остаётся доступной
        db_error = True

    return _render(
        request,
        "catalog.html",
        {
            "products": products,
            "filters": filters,
            "q": q or "",
            "category": category or "",
            "material": material or "",
            "count": len(products),
            "db_error": db_error,
        },
    )


@app.get("/products/{product_id}", name="product_detail")
def product_detail(request: Request, product_id: int):
    """Карточка товара с вариантами «материал × цвет»."""
    with connection() as conn:
        product = catalog.get_product(conn, product_id)

    if product is None:
        raise HTTPException(status_code=404, detail="Товар не найден")

    return _render(request, "product.html", {"product": product})


# --- Корзина ----------------------------------------------------------------

_USER_CART_SQL = """
SELECT
    ci.variant_id,
    ci.qty,
    COALESCE(v.price, p.price) AS price,
    p.id   AS product_id,
    p.name AS product_name,
    p.name_en,
    p.photo,
    p.is_published,
    v.material,
    v.color
FROM cart_items AS ci
JOIN product_variants AS v ON v.id = ci.variant_id
JOIN products AS p         ON p.id = v.product_id
WHERE ci.user_id = %s
ORDER BY ci.variant_id
"""


def _user_cart_rows(conn, user_id: int) -> list[dict]:
    """Позиции корзины покупателя для страницы /cart.

    Скрытые товары не отфильтровываются: страница помечает их как
    недоступные, а покупатель удаляет позицию через /cart/remove. Иначе
    такая позиция была бы невидимой и не давала бы оформить заказ.
    """
    with conn.cursor() as cur:
        cur.execute(_USER_CART_SQL, (int(user_id),))
        rows = [dict(row) for row in cur.fetchall()]
    return rows + stl_orders.cart_rows(conn, uid=user_id)


def _points_balance(conn, user_id: int) -> int:
    """Текущий баланс баллов покупателя; 0, если записи нет."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT points_balance FROM users WHERE id = %s", (int(user_id),)
        )
        row = cur.fetchone()
    return int(row["points_balance"]) if row else 0


def _max_points(goods_total: Decimal, balance: int) -> int:
    """Сколько баллов можно списать: не больше баланса и 30 % суммы.

    Доля округляется вниз (int для положительного Decimal — усечение), как
    в shop.checkout: подсказка формы не должна обещать больше, чем спишет
    сервер.
    """
    limit = int(goods_total * shop.POINTS_SPEND_LIMIT)
    return min(balance, limit)


def _cart_context(
    conn,
    uid,
    lines: list[dict],
    *,
    checkout_token: str | None = None,
    form: dict | None = None,
    error: str | None = None,
) -> dict:
    """Контекст страницы /cart: строки, баллы и токен формы оформления.

    ``total`` — сумма только доступных позиций. Недоступные (снятые с
    продажи) в заказ не входят, поэтому не должны попадать ни в итог, ни в
    предел списания баллов: иначе страница обещала бы сумму, которую
    checkout отклонит. Их сумма отдельно лежит в ``unavailable_total``,
    чтобы шаблон мог честно подписать, что именно не вошло.
    """
    balance = _points_balance(conn, int(uid)) if uid else 0
    available_total = sum(
        (line["line_total"] for line in lines if line["available"]),
        Decimal("0"),
    )
    unavailable_total = sum(
        (line["line_total"] for line in lines if not line["available"]),
        Decimal("0"),
    )
    return {
        "lines": lines,
        "total": available_total,
        "unavailable_total": unavailable_total,
        "has_unavailable": any(not line["available"] for line in lines),
        "is_logged_in": bool(uid),
        "points_balance": balance,
        "max_points": _max_points(available_total, balance),
        "checkout_token": checkout_token or str(uuid.uuid4()),
        "form": form or {},
        "error": error,
        # Счётчик в шапке считается из уже загруженных строк: отдельный
        # запрос к базе ради значка не нужен.
        "cart_count": sum(int(line["qty"]) for line in lines),
    }


def _cart_error_page(
    request: Request,
    conn,
    uid: int,
    lang: str,
    checkout_token: str | None,
    form: dict,
    error: str,
):
    """Перерисовать /cart с сообщением, сохранив введённые поля и токен."""
    rows = _user_cart_rows(conn, uid)
    lines = _cart_lines(rows, lang)
    context = _cart_context(
        conn,
        uid,
        lines,
        checkout_token=checkout_token,
        form=form,
        error=error,
    )
    return _render(request, "cart.html", context, status_code=200)


def _cart_lines(rows: list[dict], lang: str) -> list[dict]:
    """Привести позиции любой корзины к строкам страницы /cart."""
    lines = []
    for row in rows:
        qty = int(row.get("qty") or 0)
        price = row.get("price") or Decimal("0")
        lines.append(
            {
                "variant_id": row.get("variant_id"),
                "stl_id": row.get("stl_id"),
                "product_id": row.get("product_id"),
                "name": _product_label(row, lang),
                "label": row.get("custom_label") or f"{row.get('material', '')} / {row.get('color', '')}",
                "photo": row.get("photo"),
                "qty": qty,
                "price": price,
                "line_total": price * qty,
                # Снятый с продажи товар остаётся в корзине, но оформить его
                # нельзя: страница помечает строку и предлагает удалить.
                "available": bool(row.get("is_published", True)),
            }
        )
    return lines


def _cart_rows_for(request: Request, conn, uid, token: str | None = None) -> list[dict]:
    """Позиции корзины текущего покупателя или гостя без создания новой."""
    if uid:
        return _user_cart_rows(conn, int(uid))
    if token is None:
        token = _guest_token(request)
    if not token:
        return []
    cart_id = guest_cart.find_guest_cart(conn, token)
    return _guest_rows(conn, cart_id) if cart_id else []


def _guest_rows(conn, cart_id):
    return guest_cart.get_items(conn, cart_id) + stl_orders.cart_rows(conn, cart_id=cart_id)


def _is_htmx(request: Request) -> bool:
    """Запрос отправлен HTMX (заголовок HX-Request: true)."""
    return (request.headers.get("HX-Request") or "").lower() == "true"


def _localize_cart_error(lang: str, exc: ValueError) -> str:
    """Перевести типовые ошибки корзины на язык витрины.

    Домен (guest_cart и main) отвечает по-русски; для HTMX-фрагмента этого
    мало, поэтому известные причины получают ключ перевода. Незнакомая
    ошибка не показывает сырой текст, а просит обновить страницу.
    """
    text = str(exc)
    if "Гостевая корзина" in text:
        return i18n.t(lang, "cart.error_guest")
    if "количество должно быть" in text:
        return i18n.t(lang, "cart.error_quantity")
    if "Доступно не больше" in text:
        match = re.search(r"(\d+)", text)
        return i18n.t(
            lang, "cart.error_stock", stock=match.group(1) if match else "?"
        )
    if "Товар снят с продажи" in text:
        return i18n.t(lang, "cart.error_unavailable")
    if "не найдена" in text or "не найден" in text:
        return i18n.t(lang, "cart.error_not_found")
    return i18n.t(lang, "cart.error_generic")


def _cart_partial_response(
    request: Request, conn, uid, *, error: str | None = None, token: str | None = None
):
    """HTML-фрагмент корзины и OOB-счётчик для ответа HTMX.

    Основной блок сохраняет id="cart-content", поэтому следующий запрос
    снова найдёт цель. Счётчик в шапке приходит отдельным элементом с
    hx-swap-oob и заменяет #cart-count без повторной загрузки страницы.
    """
    lang = _lang(request)
    rows = _cart_rows_for(request, conn, uid, token)
    lines = _cart_lines(rows, lang)
    context = _cart_context(conn, uid, lines)
    # Счётчик в ответе HTMX обязан заменить #cart-count в шапке, а не
    # остаться вторым обычным бейджем внутри вставленного фрагмента.
    context["oob"] = True
    if error:
        context["cart_error"] = error
    return _render_partial(
        request,
        ("partials/cart.html", "partials/cart_count.html"),
        context,
    )


# Строка платежа заказа. ON CONFLICT (order_id) DO NOTHING делает повторную
# отправку формы безопасной: заказ и платёж уже есть, дубля не появляется.
# payment_id — идентификатор ЮKassa; в demo-режиме тоже заполнен (demo-<токен>).
_PAYMENT_INSERT_SQL = """
INSERT INTO payments (order_id, payment_id, status, amount, idempotency_key)
VALUES (%s, %s, %s, %s, %s)
ON CONFLICT (order_id) DO NOTHING
"""


@app.post("/cart/add", name="cart_add")
def cart_add(
    request: Request,
    variant_id: int = Form(...),
    qty: int = Form(1),
    _: None = Depends(security.require_csrf),
):
    """Добавить вариант в корзину гостя или вошедшего покупателя.

    Слитая корзина — не повод заводить новую: если гостевая корзина успела
    объединиться с аккаунтом между проверкой токена и записью, клиент уже
    вошёл (или входит прямо сейчас), и новая гостевая корзина осталась бы
    сиротой — позиция легла бы туда, где покупатель её никогда не увидит.
    Поэтому такой запрос получает 409 с просьбой обновить страницу и
    повторить добавление, а в базе не появляется ни корзины, ни позиции.
    """
    qty = max(1, min(int(qty), guest_cart.MAX_QTY))
    payload = _session_payload(request)
    uid = payload.get("uid")

    new_token: str | None = None
    if uid:
        with connection() as conn:
            _add_user_item(conn, int(uid), variant_id, qty)
    else:
        token = _guest_token(request)
        with connection() as conn:
            try:
                new_token, cart_id = guest_cart.ensure_guest_cart(conn, token)
                new_token = guest_cart.add_item(conn, cart_id, variant_id, qty)
            except guest_cart.GuestCartMerged:
                # Корзина слилась с аккаунтом, пока шла проверка. Новая
                # гостевая корзина здесь не создаётся: клиент уже вошёл, и
                # позиция потерялась бы в корзине-сироте. Честный ответ —
                # обновить страницу и повторить добавление.
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "Гостевая корзина уже перенесена в аккаунт. "
                        "Обновите страницу и повторите добавление."
                    ),
                ) from None
            except ValueError as exc:
                # Нет варианта или не хватает остатка — это ошибка ввода,
                # а не сбой сервера.
                raise HTTPException(status_code=400, detail=str(exc)) from exc

    response = RedirectResponse("/cart", status_code=303)
    if not uid and new_token:
        _set_cookie(response, guest_cart.GUEST_CART_COOKIE_NAME, new_token, GUEST_CART_MAX_AGE)
    return response


def _add_user_item(conn, user_id: int, variant_id: int, qty: int) -> None:
    """UPSERT позиции в cart_items с ограничением остатка и лимита 99.

    Скрытый товар (products.is_published = FALSE) не добавляется: схема
    обещает, что такой товар не попадает в корзину, а каталог его не
    показывает. Строка товара читается с FOR SHARE, поэтому конкурентное
    ``UPDATE products SET is_published = FALSE`` ждёт коммита и не проходит
    между проверкой и записью. Строка варианта читается с FOR UPDATE, поэтому
    два одновременных добавления одного варианта не теряют количество (как в
    guest_cart.add_item). Блокировки берутся в порядке товар → вариант.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT v.stock, p.is_published
            FROM product_variants AS v
            JOIN products AS p ON p.id = v.product_id
            WHERE v.id = %s
            FOR SHARE OF p
            FOR UPDATE OF v
            """,
            (variant_id,),
        )
        row = cur.fetchone()
        if row is None:
            raise HTTPException(status_code=400, detail="Вариант не найден")
        if not row["is_published"]:
            raise HTTPException(status_code=400, detail="Товар снят с продажи")

        limit = min(guest_cart.MAX_QTY, int(row["stock"]))
        if limit < 1:
            raise HTTPException(status_code=400, detail="Вариант распродан")

        cur.execute(
            "SELECT qty FROM cart_items WHERE user_id = %s AND variant_id = %s",
            (user_id, variant_id),
        )
        existing = cur.fetchone()
        new_qty = (int(existing["qty"]) if existing else 0) + qty
        if new_qty > limit:
            raise HTTPException(
                status_code=400,
                detail=f"Доступно не больше {limit} шт.",
            )

        cur.execute(
            "INSERT INTO cart_items (user_id, variant_id, qty) "
            "VALUES (%s, %s, %s) "
            "ON CONFLICT (user_id, variant_id) "
            "DO UPDATE SET qty = EXCLUDED.qty",
            (user_id, variant_id, new_qty),
        )


def _remove_user_item(conn, user_id: int, variant_id: int) -> None:
    """Удалить позицию из корзины покупателя.

    Удаление по ключу не смотрит на is_published: снятый с продажи товар
    тоже должен убираться — иначе позиция навсегда блокирует оформление.
    """
    with conn.cursor() as cur:
        cur.execute(
            "DELETE FROM cart_items "
            "WHERE user_id = %s AND variant_id = %s",
            (int(user_id), variant_id),
        )


def _set_user_item_quantity(
    conn, user_id: int, variant_id: int, quantity: int
) -> None:
    """Установить точное количество доступной позиции корзины покупателя."""
    if isinstance(quantity, bool) or not isinstance(quantity, int):
        raise ValueError("количество должно быть целым числом")
    if not 1 <= quantity <= guest_cart.MAX_QTY:
        raise ValueError(
            f"количество должно быть от 1 до {guest_cart.MAX_QTY}"
        )

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT v.stock, p.is_published
            FROM product_variants AS v
            JOIN products AS p ON p.id = v.product_id
            WHERE v.id = %s
            FOR SHARE OF p
            FOR UPDATE OF v
            """,
            (variant_id,),
        )
        variant = cur.fetchone()
        if variant is None:
            raise ValueError("Вариант не найден")
        if not variant["is_published"]:
            raise ValueError("Товар снят с продажи")
        if quantity > variant["stock"]:
            raise ValueError(f"Доступно не больше {variant['stock']} шт.")

        cur.execute(
            "UPDATE cart_items SET qty = %s "
            "WHERE user_id = %s AND variant_id = %s",
            (quantity, int(user_id), variant_id),
        )
        if cur.rowcount == 0:
            raise ValueError("Позиция не найдена в корзине")


@app.post("/cart/change", name="cart_change")
def cart_change(
    request: Request,
    variant_id: int = Form(...),
    quantity: int = Form(...),
    _: None = Depends(security.require_csrf),
):
    """Установить точное количество; цена и сумма перечитываются на /cart."""
    payload = _session_payload(request)
    uid = payload.get("uid")

    refreshed_token: str | None = None
    try:
        with connection() as conn:
            if uid:
                _set_user_item_quantity(conn, int(uid), variant_id, quantity)
            else:
                cart_id = guest_cart.find_guest_cart(conn, _guest_token(request))
                if cart_id is None:
                    raise ValueError("Гостевая корзина недоступна")
                refreshed_token = guest_cart.set_quantity(
                    conn, cart_id, variant_id, quantity
                )
    except ValueError as exc:
        if _is_htmx(request):
            with connection() as conn:
                return _cart_partial_response(
                    request,
                    conn,
                    uid,
                    error=_localize_cart_error(_lang(request), exc),
                )
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # HTMX обновляет только блок корзины и счётчик в шапке; обычная форма
    # без JavaScript продолжает работать через redirect (PRG).
    if _is_htmx(request):
        with connection() as conn:
            response = _cart_partial_response(
                request,
                conn,
                uid,
                token=refreshed_token or _guest_token(request),
            )
        if refreshed_token:
            _set_cookie(
                response,
                guest_cart.GUEST_CART_COOKIE_NAME,
                refreshed_token,
                GUEST_CART_MAX_AGE,
            )
        return response

    response = RedirectResponse("/cart", status_code=303)
    if refreshed_token:
        _set_cookie(
            response,
            guest_cart.GUEST_CART_COOKIE_NAME,
            refreshed_token,
            GUEST_CART_MAX_AGE,
        )
    return response


@app.post("/cart/remove", name="cart_remove")
def cart_remove(
    request: Request,
    variant_id: int = Form(...),
    _: None = Depends(security.require_csrf),
):
    """Удалить позицию из корзины гостя или покупателя.

    Одна форма на обе корзины: вошедший покупатель удаляет строку
    cart_items, гость — guest_cart_items. Отсутствующая позиция не ошибка,
    поэтому повторная отправка формы просто возвращает на /cart.
    Гостевую корзину ищут через find_guest_cart: истёкший, подделанный или
    уже слитый токен не должен заводить новую корзину на каждый DELETE —
    иначе повторная отправка формы создавала бы пустые записи.
    """
    payload = _session_payload(request)
    uid = payload.get("uid")

    refreshed_token: str | None = None
    with connection() as conn:
        if uid:
            _remove_user_item(conn, int(uid), variant_id)
        else:
            token = _guest_token(request)
            cart_id = guest_cart.find_guest_cart(conn, token) if token else None
            if cart_id is not None:
                refreshed_token = guest_cart.remove_item(
                    conn, cart_id, variant_id
                )

    if _is_htmx(request):
        with connection() as conn:
            response = _cart_partial_response(
                request,
                conn,
                uid,
                token=refreshed_token or _guest_token(request),
            )
        if refreshed_token:
            _set_cookie(
                response,
                guest_cart.GUEST_CART_COOKIE_NAME,
                refreshed_token,
                GUEST_CART_MAX_AGE,
            )
        return response

    response = RedirectResponse("/cart", status_code=303)
    if refreshed_token:
        _set_cookie(
            response,
            guest_cart.GUEST_CART_COOKIE_NAME,
            refreshed_token,
            GUEST_CART_MAX_AGE,
        )
    return response


@app.get("/cart", name="cart_view")
def cart_view(request: Request):
    """Корзина гостя (по cookie) или покупателя (по сеансу).

    Вошедшему покупателю страница отдаёт рабочую форму оформления: токен
    формы (идемпотентность повторной отправки), баланс баллов и предел
    списания. Гость видит ссылку на вход — оформить заказ можно только из
    аккаунта, как требует методичка.
    """
    lang = _lang(request)
    payload = _session_payload(request)
    uid = payload.get("uid")

    rows: list[dict] = []
    new_token: str | None = None

    with connection() as conn:
        if uid:
            rows = _user_cart_rows(conn, int(uid))
        else:
            token = _guest_token(request)
            if token:
                new_token, cart_id = guest_cart.ensure_guest_cart(conn, token)
                rows = _guest_rows(conn, cart_id)

        lines = _cart_lines(rows, lang)
        context = _cart_context(conn, uid, lines)

    response = _render(request, "cart.html", context)
    if new_token and new_token != _guest_token(request):
        _set_cookie(response, guest_cart.GUEST_CART_COOKIE_NAME, new_token, GUEST_CART_MAX_AGE)
    return response


@app.post("/cart/checkout", name="cart_checkout")
def cart_checkout(
    request: Request,
    recipient_name: str = Form(""),
    address: str = Form(""),
    points_to_spend: str = Form("0"),
    checkout_token: str = Form(""),
    _: None = Depends(security.require_csrf),
):
    """Оформить заказ из корзины вошедшего покупателя.

    Ошибка домена (пустая корзина, нехватка остатка, слишком большое
    списание баллов) возвращает ту же страницу корзины с сообщением и
    прежними значениями формы, но без начислений и без создания заказа.
    Успех — 303 на страницу созданного заказа.

    Если включена оплата (PAYMENTS_ENABLED), после создания заказа
    запрашивается платёж ЮKassa. При наличии confirmation_url покупатель
    уходит на страницу оплаты; в demo-режиме (без ключей) — на страницу
    заказа. Сбой создания платежа заказ не откатывает: он уже оформлен,
    поэтому страница корзины честно сообщает, что платёж не создан.
    """
    lang = _lang(request)
    payload = _session_payload(request)
    uid = payload.get("uid")
    if not uid:
        return RedirectResponse("/login", status_code=303)

    uid = int(uid)
    form_values = {
        "recipient_name": recipient_name,
        "address": address,
        "points_to_spend": points_to_spend,
    }

    try:
        points = int(points_to_spend.strip() or "0")
    except ValueError:
        points = None

    confirmation_url: str | None = None
    payment_error: str | None = None
    order_id: int | None = None

    with connection() as conn:
        if points is None:
            return _cart_error_page(
                request,
                conn,
                uid,
                lang,
                checkout_token or None,
                form_values,
                "Баллы должны быть целым числом",
            )

        try:
            order = shop.checkout(
                conn,
                uid,
                recipient_name,
                address,
                points_to_spend=points,
                checkout_token=checkout_token or None,
            )
        except ValueError as exc:
            return _cart_error_page(
                request,
                conn,
                uid,
                lang,
                checkout_token or None,
                form_values,
                str(exc),
            )

        order_id = int(order["id"])

        if config.PAYMENTS_ENABLED:
            try:
                payment = payments.create_payment(order)
                # SAVEPOINT: сбой вставки не откатывает уже созданный заказ.
                with conn.transaction():
                    conn.execute(
                        _PAYMENT_INSERT_SQL,
                        (
                            order_id,
                            payment.get("payment_id"),
                            payment.get("status") or "pending",
                            order["total"],
                            str(order["checkout_token"]),
                        ),
                    )
                confirmation_url = payment.get("confirmation_url")
            except ValueError as exc:
                payment_error = (
                    f"Заказ №{order_id} оформлен, но платёж не создан: {exc}. "
                    "Откройте заказ в кабинете или свяжитесь с магазином."
                )

        if payment_error:
            return _cart_error_page(
                request,
                conn,
                uid,
                lang,
                checkout_token or None,
                form_values,
                payment_error,
            )

    if confirmation_url:
        return RedirectResponse(confirmation_url, status_code=303)
    return RedirectResponse(f"/orders/{order_id}", status_code=303)


# --- Вход покупателя --------------------------------------------------------


def _normalize_phone(raw: str) -> str | None:
    """Привести номер к виду +7XXXXXXXXXX или вернуть None.

    Принимаются +7…, 8… и просто 10 цифр — так покупатель может ввести
    номер в привычном виде. Всё, кроме цифр, отбрасывается.
    """
    digits = re.sub(r"\D", "", raw or "")
    if len(digits) == 10:
        digits = "7" + digits
    if len(digits) == 11 and digits[0] in "78":
        digits = "7" + digits[1:]
    phone = "+7" + digits[1:] if len(digits) == 11 and digits[0] == "7" else ""
    return phone if _PHONE_RE.match(phone) else None


@app.get("/login", name="login_get")
def login_form(request: Request):
    return _render(request, "login.html", {"phone": "", "error": None})


@app.post("/login", name="login_post")
def login_submit(
    request: Request,
    phone: str = Form(""),
    code: str = Form(""),
    _: None = Depends(security.require_csrf),
):
    """Проверить телефон и учебный код, начать сеанс покупателя.

    Учебная версия не отправляет SMS: для любого корректного номера
    принимается DEMO_SMS_CODE. Неверный телефон или код — та же страница
    с сообщением (200), а не 500 и не редирект.
    """
    normalized = _normalize_phone(phone)
    if normalized is None:
        return _render(
            request,
            "login.html",
            {"phone": phone, "error": "Введите телефон в формате +7XXXXXXXXXX."},
        )
    if code.strip() != DEMO_SMS_CODE:
        return _render(
            request,
            "login.html",
            {"phone": phone, "error": "Неверный код подтверждения."},
        )

    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM users WHERE phone = %s", (normalized,))
            row = cur.fetchone()
            if row is None:
                cur.execute(
                    "INSERT INTO users (phone) VALUES (%s) RETURNING id",
                    (normalized,),
                )
                row = cur.fetchone()
            user_id = int(row["id"])

        # Гостевые позиции переносятся в корзину аккаунта; повторный вход
        # ничего не дублирует — guest_cart помечает корзину слитой.
        token = _guest_token(request)
        if token:
            guest_cart.merge_on_login(conn, token, user_id)

    payload = _session_payload(request)
    payload["uid"] = user_id
    payload["role"] = "buyer"
    security.ensure_csrf(payload)

    response = RedirectResponse("/orders", status_code=303)
    security.set_session_cookie(response, payload)
    _delete_cookie(response, guest_cart.GUEST_CART_COOKIE_NAME)
    return response


@app.post("/logout", name="logout")
def logout(
    _: None = Depends(security.require_csrf),
):
    """Завершить stateless-сеанс покупателя удалением его cookie."""
    response = RedirectResponse("/", status_code=303)
    security.delete_session_cookie(response)
    return response


# --- Кабинет и заказы -------------------------------------------------------

@app.get("/orders", name="orders_list")
def orders_list(request: Request):
    """Заказы текущего покупателя; без сеанса — на страницу входа."""
    payload = _session_payload(request)
    uid = payload.get("uid")
    if not uid:
        return RedirectResponse("/login", status_code=303)

    with connection() as conn:
        orders = shop.get_user_orders(conn, int(uid))

    return _render(request, "orders.html", {"orders": orders})


@app.get("/orders/{order_id}", name="order_detail")
def order_detail(request: Request, order_id: int):
    """Детали заказа; чужой заказ и несуществующий одинаково дают 404.

    При включённой оплате на странице показывается статус платежа. Сбой
    чтения платежа не должен превращать заказ в 500: статус оплаты —
    дополнение к странице.
    """
    payload = _session_payload(request)
    uid = payload.get("uid")
    if not uid:
        return RedirectResponse("/login", status_code=303)

    payment: dict | None = None
    with connection() as conn:
        order = shop.get_order(conn, order_id, int(uid))
        if order is None:
            raise HTTPException(status_code=404, detail="Заказ не найден")
        items = shop.order_positions(conn, order_id)
        if config.PAYMENTS_ENABLED:
            try:
                payment = payments.get_payment_status(conn, order_id)
            except Exception:  # noqa: BLE001 — статус оплаты необязателен
                payment = None

    if payment is not None:
        payment_label = PAYMENT_STATUS_LABELS.get(
            payment["status"], payment["status"]
        )
    else:
        payment_label = "платёж не создан"

    return _render(
        request,
        "order.html",
        {
            "order": order,
            "items": items,
            "payment": payment,
            "payment_label": payment_label,
            "payments_enabled": config.PAYMENTS_ENABLED,
        },
    )


# --- Оплата: вебхук ЮKassa ----------------------------------------------


@app.post("/payments/webhook", name="payments_webhook")
async def payments_webhook(request: Request):
    """Принять уведомление ЮKassa о платеже.

    Внешний вызов, поэтому CSRF здесь не проверяется (у ЮKassa нет cookie
    сеанса). Вместо этого запрос подтверждается общим секретом в заголовке
    X-Webhook-Secret; сравнение идёт в постоянное время. Пока секрет не
    задан, принимать уведомления нечем — 503, а не тихо проигнорированное
    событие. Тело запроса и секрет в логи не попадают.

    Бизнес-логика — payments.handle_webhook: 200, если событие распознано и
    платёж найден, иначе 400 с короткой причиной.
    """
    secret = config.PAYMENTS_WEBHOOK_SECRET
    if not config.PAYMENTS_ENABLED:
        return JSONResponse(
            {"ok": False, "reason": "Оплата отключена: PAYMENTS_ENABLED=false"},
            status_code=503,
        )
    if not secret:
        return JSONResponse(
            {
                "ok": False,
                "reason": "PAYMENTS_WEBHOOK_SECRET не задан: вебхук принимать нечем",
            },
            status_code=503,
        )

    submitted = request.headers.get(WEBHOOK_SECRET_HEADER) or ""
    if not hmac.compare_digest(submitted.encode(), secret.encode()):
        return JSONResponse(
            {"ok": False, "reason": "Неверный секрет вебхука"}, status_code=400
        )

    try:
        payload = await request.json()
    except ValueError:
        return JSONResponse(
            {"ok": False, "reason": "Тело вебхука не является JSON"},
            status_code=400,
        )
    if not isinstance(payload, dict):
        return JSONResponse(
            {"ok": False, "reason": "Неверный формат уведомления"},
            status_code=400,
        )

    with connection() as conn:
        accepted = payments.handle_webhook(payload, conn)

    if not accepted:
        return JSONResponse(
            {"ok": False, "reason": "Событие не распознано или платёж неизвестен"},
            status_code=400,
        )
    return {"ok": True}


@app.post("/orders/{order_id}/cancel", name="order_cancel")
def order_cancel(
    request: Request,
    order_id: int,
    _: None = Depends(security.require_csrf),
):
    """Отменить свой заказ в статусе «Новый».

    Чужой или несуществующий заказ — 404, заказ в неподходящем статусе —
    400. Оба случая обрабатываются без исключения из домена: shop отдаёт
    False, а не бросает.
    """
    payload = _session_payload(request)
    uid = payload.get("uid")
    if not uid:
        return RedirectResponse("/login", status_code=303)

    with connection() as conn:
        if shop.get_order(conn, order_id, int(uid)) is None:
            raise HTTPException(status_code=404, detail="Заказ не найден")
        if not shop.cancel_order(conn, order_id, user_id=int(uid)):
            raise HTTPException(
                status_code=400,
                detail="Заказ нельзя отменить в текущем статусе",
            )

    return RedirectResponse("/orders", status_code=303)


# --- Админка: двухэтапный вход ---------------------------------------------


def _admin_challenge_token(request: Request) -> str | None:
    payload = security.read_payload(
        request.cookies.get(ADMIN_CHALLENGE_COOKIE), max_age=ADMIN_CHALLENGE_MAX_AGE
    )
    token = payload.get("token") if payload else None
    return token if isinstance(token, str) and token else None


def _admin_session_token(request: Request) -> str | None:
    payload = security.read_payload(
        request.cookies.get(ADMIN_SESSION_COOKIE), max_age=ADMIN_SESSION_MAX_AGE
    )
    sid = payload.get("sid") if payload else None
    return sid if isinstance(sid, str) and sid else None


def _attempts_left(challenge: dict | None) -> int | None:
    if not challenge:
        return None
    attempts = challenge.get("attempts")
    if not isinstance(attempts, int):
        return None
    return max(0, 5 - attempts)


@app.get("/admin/login", name="admin_login_form")
def admin_login_form(request: Request):
    return _render(request, "admin/login.html", {"error": None, "login": ""})


@app.post("/admin/login", name="admin_login_submit")
def admin_login_submit(
    request: Request,
    login: str = Form(""),
    password: str = Form(""),
    _: None = Depends(security.require_csrf),
):
    """Первый шаг: логин и пароль из .env, затем выдача кода."""
    token: str | None = None
    error: str | None = None

    with connection() as conn:
        ok, reason = admin_auth.authenticate_admin(login, password, conn)
        if ok:
            token = admin_auth.create_challenge(conn)
        else:
            error = reason or "Неверный логин или пароль."

    if error is not None or not token:
        return _render(
            request,
            "admin/login.html",
            {
                "error": error or "Не удалось выдать код подтверждения.",
                "login": login,
            },
        )

    response = RedirectResponse("/admin/verify", status_code=303)
    _set_signed_cookie(
        response, ADMIN_CHALLENGE_COOKIE, {"token": token}, ADMIN_CHALLENGE_MAX_AGE
    )
    return response


@app.get("/admin/verify", name="admin_verify_form")
def admin_verify_form(request: Request):
    """Второй шаг: форма кода подтверждения."""
    token = _admin_challenge_token(request)
    if not token:
        return RedirectResponse("/admin/login", status_code=303)

    with connection() as conn:
        challenge = admin_auth.get_challenge(conn, token)

    if challenge is None:
        response = RedirectResponse("/admin/login", status_code=303)
        _delete_cookie(response, ADMIN_CHALLENGE_COOKIE)
        return response

    return _render(
        request,
        "admin/verify.html",
        {"error": None, "attempts_left": _attempts_left(challenge)},
    )


@app.post("/admin/verify", name="admin_verify_submit")
def admin_verify_submit(
    request: Request,
    code: str = Form(""),
    _: None = Depends(security.require_csrf),
):
    """Проверить код; успех — cookie admin_session и вход в панель."""
    token = _admin_challenge_token(request)
    if not token:
        return RedirectResponse("/admin/login", status_code=303)

    session_id: str | None = None
    error: str | None = None
    challenge: dict | None = None

    with connection() as conn:
        ok, detail = admin_auth.verify_challenge(conn, token, code.strip())
        if ok:
            session_id = detail
        else:
            error = detail or "Неверный код подтверждения."
            challenge = admin_auth.get_challenge(conn, token)

    if session_id:
        response = RedirectResponse("/admin", status_code=303)
        _set_signed_cookie(
            response,
            ADMIN_SESSION_COOKIE,
            {"sid": str(session_id)},
            ADMIN_SESSION_MAX_AGE,
        )
        _delete_cookie(response, ADMIN_CHALLENGE_COOKIE)
        return response

    return _render(
        request,
        "admin/verify.html",
        {
            "error": error,
            "attempts_left": _attempts_left(challenge),
        },
    )


@app.post("/admin/logout", name="admin_logout")
def admin_logout(
    request: Request,
    _: None = Depends(security.require_csrf),
):
    """Отозвать сеанс панели и удалить обе админские cookie."""
    sid = _admin_session_token(request)
    if sid:
        with connection() as conn:
            admin_auth.delete_session(conn, sid)

    response = RedirectResponse("/admin/login", status_code=303)
    _delete_cookie(response, ADMIN_SESSION_COOKIE)
    _delete_cookie(response, ADMIN_CHALLENGE_COOKIE)
    return response


@app.get("/admin", name="admin_index")
def admin_index(request: Request):
    """Главная панели; без действующего сеанса — на форму входа."""
    sid = _admin_session_token(request)
    if not sid:
        return RedirectResponse("/admin/login", status_code=303)

    with connection() as conn:
        session = admin_auth.get_session(conn, sid)

    if not session:
        response = RedirectResponse("/admin/login", status_code=303)
        _delete_cookie(response, ADMIN_SESSION_COOKIE)
        return response

    return _render(request, "admin/index.html")


# --- Админка: товары и заказы ----------------------------------------------

# Сообщения для редиректов панели: код в query, текст — здесь, чтобы
# шаблон не собирал фразы сам.
ADMIN_PRODUCT_ERRORS = {
    "variant_delete": "Вариант нельзя удалить: он уже встречается в заказах.",
    "product_delete": "Товар нельзя удалить: на него ссылаются заказы.",
}

ADMIN_ORDER_ERRORS = {
    "transition": "Этот переход статуса недопустим.",
    "cancel": "Заказ нельзя отменить в текущем статусе.",
}

# Все варианты всех товаров для форм редактирования панели. Отдельной
# функции в admin_catalog нет: панель только читает их одним запросом.
_ADMIN_VARIANTS_SQL = """
SELECT id, product_id, material, color, stock, price
FROM product_variants
ORDER BY product_id, id
"""

_ADMIN_ORDERS_SQL = """
SELECT
    o.id, o.user_id, u.phone, o.recipient_name, o.address, o.status,
    o.total, o.points_spent, o.points_earned, o.created_at
FROM orders AS o
JOIN users AS u ON u.id = o.user_id
ORDER BY o.created_at DESC, o.id DESC
"""

# Состав всех показанных заказов — одним запросом на список, чтобы панель
# не делала запрос на каждый заказ (N+1). Поля берутся из снимка
# order_items: название, вариант, цена и фото на момент покупки, поэтому
# переименование или удаление текущего товара не меняет историю заказа.
_ADMIN_ORDER_ITEMS_SQL = """
SELECT
    order_id, product_name, variant_label, photo, price, qty
FROM order_items
WHERE order_id = ANY(%s::bigint[])
ORDER BY order_id, id
"""


def _admin_guard(request: Request, conn) -> Response | None:
    """Пропустить только действующий сеанс панели.

    Возвращает готовый редирект на форму входа (и стирает протухшую cookie)
    либо None, если сеанс в порядке. Обработчики вызывают это внутри уже
    открытого соединения.
    """
    sid = _admin_session_token(request)
    if not sid:
        return RedirectResponse("/admin/login", status_code=303)
    if not admin_auth.get_session(conn, sid):
        response = RedirectResponse("/admin/login", status_code=303)
        _delete_cookie(response, ADMIN_SESSION_COOKIE)
        return response
    return None


def _parse_price(raw: str | None) -> Decimal:
    """Обязательная цена товара: положительное число."""
    text = (raw or "").strip().replace(",", ".")
    if not text:
        raise ValueError("Укажите цену товара")
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise ValueError("Цена должна быть числом") from None
    if value <= 0:
        raise ValueError("Цена должна быть больше нуля")
    return value


def _parse_optional_price(raw: str | None) -> Decimal | None:
    """Цена варианта: пусто — базовая цена товара, иначе положительное число."""
    text = (raw or "").strip().replace(",", ".")
    if not text:
        return None
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise ValueError("Цена варианта должна быть числом") from None
    if value <= 0:
        raise ValueError("Цена варианта должна быть больше нуля")
    return value


def _product_data(
    *,
    name: str,
    name_en: str = "",
    sku: str,
    category: str,
    price: str,
    description: str,
    description_en: str = "",
    brand: str,
    is_published: str | None,
    photo: str | None = None,
) -> dict:
    """Собрать и проверить поля товара из формы панели."""
    name = (name or "").strip()
    sku = (sku or "").strip()
    category = (category or "").strip()
    if not name:
        raise ValueError("Укажите название товара")
    if not sku:
        raise ValueError("Укажите SKU")
    if not category:
        raise ValueError("Укажите категорию")

    data = {
        "name": name,
        "name_en": (name_en or "").strip() or None,
        "sku": sku,
        "category": category,
        "price": _parse_price(price),
        "description": (description or "").strip() or None,
        "description_en": (description_en or "").strip() or None,
        "brand": (brand or "").strip() or None,
        "is_published": bool(is_published),
    }
    if photo:
        data["photo"] = photo
    return data


def _variant_data(
    *, material: str, color: str, stock: str, price: str | None
) -> dict:
    """Собрать и проверить поля варианта «материал × цвет»."""
    material = (material or "").strip()
    color = (color or "").strip()
    if not material:
        raise ValueError("Укажите материал")
    if not color:
        raise ValueError("Укажите цвет")

    try:
        stock_value = int((stock or "0").strip() or "0")
    except ValueError:
        raise ValueError("Остаток должен быть целым числом") from None
    if stock_value < 0:
        raise ValueError("Остаток не может быть отрицательным")

    return {
        "material": material,
        "color": color,
        "stock": stock_value,
        "price": _parse_optional_price(price),
    }


def _admin_products_context(
    conn, *, error: str | None = None, form: dict | None = None
) -> dict:
    """Товары (включая скрытые), их варианты и сообщение об ошибке."""
    products = admin_catalog.list_admin_products(conn)
    with conn.cursor() as cur:
        cur.execute(_ADMIN_VARIANTS_SQL)
        variants = [dict(row) for row in cur.fetchall()]

    by_product: dict[int, list[dict]] = {}
    for variant in variants:
        by_product.setdefault(int(variant["product_id"]), []).append(variant)

    return {
        "products": products,
        "variants_by_product": by_product,
        "error": error,
        "form": form or {},
    }


def _admin_orders_context(conn, *, error: str | None = None) -> dict:
    """Все заказы магазина с телефоном покупателя и переходами статусов.

    Товарные и STL-позиции читаются сразу для всех заказов, без N+1.
    """
    with conn.cursor() as cur:
        cur.execute(_ADMIN_ORDERS_SQL)
        orders = [dict(row) for row in cur.fetchall()]

    items_by_order: dict[int, list[dict]] = {
        int(order["id"]): [] for order in orders
    }
    if orders:
        with conn.cursor() as cur:
            cur.execute(_ADMIN_ORDER_ITEMS_SQL, (list(items_by_order),))
            for row in cur.fetchall():
                item = dict(row)
                items_by_order[int(item["order_id"])].append(item)
        for item in stl_orders.order_items(conn, list(items_by_order)):
            items_by_order[item["order_id"]].append(item)

    return {
        "orders": orders,
        "items_by_order": items_by_order,
        "error": error,
        "status_transitions": STATUS_TRANSITIONS,
    }


@app.get("/admin/products", name="admin_products")
def admin_products(request: Request, error: str | None = None):
    """Список товаров (включая скрытые) и формы создания/редактирования."""
    with connection() as conn:
        guard = _admin_guard(request, conn)
        if guard is not None:
            return guard
        context = _admin_products_context(
            conn, error=ADMIN_PRODUCT_ERRORS.get(error or "")
        )

    return _render(request, "admin/products.html", context)


@app.post("/admin/products", name="admin_product_create")
def admin_product_create(
    request: Request,
    name: str = Form(""),
    name_en: str = Form(""),
    sku: str = Form(""),
    category: str = Form(""),
    price: str = Form(""),
    description: str = Form(""),
    description_en: str = Form(""),
    brand: str = Form(""),
    is_published: str | None = Form(None),
    photo: UploadFile | None = File(None),
    _: None = Depends(security.require_csrf),
):
    """Создать товар; загруженное фото приводится к WebP через photos."""
    form = {
        "name": name,
        "name_en": name_en,
        "sku": sku,
        "category": category,
        "price": price,
        "description": description,
        "description_en": description_en,
        "brand": brand,
        "is_published": bool(is_published),
    }

    with connection() as conn:
        guard = _admin_guard(request, conn)
        if guard is not None:
            return guard
        try:
            photo_name = None
            if photo is not None and photo.filename:
                photo_name = photos.process_photo(
                    photo.file.read(), photo.filename
                )
            data = _product_data(
                name=name,
                name_en=name_en,
                sku=sku,
                category=category,
                price=price,
                description=description,
                description_en=description_en,
                brand=brand,
                is_published=is_published,
                photo=photo_name,
            )
            admin_catalog.create_product(conn, data)
        except ValueError as exc:
            # UniqueViolation оставляет транзакцию aborted: откат до чтения
            # списка товаров для повторной отрисовки страницы.
            conn.rollback()
            context = _admin_products_context(conn, error=str(exc), form=form)
            return _render(request, "admin/products.html", context, status_code=200)

    return RedirectResponse("/admin/products", status_code=303)


@app.post("/admin/products/{product_id}/update", name="admin_product_update")
def admin_product_update(
    request: Request,
    product_id: int,
    name: str = Form(""),
    name_en: str = Form(""),
    sku: str = Form(""),
    category: str = Form(""),
    price: str = Form(""),
    description: str = Form(""),
    description_en: str = Form(""),
    brand: str = Form(""),
    is_published: str | None = Form(None),
    photo: UploadFile | None = File(None),
    _: None = Depends(security.require_csrf),
):
    """Обновить товар; новое фото заменяет прежнее имя файла."""
    form = {
        "name": name,
        "name_en": name_en,
        "sku": sku,
        "category": category,
        "price": price,
        "description": description,
        "description_en": description_en,
        "brand": brand,
        "is_published": bool(is_published),
    }

    with connection() as conn:
        guard = _admin_guard(request, conn)
        if guard is not None:
            return guard
        try:
            photo_name = None
            if photo is not None and photo.filename:
                photo_name = photos.process_photo(
                    photo.file.read(), photo.filename
                )
            data = _product_data(
                name=name,
                name_en=name_en,
                sku=sku,
                category=category,
                price=price,
                description=description,
                description_en=description_en,
                brand=brand,
                is_published=is_published,
                photo=photo_name,
            )
            admin_catalog.update_product(conn, product_id, data)
        except ValueError as exc:
            conn.rollback()
            context = _admin_products_context(conn, error=str(exc), form=form)
            return _render(request, "admin/products.html", context, status_code=200)

    return RedirectResponse("/admin/products", status_code=303)


@app.post("/admin/products/{product_id}/delete", name="admin_product_delete")
def admin_product_delete(
    request: Request,
    product_id: int,
    _: None = Depends(security.require_csrf),
):
    """Скрыть товар с историей заказов или удалить товар без ссылок."""
    with connection() as conn:
        guard = _admin_guard(request, conn)
        if guard is not None:
            return guard
        deleted = admin_catalog.delete_product(conn, product_id)

    if not deleted:
        return RedirectResponse(
            "/admin/products?error=product_delete", status_code=303
        )
    return RedirectResponse("/admin/products", status_code=303)


@app.post("/admin/variants", name="admin_variant_create")
def admin_variant_create(
    request: Request,
    product_id: int = Form(...),
    material: str = Form(""),
    color: str = Form(""),
    stock: str = Form("0"),
    price: str = Form(""),
    _: None = Depends(security.require_csrf),
):
    """Добавить вариант выбранному товару."""
    with connection() as conn:
        guard = _admin_guard(request, conn)
        if guard is not None:
            return guard
        try:
            data = _variant_data(
                material=material, color=color, stock=stock, price=price
            )
            admin_catalog.add_variant(conn, product_id, **data)
        except ValueError as exc:
            conn.rollback()
            context = _admin_products_context(conn, error=str(exc))
            return _render(request, "admin/products.html", context, status_code=200)

    return RedirectResponse("/admin/products", status_code=303)


@app.post("/admin/variants/{variant_id}/update", name="admin_variant_update")
def admin_variant_update(
    request: Request,
    variant_id: int,
    material: str = Form(""),
    color: str = Form(""),
    stock: str = Form("0"),
    price: str = Form(""),
    _: None = Depends(security.require_csrf),
):
    """Обновить материал, цвет, остаток и цену варианта."""
    with connection() as conn:
        guard = _admin_guard(request, conn)
        if guard is not None:
            return guard
        try:
            data = _variant_data(
                material=material, color=color, stock=stock, price=price
            )
            admin_catalog.update_variant(conn, variant_id, data)
        except ValueError as exc:
            conn.rollback()
            context = _admin_products_context(conn, error=str(exc))
            return _render(request, "admin/products.html", context, status_code=200)

    return RedirectResponse("/admin/products", status_code=303)


@app.post("/admin/variants/{variant_id}/delete", name="admin_variant_delete")
def admin_variant_delete(
    request: Request,
    variant_id: int,
    _: None = Depends(security.require_csrf),
):
    """Удалить вариант, если он ещё не встречается в заказах."""
    with connection() as conn:
        guard = _admin_guard(request, conn)
        if guard is not None:
            return guard
        deleted = admin_catalog.delete_variant(conn, variant_id)

    if not deleted:
        return RedirectResponse(
            "/admin/products?error=variant_delete", status_code=303
        )
    return RedirectResponse("/admin/products", status_code=303)


@app.get("/admin/orders", name="admin_orders")
def admin_orders(request: Request, error: str | None = None):
    """Все заказы магазина со сменой статуса и отменой."""
    with connection() as conn:
        guard = _admin_guard(request, conn)
        if guard is not None:
            return guard
        context = _admin_orders_context(
            conn, error=ADMIN_ORDER_ERRORS.get(error or "")
        )

    return _render(request, "admin/orders.html", context)


@app.post("/admin/orders/{order_id}/status", name="admin_order_status")
def admin_order_status(
    request: Request,
    order_id: int,
    new_status: str = Form(""),
    _: None = Depends(security.require_csrf),
):
    """Сменить статус заказа по допустимому переходу."""
    with connection() as conn:
        guard = _admin_guard(request, conn)
        if guard is not None:
            return guard
        if new_status not in ADMIN_STATUS_CHOICES:
            raise HTTPException(status_code=400, detail="Недопустимый статус")
        changed = shop.admin_set_status(conn, order_id, new_status)

    if not changed:
        return RedirectResponse(
            "/admin/orders?error=transition", status_code=303
        )
    return RedirectResponse("/admin/orders", status_code=303)


@app.post("/admin/orders/{order_id}/cancel", name="admin_order_cancel")
def admin_order_cancel(
    request: Request,
    order_id: int,
    _: None = Depends(security.require_csrf),
):
    """Отменить заказ от имени администратора с возвратом остатков и баллов."""
    with connection() as conn:
        guard = _admin_guard(request, conn)
        if guard is not None:
            return guard
        cancelled = shop.cancel_order(conn, order_id, by_admin=True)

    if not cancelled:
        return RedirectResponse("/admin/orders?error=cancel", status_code=303)
    return RedirectResponse("/admin/orders", status_code=303)


# --- Язык -------------------------------------------------------------------


def _safe_redirect_target(request: Request) -> str:
    """Куда вернуться после смены языка: только свой адрес, не чужой сайт."""
    referer = request.headers.get("referer")
    if not referer:
        return "/"

    parsed = urlparse(referer)
    if parsed.netloc and parsed.netloc != request.url.netloc:
        return "/"

    target = parsed.path or "/"
    if not target.startswith("/") or target.startswith("//"):
        return "/"
    if parsed.query:
        target = f"{target}?{parsed.query}"
    return target


@app.post("/language", name="set_language")
def set_language(
    request: Request,
    lang: str = Form(...),
    _: None = Depends(security.require_csrf),
):
    """Запомнить выбор языка и вернуться на предыдущую страницу."""
    if lang not in i18n.SUPPORTED:
        raise HTTPException(status_code=400, detail="Неподдерживаемый язык")

    response = RedirectResponse(_safe_redirect_target(request), status_code=303)
    i18n.set_language_cookie(response, lang)
    return response


# --- Печать по STL ----------------------------------------------------------
#
# Расчёт живёт в backend.stl_calc (trimesh + numpy-stl). Импорт отложен: тяжёлые
# библиотеки разбора меша нужны только этой странице, поэтому остальные
# маршруты не зависят от них при старте приложения. Предел загрузки
# (MAX_UPLOAD_BYTES) тоже берётся из модуля, чтобы страница и сервер не
# расходились в ограничении.

# Значения формы по умолчанию (совпадают с контрактом estimate_print).
STL_DEFAULT_LAYER = 0.2
STL_DEFAULT_INFILL = 0.15


def _stl_calc():
    """Ленивый импорт расчётного модуля STL."""
    from backend import stl_calc

    return stl_calc


def _material_rows(materials: dict) -> list[dict]:
    """Привести MATERIALS к строкам таблицы тарифов для шаблона.

    Расчётный модуль хранит материалы словарём «код → плотность и тариф за
    грамм»; страница показывает те же числа, что использует estimate_print.
    """
    return [
        {
            "code": code,
            "label": spec.get("label") or code,
            "density": spec.get("density_g_cm3"),
            "rate": spec.get("rate_rub_g"),
        }
        for code, spec in materials.items()
    ]


@app.get("/stl", name="stl_page")
def stl_page(request: Request):
    """Страница загрузки STL и предварительной оценки печати.

    Гостю сеанс не нужен для чтения, но нужен для отправки формы: _render
    создаёт пустой payload, кладёт в него ``_csrf`` и записывает cookie,
    поэтому токен на странице совпадает с тем, что проверяет POST.
    """
    stl_calc = _stl_calc()
    materials = stl_calc.MATERIALS
    return _render(
        request,
        "stl.html",
        {
            "materials": _material_rows(materials),
            "default_material": "PLA" if "PLA" in materials else next(iter(materials), ""),
            "layer_height": STL_DEFAULT_LAYER,
            "infill": STL_DEFAULT_INFILL,
            "machine_hour": stl_calc.MACHINE_HOUR_RATE_RUB,
            "max_upload_mb": stl_calc.MAX_UPLOAD_BYTES // (1024 * 1024),
            "bed_mm": stl_calc.BED_MM,
            "min_scale": stl_calc.MIN_SCALE_PERCENT,
            "max_scale": stl_calc.MAX_SCALE_PERCENT,
        },
    )


async def _stl_submission(
    file: UploadFile = File(...),
    material: str = Form("PLA"),
    layer_height: str = Form("0.2"),
    infill: str = Form("0.15"),
    scale_percent: str = Form("100"),
):
    """Проверить и пересчитать файл и параметры, не записывая их в БД."""
    stl_calc = _stl_calc()

    # Коды материалов сравниваются без учёта регистра, в ответе используется
    # написание расчётного модуля.
    codes = {code.upper(): code for code in stl_calc.MATERIALS}
    code = codes.get((material or "").strip().upper())
    if code is None:
        return {"ok": False, "error": "Неизвестный материал печати"}, None

    try:
        layer = float((layer_height or "").strip().replace(",", "."))
        fill = float((infill or "").strip().replace(",", "."))
        scale = int(scale_percent)
    except ValueError:
        return {"ok": False, "error": "Укажите числа для высоты слоя, заполнения и целый процент масштаба"}, None

    # Читаем на байт больше предела: так превышение видно без загрузки
    # всего файла в память.
    limit = stl_calc.MAX_UPLOAD_BYTES
    data = await file.read(limit + 1)
    if not data:
        return {"ok": False, "error": "Файл пуст"}, None
    if len(data) > limit:
        return {"ok": False, "error": f"Файл больше {limit // (1024 * 1024)} МиБ"}, None

    result = await run_in_threadpool(
        stl_calc.estimate_print, data, material=code, layer_height=layer,
        infill=fill, scale_percent=scale,
    )
    if not result["ok"]:
        return result, None
    filename = (file.filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    filename = re.sub(r"[\x00-\x1f\x7f]", "", filename).strip()
    filename = (filename[:-4] if filename.lower().endswith(".stl") else filename)[:120]
    return result, dict(
        data=data, filename=f"{filename or 'model'}.stl", material=code,
        layer=layer, infill=fill, estimate=result,
    )


@app.post("/stl/estimate", name="stl_estimate")
async def stl_estimate(
    _: None = Depends(security.require_csrf),
    submission: tuple = Depends(_stl_submission),
):
    """Оценить печать без сохранения файла."""
    result, _print_data = submission
    return JSONResponse(result, status_code=200 if result["ok"] else 400)


@app.post("/stl/cart", name="stl_cart_add")
def stl_cart_add(
    request: Request,
    _: None = Depends(security.require_csrf),
    submission: tuple = Depends(_stl_submission),
):
    result, print_data = submission
    if not result["ok"]:
        return JSONResponse(result, status_code=400)
    if not result["fits_bed"]:
        return JSONResponse(
            {"ok": False, "error": "Модель не помещается в область печати. Уменьшите масштаб."},
            status_code=400,
        )

    uid = _session_payload(request).get("uid")
    guest_token = None
    try:
        with connection() as conn:
            if uid:
                if stl_orders.lock_user(conn, int(uid)) is None:
                    raise ValueError("Аккаунт недоступен. Войдите заново.")
                print_id = stl_orders.add(conn, uid=int(uid), **print_data)
            else:
                _, cart_id = guest_cart.ensure_guest_cart(conn, _guest_token(request))
                print_id, guest_token = guest_cart.add_stl(conn, cart_id, **print_data)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)

    response = JSONResponse({"ok": True, "id": print_id})
    if guest_token:
        _set_cookie(response, guest_cart.GUEST_CART_COOKIE_NAME, guest_token, GUEST_CART_MAX_AGE)
    return response


@app.post("/stl/cart/{print_id}/remove", name="stl_cart_remove")
def stl_cart_remove(
    request: Request,
    print_id: int,
    _: None = Depends(security.require_csrf),
):
    uid = _session_payload(request).get("uid")
    guest_token = None
    with connection() as conn:
        if uid:
            stl_orders.lock_user(conn, int(uid))
            removed = stl_orders.remove(conn, print_id, uid=int(uid))
        else:
            cart_id = guest_cart.find_guest_cart(conn, _guest_token(request))
            if cart_id:
                guest_token = guest_cart.remove_stl(conn, cart_id, print_id)
            removed = guest_token is not None
        if not removed:
            raise HTTPException(status_code=404, detail="Позиция STL не найдена")
        response = (
            _cart_partial_response(request, conn, uid, token=guest_token)
            if _is_htmx(request) else RedirectResponse("/cart", status_code=303)
        )
    if guest_token:
        _set_cookie(response, guest_cart.GUEST_CART_COOKIE_NAME, guest_token, GUEST_CART_MAX_AGE)
    return response


@app.get("/admin/orders/{order_id}/stl/{print_id}", name="admin_stl_download")
def admin_stl_download(request: Request, order_id: int, print_id: int):
    with connection() as conn:
        guard = _admin_guard(request, conn)
        if guard is not None:
            return guard
        model = stl_orders.download(conn, order_id, print_id)
    if model is None:
        raise HTTPException(status_code=404, detail="Модель не найдена")
    filename = quote(model["filename"], safe="")
    return Response(
        model["data"],
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": f"attachment; filename=\"model.stl\"; filename*=UTF-8''{filename}",
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


# --- Документы магазина (глава 8 методички) --------------------------------
#
# Страницы только читаются: GET без CSRF. Тексты живут в шаблонах, а названия
# разделов и служебные подписи — в словарях (ключи legal.*), чтобы ссылки в
# подвале переводились вместе с остальным интерфейсом.


@app.get("/legal/terms", name="legal_terms")
def legal_terms(request: Request):
    """Условия заказа: изготовление, оплата, сроки и баллы."""
    return _render(request, "legal/terms.html")


@app.get("/legal/seller", name="legal_seller")
def legal_seller(request: Request):
    """Сведения о продавце: демонстрационные данные учебного проекта."""
    return _render(request, "legal/seller.html")


@app.get("/legal/delivery", name="legal_delivery")
def legal_delivery(request: Request):
    """Доставка по Латвии и ЕС, сроки и упаковка."""
    return _render(request, "legal/delivery.html")


@app.get("/legal/returns", name="legal_returns")
def legal_returns(request: Request):
    """Возврат готовых изделий и изделий, напечатанных по индивидуальному заказу."""
    return _render(request, "legal/returns.html")


@app.get("/legal/privacy", name="legal_privacy")
def legal_privacy(request: Request):
    """Обработка персональных данных: телефон как логин, заказы и адрес."""
    return _render(request, "legal/privacy.html")


@app.get("/legal/cookies", name="legal_cookies")
def legal_cookies(request: Request):
    """Файлы cookie проекта, их назначение и сроки хранения."""
    return _render(request, "legal/cookies.html")


# --- Служебные маршруты -----------------------------------------------------


@app.get("/health")
def health():
    """Проверка живости: приложение отвечает и база принимает SELECT 1.

    Проверка идёт через общий слой backend.database: адрес передаётся явно
    из модульной переменной DATABASE_URL, поэтому тесты, которые её
    подменяют, по-прежнему управляют тем, куда смотрит /health.

    Любая проблема с подключением (нет DATABASE_URL, недоступный хост,
    неверный пароль, отсутствующий драйвер) — это 503 с коротким JSON,
    а не 500 и не traceback наружу: мониторингу нужен код, а не стектрейс.
    """
    if not DATABASE_URL:
        return JSONResponse(
            {"status": "error", "detail": "DATABASE_URL не задан в .env"},
            status_code=503,
        )

    if not health_check(DATABASE_URL):
        return JSONResponse(
            {"status": "error", "detail": "База данных недоступна (SELECT 1 не выполнен)"},
            status_code=503,
        )

    return {"status": "ok"}


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    """404 — HTML-страница с понятным текстом, остальные HTTP-ошибки — JSON."""
    if exc.status_code == 404:
        # Подвал наследуется от base.html и вызывает t(): без него Jinja
        # упала бы на неопределённой функции вместо показа 404.
        lang = _lang(request)
        response = templates.TemplateResponse(
            request,
            "error.html",
            {
                "status_code": 404,
                "message": "Страница не найдена: возможно, ссылка устарела "
                "или в адресе опечатка.",
                "t": lambda key, **kwargs: i18n.t(lang, key, **kwargs),
            },
            status_code=404,
        )
        response.headers["Content-Language"] = lang
        return response
    return JSONResponse(
        {"detail": exc.detail},
        status_code=exc.status_code,
        headers=getattr(exc, "headers", None),
    )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("backend.main:app", host=HOST, port=PORT, reload=True)
