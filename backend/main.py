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

import re
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException

from backend import admin_auth, catalog, config, guest_cart, i18n, security
from backend.config import DATABASE_URL, HOST, PORT
from backend.database import connection

BASE_DIR = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = BASE_DIR / "frontend" / "templates"
STATIC_DIR = BASE_DIR / "frontend" / "static"

app = FastAPI(title="ShapeDrift")
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

# /static/css/app.css появится после сборки Tailwind (frontend/static/css).
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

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

_PHONE_RE = re.compile(r"^\+7[0-9]{10}$")


def _money(value: Decimal | int | float | None) -> str:
    """Сумма с двумя знаками и неразрывным пробелом между разрядами."""
    if value is None:
        return "0,00"
    return f"{value:,.2f}".replace(",", "\u202f").replace(".", ",")


templates.env.filters["money"] = _money


# --- Общие помощники --------------------------------------------------------


def _lang(request: Request) -> str:
    return i18n.resolve_language(request)


def _session_payload(request: Request) -> dict:
    """Сеанс покупателя: словарь из cookie или пустой словарь."""
    return security.session_from_request(request) or {}


def _session_csrf(payload: dict) -> str:
    return security.ensure_csrf(payload)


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

    response = templates.TemplateResponse(
        request, template_name, ctx, status_code=status_code
    )

    if existing is None or security.CSRF_SESSION_KEY not in existing:
        security.set_session_cookie(response, payload)

    # Язык: ручной выбор не перетираем, при первом визите фиксируем
    # определённый по браузеру, чтобы следующие страницы были теми же.
    if not request.cookies.get(i18n.COOKIE_NAME):
        i18n.set_language_cookie(response, lang)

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
    v.material,
    v.color
FROM cart_items AS ci
JOIN product_variants AS v ON v.id = ci.variant_id
JOIN products AS p         ON p.id = v.product_id
WHERE ci.user_id = %s
ORDER BY ci.variant_id
"""


def _cart_lines(rows: list[dict], lang: str) -> list[dict]:
    """Привести позиции любой корзины к строкам страницы /cart."""
    lines = []
    for row in rows:
        qty = int(row.get("qty") or 0)
        price = row.get("price") or Decimal("0")
        lines.append(
            {
                "variant_id": row.get("variant_id"),
                "product_id": row.get("product_id"),
                "name": _product_label(row, lang),
                "label": f"{row.get('material', '')} / {row.get('color', '')}",
                "photo": row.get("photo"),
                "qty": qty,
                "price": price,
                "line_total": price * qty,
            }
        )
    return lines


@app.post("/cart/add", name="cart_add")
def cart_add(
    request: Request,
    variant_id: int = Form(...),
    qty: int = Form(1),
    _: None = Depends(security.require_csrf),
):
    """Добавить вариант в корзину гостя или вошедшего покупателя."""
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
                guest_cart.add_item(conn, cart_id, variant_id, qty)
            except ValueError as exc:
                # Нет варианта или не хватает остатка — это ошибка ввода,
                # а не сбой сервера.
                raise HTTPException(status_code=400, detail=str(exc)) from exc

    response = RedirectResponse("/cart", status_code=303)
    if not uid and new_token:
        _set_cookie(response, guest_cart.GUEST_CART_COOKIE_NAME, new_token, GUEST_CART_MAX_AGE)
    return response


def _add_user_item(conn, user_id: int, variant_id: int, qty: int) -> None:
    """UPSERT позиции в cart_items с ограничением остатка и лимита 99."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT stock FROM product_variants WHERE id = %s",
            (variant_id,),
        )
        row = cur.fetchone()
        if row is None:
            raise HTTPException(status_code=400, detail="Вариант не найден")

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


@app.get("/cart", name="cart_view")
def cart_view(request: Request):
    """Корзина гостя (по cookie) или покупателя (по сеансу)."""
    lang = _lang(request)
    payload = _session_payload(request)
    uid = payload.get("uid")

    rows: list[dict] = []
    new_token: str | None = None

    with connection() as conn:
        if uid:
            with conn.cursor() as cur:
                cur.execute(_USER_CART_SQL, (int(uid),))
                rows = [dict(row) for row in cur.fetchall()]
        else:
            token = _guest_token(request)
            if token:
                new_token, cart_id = guest_cart.ensure_guest_cart(conn, token)
                rows = guest_cart.get_items(conn, cart_id)

    lines = _cart_lines(rows, lang)
    total = sum((line["line_total"] for line in lines), Decimal("0"))

    response = _render(
        request,
        "cart.html",
        {
            "lines": lines,
            "total": total,
            "is_logged_in": bool(uid),
            "guest_checked_out": not uid,
        },
    )
    if new_token and new_token != _guest_token(request):
        _set_cookie(response, guest_cart.GUEST_CART_COOKIE_NAME, new_token, GUEST_CART_MAX_AGE)
    return response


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


# --- Кабинет и заказы -------------------------------------------------------

_ORDERS_SQL = """
SELECT id, status, total, created_at
FROM orders
WHERE user_id = %s
ORDER BY created_at DESC, id DESC
"""

_ORDER_SQL = """
SELECT id, status, total, recipient_name, address, created_at
FROM orders
WHERE id = %s AND user_id = %s
"""

_ORDER_ITEMS_SQL = """
SELECT product_name, variant_label, photo, price, qty
FROM order_items
WHERE order_id = %s
ORDER BY id
"""


@app.get("/orders", name="orders_list")
def orders_list(request: Request):
    """Заказы текущего покупателя; без сеанса — на страницу входа."""
    payload = _session_payload(request)
    uid = payload.get("uid")
    if not uid:
        return RedirectResponse("/login", status_code=303)

    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(_ORDERS_SQL, (int(uid),))
            orders = [dict(row) for row in cur.fetchall()]

    return _render(request, "orders.html", {"orders": orders})


@app.get("/orders/{order_id}", name="order_detail")
def order_detail(request: Request, order_id: int):
    """Детали заказа; чужой заказ и несуществующий одинаково дают 404."""
    payload = _session_payload(request)
    uid = payload.get("uid")
    if not uid:
        return RedirectResponse("/login", status_code=303)

    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(_ORDER_SQL, (order_id, int(uid)))
            order = cur.fetchone()
            if order is None:
                raise HTTPException(status_code=404, detail="Заказ не найден")
            cur.execute(_ORDER_ITEMS_SQL, (order_id,))
            items = [dict(row) for row in cur.fetchall()]

    return _render(
        request,
        "order.html",
        {"order": dict(order), "items": items},
    )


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


# --- Служебные маршруты -----------------------------------------------------


@app.get("/health")
def health():
    """Проверка живости: приложение отвечает и база принимает SELECT 1.

    Любая проблема с подключением (нет DATABASE_URL, недоступный хост,
    неверный пароль, отсутствующий драйвер) — это 503 с коротким JSON,
    а не 500 и не traceback наружу: мониторингу нужен код, а не стектрейс.
    """
    if not DATABASE_URL:
        return JSONResponse(
            {"status": "error", "detail": "DATABASE_URL не задан в .env"},
            status_code=503,
        )

    try:
        # Локальный импорт: приложение поднимается даже без psycopg,
        # а отсутствие драйвера честно отражается в /health как 503.
        import psycopg

        with psycopg.connect(DATABASE_URL, connect_timeout=3) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
    except Exception as exc:  # noqa: BLE001 — наружу отдаём код, не стектрейс
        return JSONResponse(
            {"status": "error", "detail": f"{type(exc).__name__}: {exc}"},
            status_code=503,
        )

    return {"status": "ok"}


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    """404 — HTML-страница с понятным текстом, остальные HTTP-ошибки — JSON."""
    if exc.status_code == 404:
        return templates.TemplateResponse(
            request,
            "error.html",
            {
                "status_code": 404,
                "message": "Страница не найдена: возможно, ссылка устарела "
                "или в адресе опечатка.",
            },
            status_code=404,
        )
    return JSONResponse(
        {"detail": exc.detail},
        status_code=exc.status_code,
        headers=getattr(exc, "headers", None),
    )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("backend.main:app", host=HOST, port=PORT, reload=True)
