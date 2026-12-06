"""Хранение индивидуальной печати, отдельно от каталога и склада."""

from decimal import Decimal

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

MAX_CART_PRINTS = 3
_COLUMNS = """id AS stl_id, filename, material, scale_percent, layer_height,
              infill, dimensions_mm, price"""


def _owner(uid, cart_id):
    return ("user_id", uid) if uid is not None else ("guest_cart_id", cart_id)


def _label(row):
    dims = " × ".join(format(row["dimensions_mm"][axis], "g") for axis in ("x", "y", "z"))
    return (f"{row['material']} · {row['scale_percent']} % · {dims} мм · "
            f"слой {row['layer_height']:g} мм · заполнение {row['infill']:.0%}")


def cart_rows(conn, *, uid=None, cart_id=None):
    field, owner = _owner(uid, cart_id)
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(f"SELECT {_COLUMNS} FROM stl_prints WHERE {field} = %s ORDER BY id", (owner,))
        return [
            dict(row, product_name=f"Печать по STL — {row['filename']}",
                 name_en=f"STL printing — {row['filename']}", qty=1, custom_label=_label(row))
            for row in cur.fetchall()
        ]


def count(conn, *, uid=None, cart_id=None):
    field, owner = _owner(uid, cart_id)
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(f"SELECT count(*) AS total FROM stl_prints WHERE {field} = %s", (owner,))
        return cur.fetchone()["total"]


def lock_user(conn, uid):
    return conn.execute("SELECT id FROM users WHERE id = %s FOR NO KEY UPDATE", (uid,)).fetchone()


def add(conn, *, data, filename, material, layer, infill, estimate, uid=None, cart_id=None):
    # Вызывающий держит блокировку владельца до коммита, включая проверку лимита.
    field, owner = _owner(uid, cart_id)
    if count(conn, uid=uid, cart_id=cart_id) >= MAX_CART_PRINTS:
        raise ValueError(f"В корзине уже {MAX_CART_PRINTS} модели STL. Удалите одну, чтобы добавить новую.")
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"""INSERT INTO stl_prints
                ({field}, filename, data, material, scale_percent, layer_height, infill, dimensions_mm, price)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
            (owner, filename, data, material, estimate["scale_percent"], Decimal(str(layer)),
             Decimal(str(infill)), Jsonb(estimate["dimensions_mm"]), Decimal(str(estimate["price_rub"]))),
        )
        return cur.fetchone()["id"]


def remove(conn, print_id, *, uid=None, cart_id=None):
    field, owner = _owner(uid, cart_id)
    return bool(conn.execute(
        f"DELETE FROM stl_prints WHERE id = %s AND {field} = %s", (print_id, owner)
    ).rowcount)


def move_to_order(conn, user_id, order_id, print_ids):
    if print_ids:
        conn.execute(
            "UPDATE stl_prints SET user_id = NULL, order_id = %s "
            "WHERE user_id = %s AND id = ANY(%s::bigint[])",
            (order_id, user_id, print_ids),
        )


def order_items(conn, order_ids):
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"SELECT order_id, {_COLUMNS} FROM stl_prints WHERE order_id = ANY(%s::bigint[]) ORDER BY id",
            (order_ids,),
        )
        return [
            dict(row, product_name=f"Печать по STL — {row['filename']}", qty=1,
                 photo=None, variant_label=_label(row))
            for row in cur.fetchall()
        ]


def download(conn, order_id, print_id):
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT filename, data FROM stl_prints WHERE order_id = %s AND id = %s",
                    (order_id, print_id))
        return cur.fetchone()


def prune_expired_guests(conn):
    # Те же строки guest_carts блокируются при продлении и слиянии.
    return conn.execute(
        """WITH expired AS (
               SELECT g.id FROM guest_carts AS g
               WHERE g.expires_at <= clock_timestamp()
                 AND EXISTS (SELECT 1 FROM stl_prints AS p WHERE p.guest_cart_id = g.id)
               FOR UPDATE SKIP LOCKED
           )
           DELETE FROM stl_prints AS p USING expired
           WHERE p.guest_cart_id = expired.id"""
    ).rowcount
