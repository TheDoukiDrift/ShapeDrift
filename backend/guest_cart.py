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
        Вернуть действующую корзину из токена (запись есть в guest_carts,
        expires_at > now() и корзина ещё не слита) или создать новую: INSERT
        в guest_carts, подписать новый токен. Срок жизни — GUEST_CART_TTL
        (8 часов). Слитая корзина действующей не считается: писать в неё
        больше нельзя, поэтому посетитель получает новую пустую.
    find_guest_cart(conn, token) -> str | None
        Найти действующую (не истёкшую и не слитую) гостевую корзину по
        токену, ничего не создавая. Нужна обработчикам, которые не должны
        заводить корзину на неудачный запрос (например, /cart/remove).
    add_item(conn, cart_id, variant_id, qty) -> None
        Добавить вариант к гостевой корзине, сложив с уже лежащим
        количеством. Количество должно быть целым 1..99 и не превышать
        остаток варианта; иначе ValueError. Скрытый товар
        (products.is_published = FALSE) в корзину не добавляется. Слитая
        корзина закрыта: GuestCartMerged, запись не выполняется.
    get_items(conn, cart_id) -> list[dict]
        Позиции корзины: variant_id, qty, действующая цена
        COALESCE(v.price, p.price), название товара и материал с цветом.
        Скрытые товары тоже показываются (признак is_published), чтобы
        покупатель видел, что именно мешает оформлению, и мог удалить
        позицию через remove_item.
    remove_item(conn, cart_id, variant_id) -> None
        Удалить позицию гостевой корзины. Скрытый товар удаляется так же,
        как обычный: иначе позиция осталась бы недоступной и неудаляемой.
        Слитая корзина закрыта: удаление ничего не меняет.
    merge_on_login(conn, token, user_id) -> int
        Однократно перенести позиции в cart_items пользователя, складывая
        количества с лимитом min(99, stock), и пометить merged_user_id.
        Скрытые товары не выбрасываются: они переносятся в корзину
        покупателя, где видны как недоступные и могут быть удалены, поэтому
        вход не теряет выбранное. Возвращает число перенесённых позиций;
        повторный вызов — 0.

Сериализация. Гостевая корзина меняется под блокировкой своей строки
guest_carts: add_item, set_quantity и remove_item берут FOR UPDATE,
merge_on_login — FOR UPDATE. Это сериализует изменение expiry и перенос.
Поэтому добавление либо целиком попадает в перенос, либо
получает GuestCartMerged: обработчик не заводит новую корзину (клиент уже
вошёл, и позиция осела бы в корзине-сироте), а просит обновить страницу и
повторить добавление. Проверка и запись в слитую корзину не расходятся.
Остатки вариантов читаются с FOR UPDATE в порядке (p.id, variant_id) — том
же, что и в shop.checkout, — поэтому перенос не пересекается с оформлением
заказа и не образует взаимной блокировки: второй ждёт коммита первого и
видит уже изменённый остаток.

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

from backend import stl_orders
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


class GuestCartMerged(ValueError):
    """Гостевая корзина уже перенесена в аккаунт: запись в неё запрещена.

    Наследуется от ValueError, чтобы обработчики, ловящие ошибки ввода,
    случайно не превращали это в 500. Отдельный класс нужен вызывающему:
    на слитую корзину нельзя молча заводить новую. Запись в неё не
    выполняется, а HTTP-обработчик отвечает 409 и просит обновить страницу
    и повторить добавление: новая гостевая корзина осталась бы сиротой у
    уже вошедшего покупателя.
    """


_ITEMS_SQL = """
SELECT
    gci.variant_id,
    gci.qty,
    COALESCE(v.price, p.price) AS price,
    p.id   AS product_id,
    p.name AS product_name,
    p.photo,
    p.is_published,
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
    """Есть ли корзина в guest_carts, не истекла ли она и не слита ли.

    Слитая корзина (merged_user_id не NULL) уже перенесена в аккаунт:
    писать в неё нельзя, поэтому действующей она не считается.
    """
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT 1 AS alive FROM guest_carts "
            "WHERE id = %s AND expires_at > now() AND merged_user_id IS NULL",
            (cart_id,),
        )
        return cur.fetchone() is not None


def find_guest_cart(conn: Connection, token: str | None) -> str | None:
    """Найти действующую гостевую корзину по токену, ничего не создавая.

    Действующая — подпись и срок токена в порядке, строка guest_carts ещё
    не истекла и не помечена merged_user_id. Любая причина отказа даёт None,
    поэтому /cart/remove на просроченный или слитый токен просто ничего не
    делает и не заводит новую корзину.
    """
    cart_id = _cart_id_from_token(token)
    if cart_id is None:
        return None
    if not _guest_cart_is_alive(conn, cart_id):
        return None
    return str(cart_id)


def _lock_guest_cart(
    cur, cart_id: str, *, for_update: bool = False
) -> dict[str, Any] | None:
    """Прочитать строку guest_carts с блокировкой нужной силы.

    Изменяющие операции берут ``FOR UPDATE`` сразу, чтобы не было upgrade
    deadlock при продлении expires_at. После ожидания проверяются merged/expiry.
    """
    clause = "FOR UPDATE" if for_update else "FOR SHARE"
    cur.execute(
        f"SELECT merged_user_id FROM guest_carts WHERE id = %s {clause}",
        (cart_id,),
    )
    row = cur.fetchone()
    if row is not None:
        cur.execute(
            "SELECT expires_at > clock_timestamp() AS alive "
            "FROM guest_carts WHERE id = %s",
            (cart_id,),
        )
        row["alive"] = cur.fetchone()["alive"]
    return row


def _refresh_guest_cart(cur, cart_id: str) -> str:
    """Продлить корзину от времени операции и вернуть обновлённую cookie."""
    cur.execute(
        "UPDATE guest_carts "
        "SET expires_at = statement_timestamp() + (%s * INTERVAL '1 second') "
        "WHERE id = %s RETURNING id",
        (GUEST_CART_TTL, cart_id),
    )
    row = cur.fetchone()
    if row is None:
        raise ValueError("Гостевая корзина недоступна")
    return sign_payload({GUEST_ID_KEY: str(cart_id)}, max_age=GUEST_CART_TTL)


def ensure_guest_cart(
    conn: Connection, token: str | None
) -> tuple[str, str]:
    """Вернуть действующую гостевую корзину или завести новую.

    Токен действителен, если подпись и срок в порядке, а запись guest_carts
    с этим id ещё не истекла и не помечена merged_user_id. Тогда
    возвращается тот же токен: браузер не получает новую cookie на каждый
    запрос. В остальных случаях создаётся новая корзина (id выдаёт
    gen_random_uuid в базе) и подписывается новый токен.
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


def add_stl(conn: Connection, cart_id: str, **print_data) -> tuple[int, str]:
    with conn.cursor(row_factory=dict_row) as cur:
        cart = _lock_guest_cart(cur, cart_id, for_update=True)
        if cart and cart["merged_user_id"] is not None:
            raise GuestCartMerged("Гостевая корзина уже перенесена. Обновите страницу.")
        if not cart or not cart["alive"]:
            raise ValueError("Гостевая корзина недоступна")
        print_id = stl_orders.add(conn, cart_id=cart_id, **print_data)
        return print_id, _refresh_guest_cart(cur, cart_id)


def remove_stl(conn: Connection, cart_id: str, print_id: int) -> str | None:
    with conn.cursor(row_factory=dict_row) as cur:
        cart = _lock_guest_cart(cur, cart_id, for_update=True)
        if not cart or not cart["alive"] or cart["merged_user_id"] is not None:
            return None
        if not stl_orders.remove(conn, print_id, cart_id=cart_id):
            return None
        return _refresh_guest_cart(cur, cart_id)


def add_item(
    conn: Connection, cart_id: str, variant_id: int, qty: int
) -> str:
    """Добавить вариант в гостевую корзину, сложив с уже лежащим.

    Проверки: количество — целое от 1 до MAX_QTY, вариант существует и его
    товар опубликован, а суммарное количество не превышает остаток. Товар
    читается с FOR SHARE, а строка варианта — с FOR UPDATE: два одновременных
    добавления не могут вместе превысить остаток, и конкурентное
    ``UPDATE products SET is_published = FALSE`` ждёт коммита, а не проходит
    между проверкой и записью.
    Первой берётся строка guest_carts с FOR UPDATE, чтобы продлить expiry
    без upgrade deadlock. Если корзина уже слита
    (merge_on_login держит FOR UPDATE), добавление ждёт коммита переноса и
    затем получает GuestCartMerged вместо записи в закрытую корзину.
    Блокировки берутся в порядке корзина → товар → вариант → позиция.
    При нарушении — ValueError, запись не выполняется.
    """
    if isinstance(qty, bool) or not isinstance(qty, int):
        raise ValueError("количество должно быть целым числом")
    if not 1 <= qty <= MAX_QTY:
        raise ValueError(f"количество должно быть от 1 до {MAX_QTY}")

    with conn.cursor(row_factory=dict_row) as cur:
        cart = _lock_guest_cart(cur, cart_id, for_update=True)
        if cart is None:
            raise ValueError(f"гостевая корзина {cart_id} не найдена")
        if cart["merged_user_id"] is not None:
            raise GuestCartMerged(
                "гостевая корзина уже перенесена в аккаунт"
            )
        if not cart["alive"]:
            raise ValueError("Гостевая корзина истекла")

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
            raise ValueError(f"вариант {variant_id} не найден")
        if not variant["is_published"]:
            raise ValueError(f"вариант {variant_id}: товар снят с продажи")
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
        refreshed_token = _refresh_guest_cart(cur, cart_id)
    return refreshed_token


def get_items(conn: Connection, cart_id: str) -> list[dict[str, Any]]:
    """Позиции гостевой корзины с действующей ценой и подписью варианта.

    Цена — COALESCE(v.price, p.price): если у варианта своей цены нет,
    берётся базовая цена товара. Порядок — по variant_id, чтобы страница
    корзины не переставляла позиции между запросами. Скрытые товары
    возвращаются вместе с остальными: страница показывает их как
    недоступные, а покупатель может удалить позицию.
    """
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(_ITEMS_SQL, (cart_id,))
        return [dict(row) for row in cur.fetchall()]


def count_items(conn: Connection, cart_id: str) -> int:
    """Суммарное количество единиц в гостевой корзине.

    Нужен значку в шапке витрины: COUNT по guest_cart_items дешевле, чем
    get_items с ценой и товаром, и ничего не создаёт. Скрытые позиции тоже
    считаются — в /cart они остаются в корзине и входят в cart_count.
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT COALESCE(SUM(qty), 0) AS total "
            "FROM guest_cart_items WHERE cart_id = %s",
            (cart_id,),
        )
        row = cur.fetchone()
    return int(row["total"] or 0)


def remove_item(conn: Connection, cart_id: str, variant_id: int) -> str | None:
    """Удалить позицию гостевой корзины.

    Удаление идёт по ключу (cart_id, variant_id), поэтому не зависит от
    того, опубликован ли товар: недоступную позицию тоже нужно уметь
    убрать. Отсутствующая строка — не ошибка (повторный запрос формы).
    Слитая корзина закрыта: после merge_on_login удалять в ней нечего, и
    запрос ничего не меняет. Строка guest_carts берётся с FOR UPDATE, чтобы
    успешное удаление атомарно продлило срок и не пересеклось с переносом.
    """
    with conn.cursor(row_factory=dict_row) as cur:
        cart = _lock_guest_cart(cur, cart_id, for_update=True)
        if (
            cart is None
            or cart["merged_user_id"] is not None
            or not cart["alive"]
        ):
            return None
        cur.execute(
            "DELETE FROM guest_cart_items "
            "WHERE cart_id = %s AND variant_id = %s",
            (cart_id, variant_id),
        )
        if cur.rowcount == 0:
            return None
        refreshed_token = _refresh_guest_cart(cur, cart_id)
    return refreshed_token


def set_quantity(
    conn: Connection, cart_id: str, variant_id: int, quantity: int
) -> str:
    """Установить точное количество доступной позиции гостевой корзины."""
    if isinstance(quantity, bool) or not isinstance(quantity, int):
        raise ValueError("количество должно быть целым числом")
    if not 1 <= quantity <= MAX_QTY:
        raise ValueError(f"количество должно быть от 1 до {MAX_QTY}")

    with conn.cursor(row_factory=dict_row) as cur:
        cart = _lock_guest_cart(cur, cart_id, for_update=True)
        if cart is None or cart["merged_user_id"] is not None:
            raise ValueError("Гостевая корзина недоступна")
        if not cart["alive"]:
            raise ValueError("Гостевая корзина истекла")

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
            "UPDATE guest_cart_items SET qty = %s "
            "WHERE cart_id = %s AND variant_id = %s",
            (quantity, cart_id, variant_id),
        )
        if cur.rowcount == 0:
            raise ValueError("Позиция не найдена в корзине")
        refreshed_token = _refresh_guest_cart(cur, cart_id)
    return refreshed_token


def merge_on_login(
    conn: Connection, token: str | None, user_id: int
) -> int:
    """Однократно перенести гостевую корзину в корзину пользователя.

    Позиции гостевой корзины складываются с уже имеющимися у покупателя;
    итог ограничен min(99, stock) варианта, а распроданные варианты
    (stock = 0) не переносятся. Скрытые товары, наоборот, переносятся:
    вход не должен терять выбранное, а в корзине покупателя такая позиция
    видна как недоступная и удаляется через remove_item. Строки товаров
    читаются с FOR SHARE, поэтому конкурентное изменение is_published
    ждёт коммита переноса, и решение о переносе не расходится с данными.

    Порядок блокировок: guest_carts (FOR UPDATE) → товары (FOR SHARE, по
    p.id) → варианты (FOR UPDATE, по p.id и variant_id) → cart_items.
    Корзина блокируется первой, поэтому add_item и remove_item (FOR SHARE)
    ждут переноса и после него видят merged_user_id, а не пишут в закрытую
    корзину. Варианты блокируются до чтения остатка — тем же FOR UPDATE и в
    том же порядке, что и shop.checkout, — поэтому одновременный заказ не
    уменьшит остаток между проверкой и записью, а количество из гостевой
    корзины не потеряется. Уже лежащее количество покупателя при переносе
    не уменьшается: если остаток стал меньше корзины, сохраняется текущее
    количество, а не урезается молча.

    После переноса ставится merged_user_id, поэтому повторный вызов с тем
    же токеном возвращает 0 и ничего не меняет — даже если вход был
    повторён из двух вкладок: строка guest_carts читается с FOR UPDATE,
    и второй вызов ждёт первого.

    Возвращает число перенесённых позиций (0 — если корзины нет, срок
    истёк или она уже слита).
    """
    cart_id = _cart_id_from_token(token)
    if cart_id is None:
        return 0

    with conn.cursor(row_factory=dict_row) as cur:
        cart = _lock_guest_cart(cur, str(cart_id), for_update=True)
        if (
            cart is None
            or cart["merged_user_id"] is not None
            or not cart["alive"]
        ):
            return 0

        # Товары — FOR SHARE в порядке p.id: скрытие товара ждёт коммита
        # переноса. Варианты — FOR UPDATE в порядке (p.id, variant_id), как
        # в shop.checkout: остаток читается уже под блокировкой, поэтому
        # незавершённый заказ не изменит его между проверкой и записью в
        # cart_items, и встречный порядок блокировок не даёт deadlock.
        cur.execute(
            "SELECT p.id "
            "FROM guest_cart_items AS gci "
            "JOIN product_variants AS v ON v.id = gci.variant_id "
            "JOIN products AS p ON p.id = v.product_id "
            "WHERE gci.cart_id = %s "
            "ORDER BY p.id "
            "FOR SHARE OF p",
            (cart_id,),
        )
        cur.fetchall()

        cur.execute(
            "SELECT v.id "
            "FROM guest_cart_items AS gci "
            "JOIN product_variants AS v ON v.id = gci.variant_id "
            "JOIN products AS p ON p.id = v.product_id "
            "WHERE gci.cart_id = %s "
            "ORDER BY p.id, v.id "
            "FOR UPDATE OF v",
            (cart_id,),
        )
        cur.fetchall()

        # Строка guest_carts держится FOR UPDATE, поэтому позиции ниже
        # зафиксированы: add_item и remove_item ждут коммита переноса.
        cur.execute(
            "SELECT gci.variant_id, gci.qty, v.stock "
            "FROM guest_cart_items AS gci "
            "JOIN product_variants AS v ON v.id = gci.variant_id "
            "WHERE gci.cart_id = %s "
            "ORDER BY gci.variant_id",
            (cart_id,),
        )
        guest_items = cur.fetchall()

        moved = 0
        for item in guest_items:
            limit = min(MAX_QTY, item["stock"])
            if limit < 1:
                # Распроданный вариант в корзину иметь нельзя: qty >= 1.
                continue

            cur.execute(
                "SELECT qty FROM cart_items "
                "WHERE user_id = %s AND variant_id = %s FOR UPDATE",
                (user_id, item["variant_id"]),
            )
            existing = cur.fetchone()
            current_qty = existing["qty"] if existing else 0

            # current_qty может быть больше остатка, если склад уменьшили
            # после того, как покупатель набрал корзину. Перенос не должен
            # урезать уже выбранное: max() сохраняет текущее количество.
            new_qty = max(current_qty, min(current_qty + item["qty"], limit))

            cur.execute(
                "INSERT INTO cart_items (user_id, variant_id, qty) "
                "VALUES (%s, %s, %s) "
                "ON CONFLICT (user_id, variant_id) "
                "DO UPDATE SET qty = EXCLUDED.qty",
                (user_id, item["variant_id"], new_qty),
            )
            moved += 1

        # Как и checkout, блокируем покупателя после товарных вариантов.
        stl_orders.lock_user(conn, user_id)
        cur.execute(
            "UPDATE stl_prints SET guest_cart_id = NULL, user_id = %s "
            "WHERE guest_cart_id = %s",
            (user_id, cart_id),
        )
        cur.execute(
            "UPDATE guest_carts SET merged_user_id = %s WHERE id = %s",
            (user_id, cart_id),
        )

    return moved
