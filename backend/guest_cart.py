"""Гостевая корзина и её слияние при входе.

Модуль позволяет посетителю без учётной записи набирать товары: позиции
хранятся в таблицах guest_carts / guest_cart_items, а браузер получает только
подписанную cookie с идентификатором корзины (поле ``gid``). Подпись —
backend.security.sign_payload, поэтому подделанный или просроченный токен
читается как None и посетитель получает новую пустую корзину.

При входе или регистрации содержимое гостевой корзины переносится в корзину
пользователя с объединением одинаковых позиций. Отметка guest_carts
.merged_user_id делает перенос однократным: повторный вызов с тем же токеном
ничего не меняет и возвращает 0.

Контракт (имя — назначение):

    ensure_guest_cart(conn, token) -> (token, cart_id)
        Вернуть действующую корзину из токена (запись есть в guest_carts и
        expires_at > now()) или создать новую: INSERT в guest_carts,
        подписать новый токен. Срок жизни — GUEST_CART_TTL (8 часов).
    add_item(conn, cart_id, variant_id, qty) -> None
        Добавить вариант к гостевой корзине, сложив с уже лежащим
        количеством. Количество должно быть целым 1..99 и не превышать
        остаток варианта; иначе ValueError.
    get_items(conn, cart_id) -> list[dict]
        Позиции корзины: variant_id, qty, действующая цена
        COALESCE(v.price, p.price), название товара и материал с цветом.
    merge_on_login(conn, token, user_id) -> int
        Однократно перенести позиции в cart_items пользователя, складывая
        количества с лимитом min(99, stock), и пометить merged_user_id.
        Возвращает число перенесённых позиций; повторный вызов — 0.

Функции только выполняют SQL и проверки; commit/rollback остаётся за
вызывающим (backend.database.connection делает это на границе запроса).

Назначение модуля по методичке: не терять выбранные товары на пути «каталог →
корзина → вход в аккаунт», сохраняя корзину между запросами и после
перезапуска браузера.
"""

from __future__ import annotations

import uuid
from typing import Any

from psycopg import Connection
from psycopg.rows import dict_row

from backend.security import read_payload, sign_payload

# Имя cookie и ключ поля в подписанном словаре. Cookie ставит обработчик
# страницы; модуль отвечает только за содержимое и подпись.
GUEST_CART_COOKIE_NAME = "guest_cart"
GUEST_ID_KEY = "gid"

# Срок жизни корзины: 8 часов, как guest_carts.expires_at по умолчанию.
GUEST_CART_TTL = 8 * 60 * 60

# Верхняя граница количества в одной позиции — то же ограничение, что у
# CHECK-констрейнтов guest_cart_items и cart_items.
MAX_QTY = 99

_ITEMS_SQL = """
SELECT
    gci.variant_id,
    gci.qty,
    COALESCE(v.price, p.price) AS price,
    p.id   AS product_id,
    p.name AS product_name,
    p.photo,
    v.material,
    v.color
FROM guest_cart_items AS gci
JOIN product_variants AS v ON v.id = gci.variant_id
JOIN products AS p         ON p.id = v.product_id
WHERE gci.cart_id = %s
ORDER BY gci.variant_id
"""


def _cart_id_from_token(token: str | None) -> uuid.UUID | None:
    """Достать идентификатор корзины из подписанного токена.

    Любая проблема (нет токена, плохая подпись, истёк срок, в ``gid`` не
    UUID) означает «годного токена нет» — None. Это позволяет вызывающему
    коду не различать причины: во всех случаях нужна новая корзина.
    """
    payload = read_payload(token, max_age=GUEST_CART_TTL)
    if not payload:
        return None
    raw = payload.get(GUEST_ID_KEY)
    if not isinstance(raw, str):
        return None
    try:
        return uuid.UUID(raw)
    except ValueError:
        return None


def _guest_cart_is_alive(conn: Connection, cart_id: uuid.UUID) -> bool:
    """Есть ли корзина в guest_carts и не истёк ли её срок."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT 1 AS alive FROM guest_carts "
            "WHERE id = %s AND expires_at > now()",
            (cart_id,),
        )
        return cur.fetchone() is not None


def ensure_guest_cart(
    conn: Connection, token: str | None
) -> tuple[str, str]:
    """Вернуть действующую гостевую корзину или завести новую.

    Токен действителен, если подпись и срок в порядке, а запись guest_carts
    с этим id ещё не истекла. Тогда возвращается тот же токен: браузер не
    получает новую cookie на каждый запрос. В остальных случаях создаётся
    новая корзина (id выдаёт gen_random_uuid в базе) и подписывается новый
    токен.
    """
    cart_id = _cart_id_from_token(token)
    if (
        token is not None
        and cart_id is not None
        and _guest_cart_is_alive(conn, cart_id)
    ):
        return token, str(cart_id)

    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute("INSERT INTO guest_carts DEFAULT VALUES RETURNING id")
        row = cur.fetchone()

    cart_id = row["id"]
    new_token = sign_payload({GUEST_ID_KEY: str(cart_id)}, max_age=GUEST_CART_TTL)
    return new_token, str(cart_id)


def add_item(
    conn: Connection, cart_id: str, variant_id: int, qty: int
) -> None:
    """Добавить вариант в гостевую корзину, сложив с уже лежащим.

    Проверки: количество — целое от 1 до MAX_QTY, вариант существует, а
    суммарное количество не превышает остаток. Строка варианта читается
    с FOR UPDATE, поэтому два одновременных добавления не могут вместе
    превысить остаток. При нарушении — ValueError, запись не выполняется.
    """
    if isinstance(qty, bool) or not isinstance(qty, int):
        raise ValueError("количество должно быть целым числом")
    if not 1 <= qty <= MAX_QTY:
        raise ValueError(f"количество должно быть от 1 до {MAX_QTY}")

    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT stock FROM product_variants WHERE id = %s FOR UPDATE",
            (variant_id,),
        )
        variant = cur.fetchone()
        if variant is None:
            raise ValueError(f"вариант {variant_id} не найден")
        stock = variant["stock"]

        cur.execute(
            "SELECT qty FROM guest_cart_items "
            "WHERE cart_id = %s AND variant_id = %s FOR UPDATE",
            (cart_id, variant_id),
        )
        existing = cur.fetchone()
        current_qty = existing["qty"] if existing else 0

        new_qty = current_qty + qty
        limit = min(MAX_QTY, stock)
        if new_qty > limit:
            raise ValueError(
                f"вариант {variant_id}: в корзине уже {current_qty}, "
                f"доступно {stock} (максимум {limit})"
            )

        cur.execute(
            "INSERT INTO guest_cart_items (cart_id, variant_id, qty) "
            "VALUES (%s, %s, %s) "
            "ON CONFLICT (cart_id, variant_id) "
            "DO UPDATE SET qty = EXCLUDED.qty",
            (cart_id, variant_id, new_qty),
        )


def get_items(conn: Connection, cart_id: str) -> list[dict[str, Any]]:
    """Позиции гостевой корзины с действующей ценой и подписью варианта.

    Цена — COALESCE(v.price, p.price): если у варианта своей цены нет,
    берётся базовая цена товара. Порядок — по variant_id, чтобы страница
    корзины не переставляла позиции между запросами.
    """
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(_ITEMS_SQL, (cart_id,))
        return [dict(row) for row in cur.fetchall()]


def merge_on_login(
    conn: Connection, token: str | None, user_id: int
) -> int:
    """Однократно перенести гостевую корзину в корзину пользователя.

    Позиции гостевой корзины складываются с уже имеющимися у покупателя;
    итог ограничен min(99, stock) варианта, а распроданные варианты
    (stock = 0) не переносятся. После переноса ставится merged_user_id,
    поэтому повторный вызов с тем же токеном возвращает 0 и ничего не
    меняет — даже если вход был повторён из двух вкладок: строка
    guest_carts читается с FOR UPDATE, и второй вызов ждёт первого.

    Возвращает число перенесённых позиций (0 — если корзины нет, срок
    истёк или она уже слита).
    """
    cart_id = _cart_id_from_token(token)
    if cart_id is None:
        return 0

    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT merged_user_id FROM guest_carts WHERE id = %s FOR UPDATE",
            (cart_id,),
        )
        cart = cur.fetchone()
        if cart is None or cart["merged_user_id"] is not None:
            return 0

        cur.execute(
            "SELECT gci.variant_id, gci.qty, v.stock "
            "FROM guest_cart_items AS gci "
            "JOIN product_variants AS v ON v.id = gci.variant_id "
            "WHERE gci.cart_id = %s "
            "ORDER BY gci.variant_id "
            "FOR UPDATE OF gci",
            (cart_id,),
        )
        guest_items = cur.fetchall()

        moved = 0
        for item in guest_items:
            limit = min(MAX_QTY, item["stock"])
            if limit < 1:
                # Распроданный вариант в корзине иметь нельзя: qty >= 1.
                continue

            cur.execute(
                "SELECT qty FROM cart_items "
                "WHERE user_id = %s AND variant_id = %s FOR UPDATE",
                (user_id, item["variant_id"]),
            )
            existing = cur.fetchone()
            current_qty = existing["qty"] if existing else 0

            new_qty = min(current_qty + item["qty"], limit)

            cur.execute(
                "INSERT INTO cart_items (user_id, variant_id, qty) "
                "VALUES (%s, %s, %s) "
                "ON CONFLICT (user_id, variant_id) "
                "DO UPDATE SET qty = EXCLUDED.qty",
                (user_id, item["variant_id"], new_qty),
            )
            moved += 1

        cur.execute(
            "UPDATE guest_carts SET merged_user_id = %s WHERE id = %s",
            (user_id, cart_id),
        )

    return moved
