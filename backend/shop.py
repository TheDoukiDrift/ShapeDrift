"""Корзина и оформление заказов.

Модуль хранит позиции корзины в таблице cart_items, пересчитывает итоговую
сумму и оформляет заказ в одной транзакции: запись в orders и order_items,
списание остатков, списание и начисление баллов, удаление заказанных позиций
из корзины. В заказ сохраняются получатель и адрес доставки (orders.recipient_name,
orders.address) — это обязательные поля формы оформления. Каждая позиция
order_items хранит variant_id, чтобы при отмене или отклонении заказа вернуть
остаток именно тому варианту, который купили, и снимок названия, подписи,
фото и цены на момент покупки.

Остатки читаются через SELECT ... FOR UPDATE OF product_variants, поэтому два
одновременных заказа не продадут одну и ту же единицу товара: второй ждёт
фиксации первого и затем видит уже уменьшенный остаток. Строки products при
этом читаются с FOR SHARE: скрыть товар (is_published = FALSE) можно только
после коммита текущего заказа. Возврат остатков (_refund) берёт те же строки
вариантов с FOR UPDATE и в том же порядке (product_id, variant_id), поэтому
возврат и заказ не образуют взаимной блокировки.

Контракт (имя — назначение):

    checkout(conn, user_id, recipient_name, address,
             points_to_spend=0, checkout_token=None) -> dict
        Оформить заказ из корзины покупателя. Возвращает заказ (dict) вместе
        с позициями в ключе ``items``. Транзакция одна: цены пересчитываются
        как COALESCE(v.price, p.price), проверяется остаток, списываются
        баллы не больше min(баланс, floor(30 % суммы товаров)), пишется
        orders(total, points_spent, points_earned = floor(5 % от (сумма −
        списано))), order_items со снимками, остаток уменьшается, проводка
        spend и баланс меняются, заказанные позиции удаляются из корзины.
        Ошибка — откат, частичных изменений нет.
    get_user_orders(conn, user_id) -> list[dict]
        Заказы покупателя от новых к старым.
    get_order(conn, order_id, user_id) -> dict | None
        Заказ только своего покупателя; чужой и несуществующий — None.
    order_positions(conn, order_id) -> list[dict]
        Позиции заказа (снимки на момент покупки).
    cancel_order(conn, order_id, user_id=None, *, by_admin=False) -> bool
        Отменить заказ и однократно вернуть остатки и баллы. Покупатель может
        отменить только 'new', администратор — 'new' и 'accepted'. Повторный
        вызов — False: двойного возврата нет.
    admin_set_status(conn, order_id, new_status) -> bool
        Сменить статус по допустимым переходам:
        new → accepted/rejected/cancelled, accepted → completed/rejected/
        cancelled. completed начисляет 5 % баллов однократно; rejected и
        cancelled (обе ветки — закрытие заказа) возвращают остатки и баллы
        той же логикой, что cancel_order. Невалидный переход — False.

Идемпотентность оформления. Повторный checkout с тем же checkout_token не
создаёт второй заказ, а возвращает уже существующий (тот же покупатель).
Токен, который уже принадлежит другому покупателю, — ValueError: чужой заказ
по подделанному токену не отдаётся.

Функции только выполняют SQL и проверки; commit/rollback остаётся за
вызывающим (backend.database.connection делает это на границе запроса).
Каждая функция оборачивает свою работу в conn.transaction(): при вызове внутри
уже открытой транзакции это SAVEPOINT, поэтому ошибка откатывает только
изменения функции и не ломает внешнюю транзакцию.

Назначение модуля по методичке: собрать операции покупки в одном месте, где
границы транзакции и блокировки строк заданы явно, а страницы каталога и
корзины только вызывают готовые функции.
"""

from __future__ import annotations

import uuid
from decimal import ROUND_FLOOR, Decimal
from typing import Any

import psycopg
from backend import stl_orders
from psycopg import Connection
from psycopg.rows import dict_row

# Доля суммы товаров, которую можно оплатить баллами (не более 30 %).
POINTS_SPEND_LIMIT = Decimal("0.30")

# Доля суммы заказа, которая начисляется баллами после выполнения.
POINTS_EARN_RATE = Decimal("0.05")

# Статусы, в которых покупатель ещё может отменить заказ; администратор
# может отменить и принятый заказ (new/accepted).
_BUYER_CANCELLABLE = frozenset({"new"})
_ADMIN_CANCELLABLE = frozenset({"new", "accepted"})

# Допустимые переходы статусов для admin_set_status.
_TRANSITIONS: dict[str, frozenset[str]] = {
    "new": frozenset({"accepted", "rejected", "cancelled"}),
    "accepted": frozenset({"completed", "rejected", "cancelled"}),
}

_ORDER_COLUMNS = """
    id, user_id, recipient_name, address, status, total,
    points_spent, points_earned, checkout_token, created_at
"""

# Корзина с блокировкой строк вариантов и товаров. FOR UPDATE OF v держит
# блокировку на product_variants: остаток — именно то, что делят два
# одновременных заказа. FOR SHARE OF p держит товар до конца транзакции,
# поэтому проверка is_published ниже не может быть опровергнута чужим
# UPDATE products ... SET is_published = FALSE: админский UPDATE ждёт коммита,
# а не проскакивает между выборкой и вставкой заказа.
# Скрытые товары (is_published = FALSE) не отбрасываются молча: checkout
# отклоняет заказ целиком, а строка остаётся в корзине, где её видно и можно
# удалить (см. guest_cart.get_items и main._user_cart_rows).
# Порядок захвата блокировок — товар (p.id), затем вариант (ci.variant_id):
# ORDER BY p.id, ci.variant_id вместе с порядком FOR SHARE OF p / FOR UPDATE
# OF v делает его детерминированным и исключает взаимную блокировку двух
# заказов с общими товарами и вариантами. Тот же порядок «товар → вариант →
# cart_items» соблюдают guest_cart.add_item, _add_user_item и merge_on_login.
_LOCK_CART_SQL = """
SELECT
    ci.variant_id,
    ci.qty,
    v.stock,
    v.material,
    v.color,
    v.material || ' / ' || v.color AS variant_label,
    p.name  AS product_name,
    p.photo,
    p.is_published,
    COALESCE(v.price, p.price) AS price
FROM cart_items AS ci
JOIN product_variants AS v ON v.id = ci.variant_id
JOIN products AS p         ON p.id = v.product_id
WHERE ci.user_id = %s
ORDER BY p.id, ci.variant_id
FOR SHARE OF p
FOR UPDATE OF v
"""


def _floor(value: Decimal) -> int:
    """Округлить денежную долю вниз до целых баллов (floor, не round)."""
    return int(value.to_integral_value(rounding=ROUND_FLOOR))


def _normalize_token(checkout_token: str | uuid.UUID | None) -> uuid.UUID:
    """Привести токен формы к UUID; None — выдать новый.

    Битый токен — ошибка клиента, а не повод молча оформить заказ: ValueError
    вызывающий код превращает в сообщение формы.
    """
    if checkout_token is None:
        return uuid.uuid4()
    if isinstance(checkout_token, uuid.UUID):
        return checkout_token
    try:
        return uuid.UUID(str(checkout_token).strip())
    except (ValueError, AttributeError, TypeError):
        raise ValueError("Некорректный checkout_token") from None


def _serialize_order(row: dict[str, Any]) -> dict[str, Any]:
    """Заказ как dict с токеном-строкой (UUID не сериализуется в JSON)."""
    order = dict(row)
    token = order.get("checkout_token")
    if token is not None and not isinstance(token, str):
        order["checkout_token"] = str(token)
    return order


def _fetch_order_by_token(
    conn: Connection, token: uuid.UUID
) -> dict[str, Any] | None:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"SELECT {_ORDER_COLUMNS} FROM orders WHERE checkout_token = %s",
            (token,),
        )
        row = cur.fetchone()
    return dict(row) if row is not None else None


def _lock_order(conn: Connection, order_id: int) -> dict[str, Any] | None:
    """Прочитать заказ с блокировкой строки: статус меняется только один раз."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"SELECT {_ORDER_COLUMNS} FROM orders WHERE id = %s FOR UPDATE",
            (order_id,),
        )
        row = cur.fetchone()
    return dict(row) if row is not None else None


def _with_positions(conn: Connection, order: dict[str, Any]) -> dict[str, Any]:
    result = _serialize_order(order)
    result["items"] = order_positions(conn, result["id"])
    return result


def _insert_order(
    conn: Connection,
    *,
    user_id: int,
    token: uuid.UUID,
    recipient_name: str,
    address: str,
    goods_total: Decimal,
    points_spent: int,
    points_earned: int,
    items: list[dict[str, Any]],
    print_ids: list[int],
) -> dict[str, Any]:
    """Вставить заказ и всё, что меняется вместе с ним, в текущей транзакции."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"""
            INSERT INTO orders (
                user_id, recipient_name, address, total,
                points_spent, points_earned, checkout_token
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            RETURNING {_ORDER_COLUMNS}
            """,
            (
                user_id,
                recipient_name,
                address,
                goods_total,
                points_spent,
                points_earned,
                token,
            ),
        )
        order = dict(cur.fetchone())
        order_id = order["id"]
        stl_orders.move_to_order(conn, user_id, order_id, print_ids)

        cur.executemany(
            """
            INSERT INTO order_items (
                order_id, variant_id, product_name, variant_label, photo, price, qty
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            """,
            [
                (
                    order_id,
                    item["variant_id"],
                    item["product_name"],
                    item["variant_label"],
                    item["photo"],
                    item["price"],
                    item["qty"],
                )
                for item in items
            ],
        )

        # Остаток уже проверен под FOR UPDATE; CHECK stock >= 0 остаётся
        # последней страховкой от ошибки в логике.
        for item in items:
            cur.execute(
                "UPDATE product_variants SET stock = stock - %s WHERE id = %s",
                (item["qty"], item["variant_id"]),
            )

        if points_spent > 0:
            # Списание хранится со знаком минус (CHECK points_ledger_amount_sign).
            cur.execute(
                "INSERT INTO points_ledger (order_id, kind, amount) "
                "VALUES (%s, 'spend', %s)",
                (order_id, -points_spent),
            )
            cur.execute(
                "UPDATE users SET points_balance = points_balance - %s "
                "WHERE id = %s",
                (points_spent, user_id),
            )

        # Позиции, вошедшие в заказ, убираем из корзины. Удаляются только они,
        # а не все строки покупателя: позиция, добавленная параллельно после
        # выборки, не должна пропасть.
        cur.execute(
            "DELETE FROM cart_items "
            "WHERE user_id = %s AND variant_id = ANY(%s::bigint[])",
            (user_id, [item["variant_id"] for item in items]),
        )

    return order


def checkout(
    conn: Connection,
    user_id: int,
    recipient_name: str,
    address: str,
    points_to_spend: int = 0,
    checkout_token: str | uuid.UUID | None = None,
) -> dict[str, Any]:
    """Оформить заказ из корзины покупателя одной транзакцией.

    Повторный вызов с тем же ``checkout_token`` возвращает уже созданный заказ
    (идемпотентность повторной отправки формы); чужой токен — ValueError.
    Пустая корзина, нехватка остатка и слишком большое списание баллов тоже
    ValueError, при этом изменения откатываются. Скрытые товары
    (``products.is_published = FALSE``) отклоняют заказ целиком: частичного
    заказа нет, а строки остаются в корзине, где их видно и можно удалить.

    Возвращает словарь заказа с позициями в ``items``.
    """
    if isinstance(points_to_spend, bool) or not isinstance(points_to_spend, int):
        raise ValueError("Списание баллов должно быть целым числом")
    if points_to_spend < 0:
        raise ValueError("Списание баллов не может быть отрицательным")

    recipient_name = (recipient_name or "").strip()
    address = (address or "").strip()
    if not recipient_name:
        raise ValueError("Не указано имя получателя")
    if not address:
        raise ValueError("Не указан адрес доставки")

    token = _normalize_token(checkout_token)

    with conn.transaction():
        existing = _fetch_order_by_token(conn, token)
        if existing is not None:
            if existing["user_id"] != user_id:
                raise ValueError("checkout_token уже использован другим покупателем")
            return _with_positions(conn, existing)

        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(_LOCK_CART_SQL, (user_id,))
            rows = cur.fetchall()
        # Блокировки взяты в порядке (товар, вариант) — так он детерминирован.
        # Порядок позиций заказа остаётся прежним: по variant_id.
        items = sorted((dict(row) for row in rows), key=lambda row: row["variant_id"])

        # Блокируем аккаунт после вариантов: он также сериализует изменения
        # STL-корзины и заказы, состоящие только из услуг.
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                "SELECT points_balance FROM users WHERE id = %s FOR NO KEY UPDATE",
                (user_id,),
            )
            user_row = cur.fetchone()

        # Пока ждали блокировки, параллельный запрос с тем же
        # токеном мог успеть зафиксировать заказ (и очистить корзину). Тогда
        # повторная отправка формы должна вернуть его, а не «корзина пуста».
        existing = _fetch_order_by_token(conn, token)
        if existing is not None:
            if existing["user_id"] != user_id:
                raise ValueError("checkout_token уже использован другим покупателем")
            return _with_positions(conn, existing)

        print_items = stl_orders.cart_rows(conn, uid=user_id)
        if not items and not print_items:
            raise ValueError("Корзина пуста")

        # Скрытый товар не продаётся, но и не выбрасывается из корзины молча:
        # иначе покупатель получил бы частичный заказ и не заметил потерю.
        # Заказ отклоняется целиком, позиции остаются и доступны для удаления.
        hidden_names = sorted(
            {item["product_name"] for item in items if not item["is_published"]}
        )
        if hidden_names:
            raise ValueError(
                "В корзине есть товары, снятые с продажи: "
                + ", ".join(hidden_names)
                + ". Удалите их, чтобы оформить заказ."
            )

        # Остаток проверяется уже под блокировкой строк вариантов.
        for item in items:
            if item["stock"] < item["qty"]:
                raise ValueError(
                    f"Недостаточно остатка: {item['product_name']}"
                )

        goods_total = sum(
            (item["price"] * item["qty"] for item in items + print_items), Decimal("0")
        )

        if user_row is None:
            raise ValueError("Покупатель не найден")

        balance = user_row["points_balance"]
        max_spend = min(balance, _floor(goods_total * POINTS_SPEND_LIMIT))
        if points_to_spend > max_spend:
            raise ValueError(
                "Баллами можно оплатить не больше "
                f"{max_spend} (не более 30 % суммы и не больше баланса)"
            )

        points_earned = _floor(
            (goods_total - Decimal(points_to_spend)) * POINTS_EARN_RATE
        )

        try:
            # Вложенная транзакция — SAVEPOINT: гонка двух одинаковых токенов
            # откатывает только вставку, не внешнюю транзакцию.
            with conn.transaction():
                order = _insert_order(
                    conn,
                    user_id=user_id,
                    token=token,
                    recipient_name=recipient_name,
                    address=address,
                    goods_total=goods_total,
                    points_spent=points_to_spend,
                    points_earned=points_earned,
                    items=items,
                    print_ids=[row["stl_id"] for row in print_items],
                )
        except psycopg.errors.UniqueViolation:
            # Параллельный запрос с тем же токеном успел вставить заказ первым
            # и зафиксировал его — UNIQUE дождался коммита, строка видна.
            existing = _fetch_order_by_token(conn, token)
            if existing is not None and existing["user_id"] == user_id:
                return _with_positions(conn, existing)
            raise ValueError(
                "checkout_token уже использован другим покупателем"
            ) from None

        return _with_positions(conn, order)


def get_user_orders(conn: Connection, user_id: int) -> list[dict[str, Any]]:
    """Заказы покупателя от новых к старым."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"""
            SELECT {_ORDER_COLUMNS}
            FROM orders
            WHERE user_id = %s
            ORDER BY created_at DESC, id DESC
            """,
            (user_id,),
        )
        return [_serialize_order(row) for row in cur.fetchall()]


def get_order(
    conn: Connection, order_id: int, user_id: int
) -> dict[str, Any] | None:
    """Заказ только своего покупателя: чужой и несуществующий — None."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"""
            SELECT {_ORDER_COLUMNS}
            FROM orders
            WHERE id = %s AND user_id = %s
            """,
            (order_id, user_id),
        )
        row = cur.fetchone()
    return _serialize_order(row) if row is not None else None


def order_positions(conn: Connection, order_id: int) -> list[dict[str, Any]]:
    """Позиции заказа — снимок названия, подписи, фото и цены на момент покупки."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT id, variant_id, product_name, variant_label, photo, price, qty
            FROM order_items
            WHERE order_id = %s
            ORDER BY id
            """,
            (order_id,),
        )
        items = [dict(row) for row in cur.fetchall()]
    return items + stl_orders.order_items(conn, [order_id])


def _refund(conn: Connection, order: dict[str, Any]) -> None:
    """Вернуть остатки и списанные баллы ровно один раз.

    Защита двойного возврата двойная: статус заказа уже терминальный (повторный
    вызов вернёт False до сюда), а UNIQUE (order_id, kind) в points_ledger не
    даст вставить вторую проводку refund. Баланс увеличивается только когда
    проводка действительно вставлена.

    Строки вариантов блокируются сразу и в том же порядке, что checkout и
    guest_cart.merge_on_login, — (product_id, variant_id). Порядок «товар →
    вариант», а не по номеру variant_id, обязателен: иначе встречные возврат и
    заказ с общими вариантами берут блокировки в обратном порядке и могут
    взаимно заблокироваться. UPDATE идёт по уже заблокированным строкам, новых
    блокировок в другом порядке он не берёт.
    """
    order_id = order["id"]

    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT oi.variant_id, oi.qty
            FROM order_items AS oi
            JOIN product_variants AS v ON v.id = oi.variant_id
            WHERE oi.order_id = %s
            ORDER BY v.product_id, oi.variant_id
            FOR UPDATE OF v
            """,
            (order_id,),
        )
        items = cur.fetchall()
        for item in items:
            cur.execute(
                "UPDATE product_variants SET stock = stock + %s WHERE id = %s",
                (item["qty"], item["variant_id"]),
            )

    points_spent = order["points_spent"]
    if points_spent > 0:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO points_ledger (order_id, kind, amount) "
                "VALUES (%s, 'refund', %s) "
                "ON CONFLICT (order_id, kind) DO NOTHING RETURNING id",
                (order_id, points_spent),
            )
            if cur.fetchone() is not None:
                cur.execute(
                    "UPDATE users SET points_balance = points_balance + %s "
                    "WHERE id = %s",
                    (points_spent, order["user_id"]),
                )


def _award(conn: Connection, order: dict[str, Any]) -> None:
    """Начислить баллы за выполненный заказ однократно."""
    points_earned = order["points_earned"]
    if points_earned <= 0:
        # CHECK требует amount > 0: нулевую проводку не пишем.
        return
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO points_ledger (order_id, kind, amount) "
            "VALUES (%s, 'earn', %s) "
            "ON CONFLICT (order_id, kind) DO NOTHING RETURNING id",
            (order["id"], points_earned),
        )
        if cur.fetchone() is not None:
            cur.execute(
                "UPDATE users SET points_balance = points_balance + %s "
                "WHERE id = %s",
                (points_earned, order["user_id"]),
            )


def cancel_order(
    conn: Connection,
    order_id: int,
    user_id: int | None = None,
    *,
    by_admin: bool = False,
) -> bool:
    """Отменить заказ и вернуть остатки и баллы.

    Покупатель (``by_admin=False``) должен указать свой ``user_id`` и может
    отменить только заказ в статусе 'new'. Администратор (``by_admin=True``)
    может отменить 'new' и 'accepted', а ``user_id`` не проверяется.
    Повторная отмена (статус уже cancelled/rejected/completed) — False.
    """
    with conn.transaction():
        order = _lock_order(conn, order_id)
        if order is None:
            return False

        if by_admin:
            if order["status"] not in _ADMIN_CANCELLABLE:
                return False
        else:
            if user_id is None or order["user_id"] != user_id:
                return False
            if order["status"] not in _BUYER_CANCELLABLE:
                return False

        _refund(conn, order)
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE orders SET status = 'cancelled' WHERE id = %s",
                (order_id,),
            )

    return True


def admin_set_status(
    conn: Connection, order_id: int, new_status: str
) -> bool:
    """Сменить статус заказа по допустимому переходу.

    new → accepted/rejected/cancelled, accepted → completed/rejected/
    cancelled. completed начисляет баллы, rejected и cancelled возвращают
    остатки и баллы. Невалидный переход или неизвестный заказ — False.
    """
    with conn.transaction():
        order = _lock_order(conn, order_id)
        if order is None:
            return False

        if new_status not in _TRANSITIONS.get(order["status"], frozenset()):
            return False

        if new_status == "completed":
            _award(conn, order)
        elif new_status in ("rejected", "cancelled"):
            _refund(conn, order)

        with conn.cursor() as cur:
            cur.execute(
                "UPDATE orders SET status = %s WHERE id = %s",
                (new_status, order_id),
            )

    return True
