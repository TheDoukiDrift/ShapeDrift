"""Тесты оформления заказов, статусов и баллов на живом PostgreSQL.

Набор поднимает временный кластер PostgreSQL 18 (nix shell
nixpkgs#postgresql_18) на порту 55445 в /tmp/opencode/pg-shop, применяет
database/schema.sql и проверяет контракт backend/shop.py:

    * полный чекаут: снимки позиций, списание остатка, баллы, очистка корзины;
    * блокировка FOR UPDATE: два покупателя и последний вариант;
    * ограничение списания баллов (30 % суммы и баланс) без частичных
      изменений при ошибке;
    * идемпотентность повторного checkout_token;
    * скрытый товар (is_published = FALSE) виден в корзине, удаляется,
      а checkout с ним отклоняется целиком, не создавая частичный заказ;
    * страница корзины блокирует оформление и считает итог/баллы только по
      доступным позициям, а /cart/remove не заводит корзину на плохой токен;
    * добавление в только что слитую корзину отвечает 409 и не заводит
      корзину-сироту вместо ложного успеха;
    * начисление 5 % только при completed и с округлением вниз;
    * отмена покупателем и администратором с однократным возвратом;
    * возврат остатков берёт блокировки вариантов в порядке
      (product_id, variant_id), как checkout и merge_on_login;
    * CHECK/UNIQUE в points_ledger.

Если PostgreSQL 18 или nix недоступны, набор пропускается: без базы
проверять транзакции и блокировки бессмысленно. Кластер останавливается и
каталог удаляется в teardown фикстуры.
"""

from __future__ import annotations

import os
import re
import shutil
import socket
import subprocess
import threading
import time
import uuid
from decimal import Decimal
from html.parser import HTMLParser
from pathlib import Path

import psycopg
import pytest
from itsdangerous.timed import TimestampSigner
from fastapi import HTTPException
from fastapi.testclient import TestClient
from psycopg import pq
from psycopg.rows import dict_row

import backend.main as main
from backend import config, guest_cart, security, shop, stl_orders

PROJECT_ROOT = Path(__file__).resolve().parents[1]
PG_ROOT = Path("/tmp/opencode/pg-shop")
PG_DATA = PG_ROOT / "data"
PG_SOCKET = PG_ROOT / "socket"
PG_LOG_FILE = PG_ROOT / "server.log"
PREFERRED_PORT = int(os.environ.get("SHOP_PG_PORT", "55445"))
PG_USER = "postgres"
PG_DB = "shop_test"
NIX_PACKAGE = "nixpkgs#postgresql_18"


# --- Временный кластер ------------------------------------------------------


def _postgres_bindir() -> Path | None:
    """Каталог bin с initdb версии 18 (nix) или initdb из PATH."""
    override = os.environ.get("SHOP_PG_BINDIR")
    if override and (Path(override) / "initdb").is_file():
        return Path(override)

    if shutil.which("nix"):
        try:
            completed = subprocess.run(
                ["nix", "shell", NIX_PACKAGE, "-c", "bash", "-c",
                 "command -v initdb"],
                capture_output=True,
                text=True,
                timeout=240,
                cwd=PROJECT_ROOT,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            completed = None
        if completed is not None and completed.returncode == 0:
            lines = [
                line.strip()
                for line in completed.stdout.splitlines()
                if line.strip()
            ]
            if lines and Path(lines[-1]).is_file():
                return Path(lines[-1]).parent

    on_path = shutil.which("initdb")
    return Path(on_path).parent if on_path else None


def _free_port(preferred: int) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", preferred))
        except OSError:
            sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _run(command: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(
        command, capture_output=True, text=True, timeout=timeout, check=False
    )


@pytest.fixture(scope="session")
def dsn() -> str:
    """Поднять временный кластер, применить схему и вернуть DSN."""
    bindir = _postgres_bindir()
    if bindir is None:
        pytest.skip("PostgreSQL не найден (ни nix shell, ни initdb в PATH)")

    initdb_bin = bindir / "initdb"
    pg_ctl_bin = bindir / "pg_ctl"
    createdb_bin = bindir / "createdb"
    for binary in (initdb_bin, pg_ctl_bin, createdb_bin):
        if not binary.is_file():
            pytest.skip(f"в {bindir} нет {binary.name}")

    shutil.rmtree(PG_ROOT, ignore_errors=True)
    PG_ROOT.mkdir(parents=True, exist_ok=True)
    PG_SOCKET.mkdir(parents=True, exist_ok=True)
    port = _free_port(PREFERRED_PORT)
    started = False

    try:
        initdb = _run(
            [
                str(initdb_bin),
                "-D",
                str(PG_DATA),
                "-U",
                PG_USER,
                "-A",
                "trust",
                "--no-locale",
                "--encoding=UTF8",
                "--no-sync",
            ]
        )
        if initdb.returncode != 0:
            pytest.skip(
                "initdb не запустился: "
                + " ".join((initdb.stderr or initdb.stdout).split())[:400]
            )

        start = _run(
            [
                str(pg_ctl_bin),
                "-D",
                str(PG_DATA),
                "-l",
                str(PG_LOG_FILE),
                "-o",
                f"-p {port} -h 127.0.0.1 -k {PG_SOCKET}",
                "-w",
                "start",
            ]
        )
        if start.returncode != 0:
            details = ""
            if PG_LOG_FILE.is_file():
                details = PG_LOG_FILE.read_text(encoding="utf-8", errors="replace")
            pytest.skip(
                "pg_ctl не поднял кластер: "
                + " ".join((start.stderr or details).split())[:400]
            )
        started = True

        createdb = _run(
            [
                str(createdb_bin),
                "-h",
                "127.0.0.1",
                "-p",
                str(port),
                "-U",
                PG_USER,
                PG_DB,
            ]
        )
        if createdb.returncode != 0:
            pytest.skip(
                "createdb не удался: "
                + " ".join(createdb.stderr.split())[:400]
            )

        url = f"postgresql://{PG_USER}@127.0.0.1:{port}/{PG_DB}"
        schema = (PROJECT_ROOT / "database" / "schema.sql").read_text(
            encoding="utf-8"
        )
        try:
            with psycopg.connect(url, autocommit=True, connect_timeout=5) as conn:
                conn.execute(schema)
        except psycopg.Error as exc:
            pytest.skip(f"схема не применилась: {exc}")

        yield url
    finally:
        if started:
            _run(
                [str(pg_ctl_bin), "-D", str(PG_DATA), "-m", "fast", "stop"],
                timeout=60,
            )
        shutil.rmtree(PG_ROOT, ignore_errors=True)


@pytest.fixture()
def conn(dsn: str):
    """Соединение на тест.

    Транзакция открывается заранее, поэтому checkout/cancel внутри неё идут
    через SAVEPOINT, а rollback в конце стирает все изменения теста — база
    остаётся чистой без TRUNCATE.
    """
    connection = psycopg.connect(dsn, row_factory=dict_row)
    connection.execute("SELECT 1")
    try:
        yield connection
    finally:
        connection.rollback()
        connection.close()


@pytest.fixture()
def web(dsn: str, monkeypatch) -> TestClient:
    """TestClient, направленный в тестовый кластер."""
    monkeypatch.setattr(config, "DATABASE_URL", dsn)
    return TestClient(main.app)


# --- Помощники --------------------------------------------------------------


def _add_user(conn, points: int = 0) -> int:
    phone = f"+79{uuid.uuid4().int % 10**9:09d}"
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "INSERT INTO users (phone, points_balance) VALUES (%s, %s) "
            "RETURNING id",
            (phone, points),
        )
        return cur.fetchone()["id"]


def _add_product(
    conn,
    *,
    price: str = "100.00",
    stock: int = 10,
    variant_price: str | None = None,
    name: str = "Ваза",
    photo: str | None = "vase.png",
    material: str = "PLA",
    color: str = "White",
    published: bool = True,
) -> tuple[int, int]:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "INSERT INTO products (name, category, sku, price, photo, is_published) "
            "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
            (name, "декор", f"SKU-{uuid.uuid4().hex[:12]}", price, photo, published),
        )
        product_id = cur.fetchone()["id"]
        cur.execute(
            "INSERT INTO product_variants "
            "(product_id, material, color, stock, price) "
            "VALUES (%s, %s, %s, %s, %s) RETURNING id",
            (product_id, material, color, stock, variant_price),
        )
        variant_id = cur.fetchone()["id"]
    return product_id, variant_id


def _add_product_row(conn, name: str = "Ваза") -> int:
    """Вставить только товар (без варианта), вернуть его id."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "INSERT INTO products (name, category, sku, price) "
            "VALUES (%s, 'декор', %s, 100.00) RETURNING id",
            (name, f"SKU-{uuid.uuid4().hex[:12]}"),
        )
        return cur.fetchone()["id"]


def _add_variant_row(
    conn, product_id: int, *, stock: int = 5, color: str = "White"
) -> int:
    """Вставить вариант к существующему товару, вернуть его id."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "INSERT INTO product_variants (product_id, material, color, stock) "
            "VALUES (%s, 'PLA', %s, %s) RETURNING id",
            (product_id, color, stock),
        )
        return cur.fetchone()["id"]


def _put_in_cart(conn, user_id: int, variant_id: int, qty: int) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO cart_items (user_id, variant_id, qty) "
            "VALUES (%s, %s, %s)",
            (user_id, variant_id, qty),
        )


def _stock(conn, variant_id: int) -> int:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT stock FROM product_variants WHERE id = %s", (variant_id,)
        )
        return cur.fetchone()["stock"]


def _upload_print(client, name="model.stl", *, scale=50, csrf=True):
    import trimesh

    client.get("/stl")
    session = security.read_payload(client.cookies[security.SESSION_COOKIE_NAME])
    fields = {"scale_percent": str(scale), "price_rub": "0.01"}
    if csrf:
        fields["csrf_token"] = session["_csrf"]
    model = trimesh.creation.box(extents=(40, 30, 20)).export(file_type="stl")
    response = client.post(
        "/stl/cart", data=fields, files={"file": (name, model, "model/stl")}
    )
    return response, model


def test_header_switches_login_to_points_and_logout(web, dsn) -> None:
    phone = f"+79{uuid.uuid4().int % 10**9:09d}"
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as db:
        user_id = db.execute(
            "INSERT INTO users (phone, points_balance) VALUES (%s, 42) RETURNING id",
            (phone,),
        ).fetchone()["id"]
    try:
        web.cookies.set(
            security.SESSION_COOKIE_NAME,
            security.sign_payload({"uid": user_id, "role": "buyer"}),
        )
        body = web.get("/").text
    finally:
        with psycopg.connect(dsn, autocommit=True) as db:
            db.execute("DELETE FROM users WHERE id = %s", (user_id,))

    assert 'href="/login"' not in body
    assert 'action="/logout"' in body
    assert "Баллы: 42" in body


def test_header_for_guest_keeps_login_without_logout(web) -> None:
    body = web.get("/").text
    assert 'href="/login"' in body
    assert 'action="/logout"' not in body
    assert "Баллы:" not in body


def test_stl_guest_merges_into_mixed_order_and_stays_private(web, dsn):
    with psycopg.connect(dsn, row_factory=dict_row) as db:
        db.execute((PROJECT_ROOT / "database/admin_schema.sql").read_text())
        _, variant = _add_product(db, stock=5)

    added, model = _upload_print(web, "print-mixed.stl")
    assert added.status_code == 200
    print_id = added.json()["id"]
    assert "print-mixed.stl" in web.get("/cart").text

    guest_session = security.read_payload(web.cookies[security.SESSION_COOKIE_NAME])
    guest_csrf = guest_session["_csrf"]
    other = TestClient(main.app)
    other.get("/stl")
    other_csrf = security.read_payload(other.cookies[security.SESSION_COOKIE_NAME])["_csrf"]
    assert other.post(f"/stl/cart/{print_id}/remove", data={"csrf_token": other_csrf},
                      follow_redirects=False).status_code == 404

    with psycopg.connect(dsn, row_factory=dict_row) as db:
        item = db.execute("SELECT price, data, order_id FROM stl_prints WHERE id = %s",
                          (print_id,)).fetchone()
        assert item["data"] == model
        # 0.558 г × 18 ₽/г + 5 мин × 2.50 ₽/мин.
        assert item["price"] == Decimal("22.54")
        assert item["order_id"] is None

    login = web.post("/login", data={"phone": f"+79{uuid.uuid4().int % 10**9:09d}",
                                    "code": "123456", "csrf_token": guest_csrf},
                     follow_redirects=False)
    assert login.status_code == 303
    csrf = security.read_payload(web.cookies[security.SESSION_COOKIE_NAME])["_csrf"]
    assert "print-mixed.stl" in web.get("/cart").text
    web.post("/cart/add", data={"csrf_token": csrf, "variant_id": variant, "quantity": 1},
             follow_redirects=False)

    form = {"csrf_token": csrf, "recipient_name": "Демо", "address": "Учебная",
            "checkout_token": str(uuid.uuid4())}
    action = lambda: web.post("/cart/checkout", data=form, follow_redirects=False)
    order = action()
    assert order.status_code == 303
    assert action().headers["location"] == order.headers["location"]
    assert "print-mixed.stl" in web.get(order.headers["location"]).text
    order_id = int(order.headers["location"].rsplit("/", 1)[1])
    download = f"/admin/orders/{order_id}/stl/{print_id}"
    assert web.get(download, follow_redirects=False).status_code == 303
    with psycopg.connect(dsn, row_factory=dict_row) as db:
        assert db.execute("SELECT total FROM orders WHERE id = %s",
                          (order_id,)).fetchone()["total"] == Decimal("122.54")
        assert _stock(db, variant) == 4
        assert shop.cancel_order(db, order_id, by_admin=True)
        assert _stock(db, variant) == 5
        sid = db.execute("INSERT INTO admin_sessions DEFAULT VALUES RETURNING id").fetchone()["id"]
    other.cookies.set(main.ADMIN_SESSION_COOKIE, security.sign_payload({"sid": str(sid)}))
    assert other.get(f"/admin/orders/{order_id + 1}/stl/{print_id}").status_code == 404
    assert download in other.get("/admin/orders").text
    response = other.get(download)
    assert response.content == model
    assert response.headers["content-disposition"].startswith("attachment;")
    assert response.headers["cache-control"] == "private, no-store"


def test_stl_cart_rejects_bad_csrf_and_overflow(web):
    assert _upload_print(web, csrf=False)[0].status_code == 403
    response, _ = _upload_print(web, "too-big.stl", scale=1000)
    assert response.status_code == 400
    assert "too-big.stl" not in web.get("/cart").text


def test_stl_cart_limit_and_removal(web, dsn):
    for name in ("first.stl", "second.stl", "third.stl"):
        response, _ = _upload_print(web, name)
        assert response.status_code == 200
        if name == "first.stl":
            first = response.json()["id"]
    assert _upload_print(web, "fourth.stl")[0].status_code == 409
    session = security.read_payload(web.cookies[security.SESSION_COOKIE_NAME])
    response = web.post(f"/stl/cart/{first}/remove", data={"csrf_token": session["_csrf"]},
                        follow_redirects=False)
    assert response.status_code == 303
    with psycopg.connect(dsn) as db:
        assert db.execute("SELECT 1 FROM stl_prints WHERE id = %s", (first,)).fetchone() is None
    assert _upload_print(web, "fourth.stl")[0].status_code == 200


def test_stl_estimate_does_not_store_and_failed_checkout_keeps_only_stl(web, dsn):
    import trimesh

    web.get("/stl")
    csrf = security.read_payload(web.cookies[security.SESSION_COOKIE_NAME])["_csrf"]
    model = trimesh.creation.box(extents=(20, 20, 20)).export(file_type="stl")
    with psycopg.connect(dsn) as db:
        before = db.execute("SELECT count(*) FROM stl_prints").fetchone()[0]
    assert web.post("/stl/estimate", data={"csrf_token": csrf},
                    files={"file": ("unpersisted.stl", model, "model/stl")}).status_code == 200
    with psycopg.connect(dsn) as db:
        assert db.execute("SELECT count(*) FROM stl_prints").fetchone()[0] == before

    web.post("/login", data={"phone": f"+79{uuid.uuid4().int % 10**9:09d}",
                            "code": "123456", "csrf_token": csrf}, follow_redirects=False)
    added, _ = _upload_print(web, "print-only.stl")
    print_id = added.json()["id"]
    session = security.read_payload(web.cookies[security.SESSION_COOKIE_NAME])
    form = {"csrf_token": session["_csrf"], "recipient_name": "Демо", "address": "Учебная",
            "checkout_token": str(uuid.uuid4()), "points_to_spend": 999}
    assert web.post("/cart/checkout", data=form, follow_redirects=False).status_code == 200
    with psycopg.connect(dsn, row_factory=dict_row) as db:
        row = db.execute("SELECT user_id, order_id, data FROM stl_prints WHERE id = %s",
                         (print_id,)).fetchone()
        assert row["user_id"] == session["uid"]
        assert row["order_id"] is None
        assert row["data"]
    form["points_to_spend"] = 0
    response = web.post("/cart/checkout", data=form, follow_redirects=False)
    assert response.status_code == 303
    assert "print-only.stl" in web.get(response.headers["location"]).text


def test_stl_cleanup_removes_only_expired_guest_files(web, dsn):
    expired, _ = _upload_print(web, "expired.stl")
    active, _ = _upload_print(TestClient(main.app), "active.stl")
    expired_id, active_id = expired.json()["id"], active.json()["id"]
    with psycopg.connect(dsn, row_factory=dict_row) as db:
        db.execute(
            """UPDATE guest_carts SET created_at = now() - interval '2 days',
                   expires_at = now() - interval '1 day'
               WHERE id = (SELECT guest_cart_id FROM stl_prints WHERE id = %s)""",
            (expired_id,),
        )
        uid = _add_user(db)
        token = web.cookies[guest_cart.GUEST_CART_COOKIE_NAME]
        assert guest_cart.merge_on_login(db, token, uid) == 0
        assert stl_orders.prune_expired_guests(db) == 1
        rows = db.execute("SELECT id FROM stl_prints WHERE id = ANY(%s)",
                          ([expired_id, active_id],)).fetchall()
        assert rows == [{"id": active_id}]


def test_stl_prints_schema_rejects_invalid_print_parameters(conn) -> None:
    user_id = _add_user(conn)

    def insert(layer: str = "0.2", infill: str = "0.15") -> None:
        conn.execute(
            "INSERT INTO stl_prints "
            "(user_id, filename, material, scale_percent, layer_height, infill, "
            " dimensions_mm, price, data) "
            "VALUES (%s, 'model.stl', 'PLA', 100, %s, %s, %s::jsonb, 1.00, %s)",
            (user_id, layer, infill, '{"x": 1, "y": 1, "z": 1}', b"x"),
        )

    # Диапазоны те же, что проверяет stl_calc: 0.05–0.8 мм и 0–1.
    with pytest.raises(psycopg.errors.CheckViolation):
        with conn.transaction():
            insert(layer="0.01")
    with pytest.raises(psycopg.errors.CheckViolation):
        with conn.transaction():
            insert(infill="1.01")

    insert()
    row = conn.execute(
        "SELECT count(*) AS total FROM stl_prints WHERE user_id = %s", (user_id,)
    ).fetchone()
    assert row["total"] == 1


def _balance(conn, user_id: int) -> int:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT points_balance FROM users WHERE id = %s", (user_id,)
        )
        return cur.fetchone()["points_balance"]


def _order_count(conn, user_id: int) -> int:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT count(*) AS n FROM orders WHERE user_id = %s", (user_id,)
        )
        return cur.fetchone()["n"]


def _cart_count(conn, user_id: int) -> int:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT count(*) AS n FROM cart_items WHERE user_id = %s",
            (user_id,),
        )
        return cur.fetchone()["n"]


def _cart_qty(conn, user_id: int, variant_id: int) -> int | None:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT qty FROM cart_items "
            "WHERE user_id = %s AND variant_id = %s",
            (user_id, variant_id),
        )
        row = cur.fetchone()
        return row["qty"] if row else None


def _hide_product_in_thread(
    dsn: str, product_id: int
) -> tuple[threading.Thread, threading.Event, threading.Event, dict]:
    """Выполнить админское скрытие товара в отдельном соединении.

    Возвращает (thread, connected, done, outcome): connected взводится после
    открытия соединения, done — после коммита UPDATE, outcome хранит
    исключение, если UPDATE не удался.
    """
    connected = threading.Event()
    done = threading.Event()
    outcome: dict = {}

    def hide_product() -> None:
        worker = psycopg.connect(dsn)
        try:
            connected.set()
            worker.execute(
                "UPDATE products SET is_published = FALSE WHERE id = %s",
                (product_id,),
            )
            worker.commit()
            done.set()
        except Exception as exc:  # noqa: BLE001 — результат проверяется в тесте
            outcome["error"] = exc
        finally:
            worker.close()

    thread = threading.Thread(target=hide_product, daemon=True)
    thread.start()
    return thread, connected, done, outcome


def _ledger(conn, order_id: int) -> list[dict]:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT kind, amount FROM points_ledger WHERE order_id = %s "
            "ORDER BY id",
            (order_id,),
        )
        return [dict(row) for row in cur.fetchall()]


def _status(conn, order_id: int) -> str:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT status FROM orders WHERE id = %s", (order_id,))
        return cur.fetchone()["status"]


# Теги без закрывающего элемента: HTMLParser не должен увеличивать на них
# вложенность, иначе глубина #cart-count в фрагменте считается неверно.
_VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
}


class _CartCountProbe(HTMLParser):
    """Найти элемент #cart-count и его глубину в HTML-ответе.

    Глубина 0 означает верхний уровень фрагмента: именно так OOB-счётчик
    попадает в ответ HTMX, а не оказывается вложенным в блок корзины.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.depth = 0
        self.found: list[tuple[int, dict[str, str | None]]] = []

    def _remember(self, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if values.get("id") == "cart-count":
            self.found.append((self.depth, values))

    def handle_starttag(self, tag, attrs):
        self._remember(attrs)
        if tag not in _VOID_TAGS:
            self.depth += 1

    def handle_startendtag(self, tag, attrs):
        self._remember(attrs)

    def handle_endtag(self, tag):
        if tag not in _VOID_TAGS:
            self.depth = max(0, self.depth - 1)


def _cart_count_probe(text: str) -> tuple[int, dict[str, str | None]]:
    probe = _CartCountProbe()
    probe.feed(text)
    assert len(probe.found) == 1, "в ответе должен быть ровно один #cart-count"
    return probe.found[0]


def _cart_badge_number(text: str) -> str:
    match = re.search(r'aria-hidden="true">\s*(\d+)\s*</span>', text)
    assert match is not None, "в счётчике нет видимого числа"
    return match.group(1)


# --- Полный чекаут ----------------------------------------------------------


def test_checkout_creates_order_snapshot_stock_points_and_clears_cart(conn) -> None:
    user_id = _add_user(conn, points=500)
    product_id, variant_id = _add_product(
        conn, price="200.00", stock=5, photo="vase.png"
    )
    _put_in_cart(conn, user_id, variant_id, 2)

    order = shop.checkout(
        conn, user_id, "Иван Петров", "Рига, ул. Бривибас 1", points_to_spend=100
    )

    # 200 × 2 = 400; списано 100; начислено floor(5 % от 300) = 15.
    assert order["status"] == "new"
    assert order["total"] == Decimal("400.00")
    assert order["points_spent"] == 100
    assert order["points_earned"] == 15
    assert order["recipient_name"] == "Иван Петров"
    assert order["address"] == "Рига, ул. Бривибас 1"
    assert order["checkout_token"]

    assert len(order["items"]) == 1
    item = order["items"][0]
    assert item["variant_id"] == variant_id
    assert item["product_name"] == "Ваза"
    assert item["variant_label"] == "PLA / White"
    assert item["photo"] == "vase.png"
    assert item["price"] == Decimal("200.00")
    assert item["qty"] == 2

    assert _stock(conn, variant_id) == 3
    assert _balance(conn, user_id) == 400
    assert _cart_count(conn, user_id) == 0
    assert _ledger(conn, order["id"]) == [{"kind": "spend", "amount": -100}]

    # Позиции читаются и отдельной функцией, и через заказы покупателя.
    assert shop.order_positions(conn, order["id"]) == order["items"]
    assert [o["id"] for o in shop.get_user_orders(conn, user_id)] == [order["id"]]
    assert shop.get_order(conn, order["id"], user_id)["id"] == order["id"]


def test_checkout_uses_variant_price_override(conn) -> None:
    user_id = _add_user(conn)
    _product_id, variant_id = _add_product(
        conn, price="300.00", variant_price="250.00", stock=10
    )
    _put_in_cart(conn, user_id, variant_id, 2)

    order = shop.checkout(conn, user_id, "Получатель", "Адрес")

    assert order["total"] == Decimal("500.00")
    assert order["points_spent"] == 0
    assert order["points_earned"] == 25  # floor(5 % от 500)
    assert order["items"][0]["price"] == Decimal("250.00")


def test_checkout_empty_cart_raises(conn) -> None:
    user_id = _add_user(conn)

    with pytest.raises(ValueError, match="Корзина пуста"):
        shop.checkout(conn, user_id, "Получатель", "Адрес")

    assert _order_count(conn, user_id) == 0


# --- Скрытые товары ---------------------------------------------------------


def test_checkout_rejects_unpublished_product_without_partial_order(conn) -> None:
    """Скрытый товар в корзине отклоняет заказ целиком, без частичной покупки.

    Заказа нет, остатки не тронуты, а обе позиции (и доступная, и скрытая)
    остаются в корзине — покупатель видит их и решает, что удалить.
    """
    user_id = _add_user(conn)
    _product_id, visible = _add_product(conn, price="100.00", stock=5)
    _hidden_product_id, hidden = _add_product(
        conn, price="500.00", stock=5, published=False
    )
    _put_in_cart(conn, user_id, visible, 2)
    _put_in_cart(conn, user_id, hidden, 3)

    with pytest.raises(ValueError, match="снятые с продажи"):
        shop.checkout(conn, user_id, "Получатель", "Адрес")

    assert _order_count(conn, user_id) == 0
    assert _stock(conn, visible) == 5
    assert _stock(conn, hidden) == 5
    # Ни одна позиция не потеряна: заказ не состоялся, корзина прежняя.
    assert _cart_qty(conn, user_id, visible) == 2
    assert _cart_qty(conn, user_id, hidden) == 3
    assert _cart_count(conn, user_id) == 2


def test_checkout_rejects_only_unpublished_product(conn) -> None:
    user_id = _add_user(conn)
    _product_id, variant_id = _add_product(conn, stock=5, published=False)
    _put_in_cart(conn, user_id, variant_id, 1)

    with pytest.raises(ValueError, match="снятые с продажи"):
        shop.checkout(conn, user_id, "Получатель", "Адрес")

    assert _order_count(conn, user_id) == 0
    assert _stock(conn, variant_id) == 5
    assert _cart_count(conn, user_id) == 1


def test_checkout_holds_product_lock_against_unpublish(dsn: str) -> None:
    """FOR SHARE держит строку товара до коммита заказа.

    Пока checkout не зафиксирован, конкурентное ``UPDATE products SET
    is_published = FALSE`` (админское скрытие) обязано ждать: иначе товар
    мог бы стать скрытым между проверкой is_published и вставкой заказа.
    """
    conn1 = psycopg.connect(dsn, row_factory=dict_row)
    try:
        user_id = _add_user(conn1)
        product_id, variant_id = _add_product(conn1, stock=5)
        _put_in_cart(conn1, user_id, variant_id, 1)
        conn1.commit()

        # Транзакция открыта заранее: checkout работает через SAVEPOINT и
        # не коммитит её сам, поэтому блокировка живёт до conn1.commit().
        conn1.execute("SELECT 1")
        shop.checkout(conn1, user_id, "Получатель", "Адрес")

        thread, connected, hidden, outcome = _hide_product_in_thread(dsn, product_id)
        try:
            assert connected.wait(timeout=5), "соединение не открылось"
            assert conn1.info.transaction_status == pq.TransactionStatus.INTRANS
            assert not hidden.wait(timeout=0.6), (
                "UPDATE products не заблокировался на FOR SHARE из checkout"
            )
        finally:
            conn1.commit()
        assert hidden.wait(timeout=10), f"UPDATE не прошёл после коммита: {outcome}"
        thread.join(timeout=10)
        assert not thread.is_alive()
        assert "error" not in outcome

        with conn1.cursor(row_factory=dict_row) as cur:
            cur.execute(
                "SELECT is_published FROM products WHERE id = %s", (product_id,)
            )
            assert cur.fetchone()["is_published"] is False
        conn1.rollback()
    finally:
        conn1.close()


def test_user_cart_add_holds_product_lock_against_unpublish(dsn: str) -> None:
    """Добавление в корзину покупателя тоже держит товар до коммита.

    Проверка is_published в main._add_user_item идёт под FOR SHARE, поэтому
    одновременное скрытие товара ждёт коммита, а не проскакивает между
    проверкой и UPSERT.
    """
    conn1 = psycopg.connect(dsn, row_factory=dict_row)
    try:
        user_id = _add_user(conn1)
        product_id, variant_id = _add_product(conn1, stock=5)
        conn1.commit()

        conn1.execute("SELECT 1")
        main._add_user_item(conn1, user_id, variant_id, 1)

        thread, connected, hidden, outcome = _hide_product_in_thread(dsn, product_id)
        try:
            assert connected.wait(timeout=5), "соединение не открылось"
            assert conn1.info.transaction_status == pq.TransactionStatus.INTRANS
            assert not hidden.wait(timeout=0.6), (
                "UPDATE products не заблокировался на FOR SHARE из _add_user_item"
            )
        finally:
            conn1.commit()
        assert hidden.wait(timeout=10), f"UPDATE не прошёл после коммита: {outcome}"
        thread.join(timeout=10)
        assert not thread.is_alive()
        assert "error" not in outcome

        assert _cart_qty(conn1, user_id, variant_id) == 1
        conn1.rollback()
    finally:
        conn1.close()


def test_user_cart_add_serializes_same_variant(dsn: str) -> None:
    """Два одновременных добавления одного варианта не теряют количество.

    Строка варианта читается с FOR UPDATE, поэтому второе добавление ждёт
    коммита первого и складывает количество с сохранённым, а не перезаписывает
    его своим (иначе двойной клик «в корзину» терял бы одну единицу).
    """
    conn1 = psycopg.connect(dsn, row_factory=dict_row)
    try:
        user_id = _add_user(conn1)
        _product_id, variant_id = _add_product(conn1, stock=10)
        conn1.commit()

        conn1.execute("SELECT 1")
        main._add_user_item(conn1, user_id, variant_id, 1)

        outcome: dict = {}
        connected = threading.Event()

        def second_add() -> None:
            worker = psycopg.connect(dsn, row_factory=dict_row)
            try:
                connected.set()
                main._add_user_item(worker, user_id, variant_id, 1)
                worker.commit()
                outcome["ok"] = True
            except Exception as exc:  # noqa: BLE001 — проверяется ниже
                outcome["error"] = exc
            finally:
                worker.close()

        thread = threading.Thread(target=second_add)
        thread.start()
        try:
            assert connected.wait(timeout=5), "второе соединение не открылось"
            time.sleep(0.6)
            assert thread.is_alive(), (
                "второе добавление не заблокировалось на FOR UPDATE варианта"
            )
        finally:
            conn1.commit()
        thread.join(timeout=10)
        assert not thread.is_alive()
        assert "error" not in outcome, outcome

        assert _cart_qty(conn1, user_id, variant_id) == 2
    finally:
        conn1.close()


def test_user_cart_rows_include_unpublished_product(conn) -> None:
    """Корзина покупателя показывает скрытый товар, а не прячет его."""
    user_id = _add_user(conn)
    _product_id, visible = _add_product(conn)
    _hidden_product_id, hidden = _add_product(conn, published=False)
    _put_in_cart(conn, user_id, visible, 1)
    _put_in_cart(conn, user_id, hidden, 1)

    rows = main._user_cart_rows(conn, user_id)

    assert [row["variant_id"] for row in rows] == [visible, hidden]
    assert rows[0]["is_published"] is True
    assert rows[1]["is_published"] is False


def test_remove_user_item_deletes_unpublished_position(conn) -> None:
    """Недоступную позицию корзины покупателя можно удалить через helper."""
    user_id = _add_user(conn)
    _product_id, variant_id = _add_product(conn, published=False)
    _put_in_cart(conn, user_id, variant_id, 1)

    main._remove_user_item(conn, user_id, variant_id)

    assert _cart_qty(conn, user_id, variant_id) is None


def test_cart_page_shows_and_removes_unpublished_product(web, dsn) -> None:
    """Страница корзины показывает скрытый товар и даёт его удалить."""
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as db:
        user_id = _add_user(db)
        _product_id, variant_id = _add_product(
            db, name="Скрытая ваза", published=False
        )
        _put_in_cart(db, user_id, variant_id, 2)

    payload = {"uid": user_id, "role": "buyer"}
    csrf = security.ensure_csrf(payload)
    web.cookies.set(security.SESSION_COOKIE_NAME, security.sign_payload(payload))

    page = web.get("/cart")
    assert page.status_code == 200
    # Позиция не спрятана: видно название, пометку и форму удаления.
    assert "Скрытая ваза" in page.text
    assert "снят с продажи" in page.text
    assert 'action="/cart/remove"' in page.text

    response = web.post(
        "/cart/remove",
        data={"csrf_token": csrf, "variant_id": variant_id},
        follow_redirects=False,
    )

    assert response.status_code == 303
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as db:
        assert _cart_qty(db, user_id, variant_id) is None


def test_cart_remove_requires_csrf(web, dsn) -> None:
    """POST /cart/remove без верного CSRF-токена — 403, позиция остаётся.

    Новая форма удаления не должна обходить CSRF: без токена из подписанного
    сеанса (и с токеном чужого сеанса) строка корзины не удаляется.
    """
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as db:
        user_id = _add_user(db)
        _product_id, variant_id = _add_product(db, stock=5)
        _put_in_cart(db, user_id, variant_id, 1)

    payload = {"uid": user_id, "role": "buyer"}
    security.ensure_csrf(payload)
    web.cookies.set(security.SESSION_COOKIE_NAME, security.sign_payload(payload))

    # Ни поля csrf_token, ни заголовка X-CSRF-Token.
    response = web.post(
        "/cart/remove",
        data={"variant_id": variant_id},
        follow_redirects=False,
    )
    assert response.status_code == 403

    # Токен из чужого сеанса тоже не подходит.
    foreign = security.ensure_csrf({})
    response = web.post(
        "/cart/remove",
        data={"csrf_token": foreign, "variant_id": variant_id},
        follow_redirects=False,
    )
    assert response.status_code == 403

    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as db:
        assert _cart_qty(db, user_id, variant_id) == 1


def test_guest_cart_page_shows_and_removes_unpublished_product(web, dsn) -> None:
    """Гостевая корзина тоже показывает и удаляет недоступную позицию."""
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as db:
        token, cart_id = guest_cart.ensure_guest_cart(db, None)
        _product_id, variant_id = _add_product(
            db, name="Скрытая ваза", published=False
        )
        db.execute(
            "INSERT INTO guest_cart_items (cart_id, variant_id, qty) "
            "VALUES (%s, %s, %s)",
            (cart_id, variant_id, 2),
        )

    payload: dict = {}
    csrf = security.ensure_csrf(payload)
    web.cookies.set(security.SESSION_COOKIE_NAME, security.sign_payload(payload))
    web.cookies.set(guest_cart.GUEST_CART_COOKIE_NAME, token)

    page = web.get("/cart")
    assert page.status_code == 200
    assert "Скрытая ваза" in page.text
    assert "снят с продажи" in page.text

    response = web.post(
        "/cart/remove",
        data={"csrf_token": csrf, "variant_id": variant_id},
        follow_redirects=False,
    )

    assert response.status_code == 303
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as db:
        assert guest_cart.get_items(db, cart_id) == []


def test_user_cart_add_rejects_unpublished_product(conn) -> None:
    user_id = _add_user(conn)
    _product_id, variant_id = _add_product(conn, stock=5, published=False)

    with pytest.raises(HTTPException) as exc:
        main._add_user_item(conn, user_id, variant_id, 1)

    assert exc.value.status_code == 400
    assert _cart_count(conn, user_id) == 0


# --- Страница корзины: блокировка оформления и согласованный итог -------------


def test_cart_page_blocks_checkout_and_totals_only_available(web, dsn) -> None:
    """Недоступная позиция блокирует оформление, а итог считается по доступным.

    Сообщение должно прямо говорить, что checkout заблокирован до удаления
    недоступных позиций, итог и предел баллов — считаться только по
    доступным, а подпись — объяснять, что не вошло в сумму.
    """
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as db:
        user_id = _add_user(db, points=1000)
        _product_id, visible = _add_product(
            db, price="100.00", stock=5, name="Доступная ваза"
        )
        _product_id, hidden = _add_product(
            db, price="500.00", stock=5, name="Скрытая ваза", published=False
        )
        _put_in_cart(db, user_id, visible, 2)
        _put_in_cart(db, user_id, hidden, 1)

    payload = {"uid": user_id, "role": "buyer"}
    security.ensure_csrf(payload)
    web.cookies.set(security.SESSION_COOKIE_NAME, security.sign_payload(payload))

    page = web.get("/cart")
    assert page.status_code == 200
    text = page.text

    assert "Оформление заказа заблокировано" in text
    assert "Итого по доступным позициям" in text
    assert "Сумма доступных позиций" in text
    # 2 × 100 = 200 доступны, 1 × 500 — нет и в итог не входит.
    assert "Недоступные позиции (500,00 ₽) в итог не входят" in text
    # 30 % от 200 = 60, а не 30 % от 700.
    assert "Доступно к списанию: 60 из 1000 баллов" in text
    assert 'disabled aria-disabled="true"' in text


def test_cart_page_lists_only_available_total_when_all_available(web, dsn) -> None:
    """Без недоступных позиций итог прежний, а кнопка оформления активна."""
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as db:
        user_id = _add_user(db, points=100)
        _product_id, variant_id = _add_product(
            db, price="100.00", stock=5, name="Ваза"
        )
        _put_in_cart(db, user_id, variant_id, 2)

    payload = {"uid": user_id, "role": "buyer"}
    security.ensure_csrf(payload)
    web.cookies.set(security.SESSION_COOKIE_NAME, security.sign_payload(payload))

    page = web.get("/cart")
    assert page.status_code == 200
    assert "Сумма доступных позиций" in page.text
    assert "Оформление заказа заблокировано" not in page.text
    assert 'aria-disabled="true"' not in page.text
    assert "Доступно к списанию: 60 из 100 баллов" in page.text


@pytest.mark.parametrize("logged_in", [False, True])
def test_cart_change_updates_quantity_and_recalculates_total(web, dsn, logged_in) -> None:
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as db:
        _product, variant_id = _add_product(db, price="100.00", stock=5)
        if logged_in:
            user_id = _add_user(db)
            _put_in_cart(db, user_id, variant_id, 1)
        else:
            token, cart_id = guest_cart.ensure_guest_cart(db, None)
            db.execute(
                "INSERT INTO guest_cart_items (cart_id, variant_id, qty) "
                "VALUES (%s, %s, 1)",
                (cart_id, variant_id),
            )

    payload = {"uid": user_id, "role": "buyer"} if logged_in else {}
    csrf = security.ensure_csrf(payload)
    web.cookies.set(security.SESSION_COOKIE_NAME, security.sign_payload(payload))
    if not logged_in:
        web.cookies.set(guest_cart.GUEST_CART_COOKIE_NAME, token)

    response = web.post(
        "/cart/change",
        data={
            "csrf_token": csrf,
            "variant_id": variant_id,
            "quantity": "3",
        },
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert "300,00 ₽" in response.text
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as db:
        qty = (
            _cart_qty(db, user_id, variant_id)
            if logged_in
            else db.execute(
                "SELECT qty FROM guest_cart_items "
                "WHERE cart_id = %s AND variant_id = %s",
                (cart_id, variant_id),
            ).fetchone()["qty"]
        )
        assert qty == 3


@pytest.mark.parametrize("logged_in", [False, True])
def test_cart_change_rejects_bad_quantity_or_unpublished_without_mutation(
    web, dsn, logged_in
) -> None:
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as db:
        product_id, variant_id = _add_product(db, price="100.00", stock=3)
        if logged_in:
            user_id = _add_user(db)
            _put_in_cart(db, user_id, variant_id, 2)
        else:
            token, cart_id = guest_cart.ensure_guest_cart(db, None)
            db.execute(
                "INSERT INTO guest_cart_items (cart_id, variant_id, qty) "
                "VALUES (%s, %s, 2)",
                (cart_id, variant_id),
            )

    payload = {"uid": user_id, "role": "buyer"} if logged_in else {}
    csrf = security.ensure_csrf(payload)
    web.cookies.set(security.SESSION_COOKIE_NAME, security.sign_payload(payload))
    if not logged_in:
        web.cookies.set(guest_cart.GUEST_CART_COOKIE_NAME, token)

    for quantity in ("0", "4"):
        response = web.post(
            "/cart/change",
            data={"csrf_token": csrf, "variant_id": variant_id, "quantity": quantity},
        )
        assert response.status_code == 400
        with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as db:
            qty = (
                _cart_qty(db, user_id, variant_id)
                if logged_in
                else db.execute(
                    "SELECT qty FROM guest_cart_items "
                    "WHERE cart_id = %s AND variant_id = %s",
                    (cart_id, variant_id),
                ).fetchone()["qty"]
            )
            assert qty == 2

    with psycopg.connect(dsn, autocommit=True) as db:
        db.execute("UPDATE products SET is_published = FALSE WHERE id = %s", (product_id,))

    response = web.post(
        "/cart/change",
        data={"csrf_token": csrf, "variant_id": variant_id, "quantity": "1"},
    )
    assert response.status_code == 400
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as db:
        qty = (
            _cart_qty(db, user_id, variant_id)
            if logged_in
            else db.execute(
                "SELECT qty FROM guest_cart_items "
                "WHERE cart_id = %s AND variant_id = %s",
                (cart_id, variant_id),
            ).fetchone()["qty"]
        )
        assert qty == 2


@pytest.mark.parametrize("logged_in", [False, True])
def test_cart_change_htmx_returns_fragment_and_oob_counter(
    web, dsn, logged_in
) -> None:
    """HTMX-изменение количества возвращает фрагмент и верхнеуровневый счётчик.

    Обычная форма продолжает работать редиректом, но запрос с HX-Request
    не должен отдавать 303: HTMX ждёт HTML для замены #cart-content, а
    счётчик в шапке приходит отдельным элементом с hx-swap-oob.
    """
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as db:
        _product_id, variant_id = _add_product(db, price="100.00", stock=5)
        if logged_in:
            user_id = _add_user(db)
            _put_in_cart(db, user_id, variant_id, 1)
        else:
            token, cart_id = guest_cart.ensure_guest_cart(db, None)
            db.execute(
                "INSERT INTO guest_cart_items (cart_id, variant_id, qty) "
                "VALUES (%s, %s, 1)",
                (cart_id, variant_id),
            )

    payload = {"uid": user_id, "role": "buyer"} if logged_in else {}
    csrf = security.ensure_csrf(payload)
    web.cookies.set(security.SESSION_COOKIE_NAME, security.sign_payload(payload))
    if not logged_in:
        web.cookies.set(guest_cart.GUEST_CART_COOKIE_NAME, token)

    response = web.post(
        "/cart/change",
        data={"csrf_token": csrf, "variant_id": variant_id, "quantity": "3"},
        headers={"HX-Request": "true"},
        follow_redirects=False,
    )

    assert response.status_code == 200
    assert response.headers["content-language"] == "ru"
    assert 'id="cart-content"' in response.text
    assert 'hx-post="/cart/change"' in response.text
    assert "300,00 ₽" in response.text
    depth, attrs = _cart_count_probe(response.text)
    assert depth == 0
    assert attrs.get("hx-swap-oob") == "outerHTML"
    assert _cart_badge_number(response.text) == "3"

    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as db:
        qty = (
            _cart_qty(db, user_id, variant_id)
            if logged_in
            else db.execute(
                "SELECT qty FROM guest_cart_items "
                "WHERE cart_id = %s AND variant_id = %s",
                (cart_id, variant_id),
            ).fetchone()["qty"]
        )
        assert qty == 3


@pytest.mark.parametrize("logged_in", [False, True])
def test_cart_remove_htmx_returns_empty_fragment_and_oob_counter(
    web, dsn, logged_in
) -> None:
    """HTMX-удаление очищает блок корзины и присылает счётчик 0 сверху."""
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as db:
        _product_id, variant_id = _add_product(db, price="100.00", stock=5)
        if logged_in:
            user_id = _add_user(db)
            _put_in_cart(db, user_id, variant_id, 2)
        else:
            token, cart_id = guest_cart.ensure_guest_cart(db, None)
            db.execute(
                "INSERT INTO guest_cart_items (cart_id, variant_id, qty) "
                "VALUES (%s, %s, 2)",
                (cart_id, variant_id),
            )

    payload = {"uid": user_id, "role": "buyer"} if logged_in else {}
    csrf = security.ensure_csrf(payload)
    web.cookies.set(security.SESSION_COOKIE_NAME, security.sign_payload(payload))
    if not logged_in:
        web.cookies.set(guest_cart.GUEST_CART_COOKIE_NAME, token)

    response = web.post(
        "/cart/remove",
        data={"csrf_token": csrf, "variant_id": variant_id},
        headers={"HX-Request": "true"},
        follow_redirects=False,
    )

    assert response.status_code == 200
    assert 'id="cart-content"' in response.text
    assert "Корзина пуста" in response.text
    depth, attrs = _cart_count_probe(response.text)
    assert depth == 0
    assert attrs.get("hx-swap-oob") == "outerHTML"
    assert _cart_badge_number(response.text) == "0"

    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as db:
        remaining = (
            _cart_qty(db, user_id, variant_id)
            if logged_in
            else db.execute(
                "SELECT qty FROM guest_cart_items "
                "WHERE cart_id = %s AND variant_id = %s",
                (cart_id, variant_id),
            ).fetchone()
        )
        assert remaining is None


def test_cart_change_htmx_error_returns_fragment_without_mutation(
    web, dsn
) -> None:
    """Ошибка количества в HTMX — 200 с переводом, а не JSON и не 400."""
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as db:
        user_id = _add_user(db)
        _product_id, variant_id = _add_product(db, price="100.00", stock=3)
        _put_in_cart(db, user_id, variant_id, 2)

    payload = {"uid": user_id, "role": "buyer"}
    csrf = security.ensure_csrf(payload)
    web.cookies.set(security.SESSION_COOKIE_NAME, security.sign_payload(payload))

    response = web.post(
        "/cart/change",
        data={"csrf_token": csrf, "variant_id": variant_id, "quantity": "4"},
        headers={"HX-Request": "true"},
        follow_redirects=False,
    )

    assert response.status_code == 200
    assert "Доступно не больше 3 шт." in response.text
    depth, attrs = _cart_count_probe(response.text)
    assert depth == 0
    assert attrs.get("hx-swap-oob") == "outerHTML"
    assert _cart_badge_number(response.text) == "2"

    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as db:
        assert _cart_qty(db, user_id, variant_id) == 2


@pytest.mark.parametrize(
    ("path", "data"),
    [
        ("/cart/change", {"quantity": "2"}),
        ("/cart/remove", {}),
    ],
)
def test_cart_htmx_mutations_require_csrf(web, dsn, path, data) -> None:
    """HTMX не ослабляет CSRF: без токена 403 и позиция не меняется."""
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as db:
        user_id = _add_user(db)
        _product_id, variant_id = _add_product(db, stock=5)
        _put_in_cart(db, user_id, variant_id, 1)

    payload = {"uid": user_id, "role": "buyer"}
    security.ensure_csrf(payload)
    web.cookies.set(security.SESSION_COOKIE_NAME, security.sign_payload(payload))

    response = web.post(
        path,
        data={"variant_id": variant_id, **data},
        headers={"HX-Request": "true"},
        follow_redirects=False,
    )

    assert response.status_code == 403
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as db:
        assert _cart_qty(db, user_id, variant_id) == 1


@pytest.mark.parametrize(
    ("path", "data"),
    [
        ("/cart/change", {"quantity": "2"}),
        ("/cart/remove", {}),
    ],
)
def test_cart_mutations_without_htmx_keep_redirect(web, dsn, path, data) -> None:
    """Обычная форма (без HX-Request) по-прежнему получает PRG-редирект."""
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as db:
        user_id = _add_user(db)
        _product_id, variant_id = _add_product(db, stock=5)
        _put_in_cart(db, user_id, variant_id, 1)

    payload = {"uid": user_id, "role": "buyer"}
    csrf = security.ensure_csrf(payload)
    web.cookies.set(security.SESSION_COOKIE_NAME, security.sign_payload(payload))

    response = web.post(
        path,
        data={"csrf_token": csrf, "variant_id": variant_id, **data},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/cart"
    assert "hx-swap-oob" not in response.text
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as db:
        expected = None if path == "/cart/remove" else 2
        assert _cart_qty(db, user_id, variant_id) == expected


@pytest.mark.parametrize("logged_in", [False, True])
def test_cart_badge_survives_navigation_from_cart_to_storefront(
    web, dsn, logged_in
) -> None:
    """Непустая корзина показывает одно число на /cart, в каталоге и карточке.

    Раньше бейдж знал счёт только на /cart и сразу после HX-изменений, а при
    переходе на витрину терялся: _template_context не передавал cart_count.
    Теперь количество берётся по подписанному сеансу покупателя или
    действующей гостевой cookie и не создаёт новую корзину на GET.
    """
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as db:
        product_id, variant_id = _add_product(db, stock=5)
        if logged_in:
            user_id = _add_user(db)
            _put_in_cart(db, user_id, variant_id, 3)
        else:
            token, cart_id = guest_cart.ensure_guest_cart(db, None)
            db.execute(
                "INSERT INTO guest_cart_items (cart_id, variant_id, qty) "
                "VALUES (%s, %s, 3)",
                (cart_id, variant_id),
            )

    payload = {"uid": user_id, "role": "buyer"} if logged_in else {}
    security.ensure_csrf(payload)
    web.cookies.set(security.SESSION_COOKIE_NAME, security.sign_payload(payload))
    if not logged_in:
        web.cookies.set(guest_cart.GUEST_CART_COOKIE_NAME, token)

    for page in (
        web.get("/cart"),
        web.get("/"),
        web.get(f"/products/{product_id}"),
    ):
        assert page.status_code == 200
        _depth, attrs = _cart_count_probe(page.text)
        assert "hidden" not in (attrs.get("class") or "").split()
        assert _cart_badge_number(page.text) == "3"


def test_cart_badge_hidden_for_empty_buyer_cart_on_storefront(web, dsn) -> None:
    """Пустая корзина не показывает ложный 0 на страницах витрины."""
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as db:
        user_id = _add_user(db)

    payload = {"uid": user_id, "role": "buyer"}
    security.ensure_csrf(payload)
    web.cookies.set(security.SESSION_COOKIE_NAME, security.sign_payload(payload))

    catalog_page = web.get("/")
    assert catalog_page.status_code == 200
    _depth, attrs = _cart_count_probe(catalog_page.text)
    assert "hidden" in (attrs.get("class") or "").split()


@pytest.mark.parametrize("action", ["add", "change", "remove"])
def test_guest_cart_mutations_renew_db_expiry_and_signed_cookie(
    web, dsn, monkeypatch, action
) -> None:
    old_timestamp = int(time.time()) - 3600
    monkeypatch.setattr(TimestampSigner, "get_timestamp", lambda self: old_timestamp)
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as db:
        token, cart_id = guest_cart.ensure_guest_cart(db, None)
        _product, variant_id = _add_product(db, stock=5)
        db.execute(
            "INSERT INTO guest_cart_items (cart_id, variant_id, qty) "
            "VALUES (%s, %s, 1)",
            (cart_id, variant_id),
        )
        db.execute(
            "UPDATE guest_carts SET expires_at = now() + INTERVAL '1 hour' "
            "WHERE id = %s",
            (cart_id,),
        )
        old_expiry = db.execute(
            "SELECT expires_at FROM guest_carts WHERE id = %s", (cart_id,)
        ).fetchone()["expires_at"]

    monkeypatch.setattr(
        TimestampSigner, "get_timestamp", lambda self: int(time.time())
    )
    payload: dict = {}
    csrf = security.ensure_csrf(payload)
    web.cookies.set(security.SESSION_COOKIE_NAME, security.sign_payload(payload))
    web.cookies.set(guest_cart.GUEST_CART_COOKIE_NAME, token)
    form = {"csrf_token": csrf, "variant_id": variant_id}
    if action == "add":
        form.update({"qty": "1"})
        path = "/cart/add"
    elif action == "change":
        form.update({"quantity": "2"})
        path = "/cart/change"
    else:
        path = "/cart/remove"

    response = web.post(path, data=form, follow_redirects=False)

    assert response.status_code == 303
    refreshed = response.cookies.get(guest_cart.GUEST_CART_COOKIE_NAME)
    assert refreshed and refreshed != token
    assert security.read_payload(refreshed)["gid"] == cart_id
    assert "Max-Age=28800" in response.headers["set-cookie"]
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as db:
        expiry = db.execute(
            "SELECT expires_at FROM guest_carts WHERE id = %s", (cart_id,)
        ).fetchone()["expires_at"]
        assert expiry > old_expiry
        deadline = db.execute(
            "SELECT now() + INTERVAL '7 hours 59 minutes' AS deadline"
        ).fetchone()["deadline"]
        assert expiry > deadline


def test_guest_cart_get_error_and_noop_remove_do_not_renew(web, dsn) -> None:
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as db:
        token, cart_id = guest_cart.ensure_guest_cart(db, None)
        _product, variant_id = _add_product(db, stock=5)
        db.execute(
            "INSERT INTO guest_cart_items (cart_id, variant_id, qty) "
            "VALUES (%s, %s, 1)",
            (cart_id, variant_id),
        )
        expiry = db.execute(
            "UPDATE guest_carts SET expires_at = now() + INTERVAL '1 hour' "
            "WHERE id = %s RETURNING expires_at",
            (cart_id,),
        ).fetchone()["expires_at"]

    payload: dict = {}
    csrf = security.ensure_csrf(payload)
    web.cookies.set(security.SESSION_COOKIE_NAME, security.sign_payload(payload))
    web.cookies.set(guest_cart.GUEST_CART_COOKIE_NAME, token)
    page = web.get("/cart")
    assert page.status_code == 200
    assert page.cookies.get(guest_cart.GUEST_CART_COOKIE_NAME) is None

    error = web.post(
        "/cart/change",
        data={"csrf_token": csrf, "variant_id": variant_id, "quantity": 6},
        follow_redirects=False,
    )
    assert error.status_code == 400
    assert error.cookies.get(guest_cart.GUEST_CART_COOKIE_NAME) is None

    response = web.post(
        "/cart/remove",
        data={"csrf_token": csrf, "variant_id": variant_id + 1_000_000},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.cookies.get(guest_cart.GUEST_CART_COOKIE_NAME) is None

    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as db:
        assert db.execute(
            "SELECT expires_at FROM guest_carts WHERE id = %s", (cart_id,)
        ).fetchone()["expires_at"] == expiry


def test_guest_cart_expired_or_merged_mutation_does_not_renew(web, dsn) -> None:
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as db:
        expired_token, expired_id = guest_cart.ensure_guest_cart(db, None)
        merged_token, merged_id = guest_cart.ensure_guest_cart(db, None)
        user_id = _add_user(db)
        db.execute(
            "UPDATE guest_carts SET created_at = now() - INTERVAL '2 hours', "
            "expires_at = now() - INTERVAL '1 minute' "
            "WHERE id = %s",
            (expired_id,),
        )
        expired_before = db.execute(
            "SELECT expires_at FROM guest_carts WHERE id = %s", (expired_id,)
        ).fetchone()["expires_at"]
        db.execute(
            "UPDATE guest_carts SET merged_user_id = %s WHERE id = %s",
            (user_id, merged_id),
        )
        merged_before = db.execute(
            "SELECT expires_at FROM guest_carts WHERE id = %s", (merged_id,)
        ).fetchone()["expires_at"]

    payload: dict = {}
    csrf = security.ensure_csrf(payload)
    web.cookies.set(security.SESSION_COOKIE_NAME, security.sign_payload(payload))
    for token, cart_id, before in (
        (expired_token, expired_id, expired_before),
        (merged_token, merged_id, merged_before),
    ):
        web.cookies.set(guest_cart.GUEST_CART_COOKIE_NAME, token)
        response = web.post(
            "/cart/change",
            data={"csrf_token": csrf, "variant_id": 1, "quantity": 2},
        )
        assert response.status_code == 400
        assert response.cookies.get(guest_cart.GUEST_CART_COOKIE_NAME) is None
        with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as db:
            assert db.execute(
                "SELECT expires_at FROM guest_carts WHERE id = %s", (cart_id,)
            ).fetchone()["expires_at"] == before


# --- /cart/remove: истёкший и слитый токен не заводят корзину -----------------


def _guest_cart_count(db) -> int:
    with db.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT count(*) AS n FROM guest_carts")
        return cur.fetchone()["n"]


def test_guest_cart_remove_with_expired_token_creates_no_cart(web, dsn) -> None:
    """Удаление по просроченному токену не создаёт новую гостевую корзину."""
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as db:
        token, cart_id = guest_cart.ensure_guest_cart(db, None)
        _product_id, variant_id = _add_product(db, stock=5)
        db.execute(
            "INSERT INTO guest_cart_items (cart_id, variant_id, qty) "
            "VALUES (%s, %s, %s)",
            (cart_id, variant_id, 1),
        )
        # Подпись токена ещё годна, а запись корзины просрочена.
        db.execute(
            "UPDATE guest_carts "
            "SET created_at = now() - INTERVAL '9 hours', "
            "    expires_at = now() - INTERVAL '1 hour' "
            "WHERE id = %s",
            (cart_id,),
        )
        carts_before = _guest_cart_count(db)

    payload: dict = {}
    csrf = security.ensure_csrf(payload)
    web.cookies.set(security.SESSION_COOKIE_NAME, security.sign_payload(payload))
    web.cookies.set(guest_cart.GUEST_CART_COOKIE_NAME, token)

    response = web.post(
        "/cart/remove",
        data={"csrf_token": csrf, "variant_id": variant_id},
        follow_redirects=False,
    )

    assert response.status_code == 303
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as db:
        assert _guest_cart_count(db) == carts_before
        assert guest_cart.get_items(db, cart_id) != []


def test_guest_cart_remove_with_merged_token_creates_no_cart(web, dsn) -> None:
    """Удаление по слитому токену ничего не пишет и не заводит корзину."""
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as db:
        token, cart_id = guest_cart.ensure_guest_cart(db, None)
        _product_id, variant_id = _add_product(db, stock=5)
        user_id = _add_user(db)
        db.execute(
            "INSERT INTO guest_cart_items (cart_id, variant_id, qty) "
            "VALUES (%s, %s, %s)",
            (cart_id, variant_id, 1),
        )
        assert guest_cart.merge_on_login(db, token, user_id) == 1
        carts_before = _guest_cart_count(db)

    payload: dict = {}
    csrf = security.ensure_csrf(payload)
    web.cookies.set(security.SESSION_COOKIE_NAME, security.sign_payload(payload))
    web.cookies.set(guest_cart.GUEST_CART_COOKIE_NAME, token)

    response = web.post(
        "/cart/remove",
        data={"csrf_token": csrf, "variant_id": variant_id},
        follow_redirects=False,
    )

    assert response.status_code == 303
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as db:
        assert _guest_cart_count(db) == carts_before
        assert _cart_qty(db, user_id, variant_id) == 1
        assert guest_cart.get_items(db, cart_id) != []


# --- /cart/add: слитая корзина не заводит корзину-сироту ----------------------


def test_cart_add_after_concurrent_merge_returns_409_no_orphan_cart(
    web, dsn, monkeypatch
) -> None:
    """Добавление в только что слитую корзину — 409, а не ложный успех.

    Пока обработчик проверял токен, вход из другой вкладки перенёс корзину в
    аккаунт, и add_item получает GuestCartMerged. Заводить новую гостевую
    корзину в этот момент нельзя: клиент уже вошёл, и позиция осела бы в
    корзине-сироте, которую он никогда не увидит. Ответ — 409 с просьбой
    обновить страницу и повторить добавление; в базе не появляется ни новой
    корзины, ни позиции, ни cookie.
    """
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as db:
        token, cart_id = guest_cart.ensure_guest_cart(db, None)
        _product_id, variant_id = _add_product(db, stock=5)
        user_id = _add_user(db)
        carts_before = _guest_cart_count(db)

    real_add_item = guest_cart.add_item

    def merge_then_add(conn, cart, variant, qty) -> None:
        # Слияние, случившееся между ensure_guest_cart и add_item.
        with psycopg.connect(dsn, autocommit=True) as other:
            other.execute(
                "UPDATE guest_carts SET merged_user_id = %s WHERE id = %s",
                (user_id, cart),
            )
        real_add_item(conn, cart, variant, qty)

    monkeypatch.setattr(guest_cart, "add_item", merge_then_add)

    payload: dict = {}
    csrf = security.ensure_csrf(payload)
    web.cookies.set(security.SESSION_COOKIE_NAME, security.sign_payload(payload))
    web.cookies.set(guest_cart.GUEST_CART_COOKIE_NAME, token)

    response = web.post(
        "/cart/add",
        data={"csrf_token": csrf, "variant_id": variant_id, "qty": 1},
        follow_redirects=False,
    )

    assert response.status_code == 409
    assert "Обновите страницу" in response.json()["detail"]
    # Cookie новой корзины клиенту не выдаётся: ложного успеха нет.
    assert response.cookies.get(guest_cart.GUEST_CART_COOKIE_NAME) is None

    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as db:
        assert _guest_cart_count(db) == carts_before
        assert guest_cart.get_items(db, cart_id) == []
        assert _cart_qty(db, user_id, variant_id) is None


def test_checkout_rejects_blank_recipient_and_address(conn) -> None:
    user_id = _add_user(conn)
    _product_id, variant_id = _add_product(conn)
    _put_in_cart(conn, user_id, variant_id, 1)

    with pytest.raises(ValueError):
        shop.checkout(conn, user_id, "   ", "Адрес")
    with pytest.raises(ValueError):
        shop.checkout(conn, user_id, "Получатель", "")

    assert _order_count(conn, user_id) == 0
    assert _cart_count(conn, user_id) == 1


def test_checkout_shortage_changes_nothing(conn) -> None:
    user_id = _add_user(conn)
    _product_id, variant_id = _add_product(conn, stock=2)
    _put_in_cart(conn, user_id, variant_id, 3)

    with pytest.raises(ValueError, match="Недостаточно остатка"):
        shop.checkout(conn, user_id, "Получатель", "Адрес")

    assert _order_count(conn, user_id) == 0
    assert _stock(conn, variant_id) == 2
    assert _cart_count(conn, user_id) == 1


def test_two_buyers_last_variant_second_checkout_fails(conn) -> None:
    first = _add_user(conn)
    second = _add_user(conn)
    _product_id, variant_id = _add_product(conn, stock=1)
    _put_in_cart(conn, first, variant_id, 1)
    _put_in_cart(conn, second, variant_id, 1)

    shop.checkout(conn, first, "Первый", "Адрес")

    with pytest.raises(ValueError, match="Недостаточно остатка"):
        shop.checkout(conn, second, "Второй", "Адрес")

    assert _order_count(conn, first) == 1
    assert _order_count(conn, second) == 0
    assert _stock(conn, variant_id) == 0
    # Корзина второго не тронута — заказ не состоялся.
    assert _cart_count(conn, second) == 1


def test_for_update_blocks_second_checkout_until_first_commits(dsn: str) -> None:
    """FOR UPDATE держит строку варианта до коммита первого заказа.

    Первое соединение оформляет заказ внутри уже открытой транзакции (значит,
    checkout работает через SAVEPOINT и не фиксирует её сам). Второй покупатель
    в отдельном потоке обязан ждать на SELECT ... FOR UPDATE, а после коммита
    увидеть уменьшенный остаток и получить ValueError.
    """
    conn1 = psycopg.connect(dsn, row_factory=dict_row)
    try:
        first = _add_user(conn1)
        second = _add_user(conn1)
        _product_id, variant_id = _add_product(conn1, stock=1)
        _put_in_cart(conn1, first, variant_id, 1)
        _put_in_cart(conn1, second, variant_id, 1)
        conn1.commit()

        # Начать транзакцию, чтобы checkout взял SAVEPOINT и не закоммитил.
        conn1.execute("SELECT 1")
        order = shop.checkout(conn1, first, "Первый", "Адрес")
        assert order["id"]
        assert conn1.info.transaction_status == pq.TransactionStatus.INTRANS

        outcome: dict = {}
        connected = threading.Event()

        def second_checkout() -> None:
            worker = psycopg.connect(dsn, row_factory=dict_row)
            try:
                connected.set()
                shop.checkout(worker, second, "Второй", "Адрес")
                outcome["ok"] = True
            except Exception as exc:  # noqa: BLE001 — результат проверяется ниже
                outcome["error"] = exc
            finally:
                worker.rollback()
                worker.close()

        thread = threading.Thread(target=second_checkout)
        thread.start()
        try:
            assert connected.wait(timeout=5), "второе соединение не открылось"
            time.sleep(0.6)
            # Пока первый заказ не зафиксирован, второй висит на блокировке.
            assert thread.is_alive(), "второй checkout не заблокировался на FOR UPDATE"
        finally:
            conn1.commit()
        thread.join(timeout=10)
        assert not thread.is_alive(), "второй checkout не дождался коммита"

        assert "ok" not in outcome
        assert isinstance(outcome.get("error"), ValueError)

        assert _stock(conn1, variant_id) == 0
        assert _order_count(conn1, first) == 1
        assert _order_count(conn1, second) == 0
    finally:
        conn1.close()


# --- Баллы при оформлении ---------------------------------------------------


def test_points_over_thirty_percent_raises_and_changes_nothing(conn) -> None:
    user_id = _add_user(conn, points=1000)
    _product_id, variant_id = _add_product(conn, price="100.00", stock=5)
    _put_in_cart(conn, user_id, variant_id, 1)

    # 30 % от 100 — это 30, списать 31 нельзя.
    with pytest.raises(ValueError):
        shop.checkout(conn, user_id, "Получатель", "Адрес", points_to_spend=31)

    assert _order_count(conn, user_id) == 0
    assert _balance(conn, user_id) == 1000
    assert _stock(conn, variant_id) == 5
    assert _cart_count(conn, user_id) == 1

    # Ровно 30 — граница, проходит.
    order = shop.checkout(
        conn, user_id, "Получатель", "Адрес", points_to_spend=30
    )
    assert order["points_spent"] == 30
    assert _balance(conn, user_id) == 970


def test_points_over_balance_raises(conn) -> None:
    user_id = _add_user(conn, points=50)
    _product_id, variant_id = _add_product(conn, price="1000.00", stock=5)
    _put_in_cart(conn, user_id, variant_id, 1)

    # 30 % от 1000 = 300, но на балансе только 50.
    with pytest.raises(ValueError):
        shop.checkout(conn, user_id, "Получатель", "Адрес", points_to_spend=51)

    assert _order_count(conn, user_id) == 0
    assert _balance(conn, user_id) == 50
    assert _cart_count(conn, user_id) == 1


def test_negative_points_raises(conn) -> None:
    user_id = _add_user(conn)
    _product_id, variant_id = _add_product(conn)
    _put_in_cart(conn, user_id, variant_id, 1)

    with pytest.raises(ValueError):
        shop.checkout(conn, user_id, "Получатель", "Адрес", points_to_spend=-1)

    assert _order_count(conn, user_id) == 0


# --- Идемпотентность токена -------------------------------------------------


def test_repeated_checkout_token_returns_single_order(conn) -> None:
    user_id = _add_user(conn, points=1000)
    _product_id, variant_id = _add_product(conn, price="200.00", stock=5)
    _put_in_cart(conn, user_id, variant_id, 2)
    token = str(uuid.uuid4())

    first = shop.checkout(
        conn, user_id, "Получатель", "Адрес", points_to_spend=100, checkout_token=token
    )
    # Повторная отправка формы: корзина уже пуста, но заказ находится по токену.
    second = shop.checkout(
        conn, user_id, "Получатель", "Адрес", points_to_spend=100, checkout_token=token
    )

    assert second["id"] == first["id"]
    assert _order_count(conn, user_id) == 1
    assert _stock(conn, variant_id) == 3
    assert _balance(conn, user_id) == 900
    assert _ledger(conn, first["id"]) == [{"kind": "spend", "amount": -100}]


def test_concurrent_same_token_returns_single_order(dsn: str) -> None:
    """Два одновременных запроса с одним токеном дают ровно один заказ.

    Первый держит транзакцию открытой; второй ждёт на FOR UPDATE, а после
    коммита находит заказ по токену и возвращает его же (не «корзина пуста»).
    """
    conn1 = psycopg.connect(dsn, row_factory=dict_row)
    try:
        user_id = _add_user(conn1, points=1000)
        _product_id, variant_id = _add_product(conn1, price="200.00", stock=5)
        _put_in_cart(conn1, user_id, variant_id, 1)
        token = str(uuid.uuid4())
        conn1.commit()

        conn1.execute("SELECT 1")
        first = shop.checkout(
            conn1, user_id, "Получатель", "Адрес", checkout_token=token
        )

        outcome: dict = {}
        connected = threading.Event()

        def duplicate() -> None:
            worker = psycopg.connect(dsn, row_factory=dict_row)
            try:
                connected.set()
                outcome["order"] = shop.checkout(
                    worker, user_id, "Получатель", "Адрес", checkout_token=token
                )
            except Exception as exc:  # noqa: BLE001 — проверяется ниже
                outcome["error"] = exc
            finally:
                worker.rollback()
                worker.close()

        thread = threading.Thread(target=duplicate)
        thread.start()
        try:
            assert connected.wait(timeout=5)
            time.sleep(0.6)
            assert thread.is_alive(), "дубль не заблокировался на FOR UPDATE"
        finally:
            conn1.commit()
        thread.join(timeout=10)
        assert not thread.is_alive()

        assert "error" not in outcome
        assert outcome["order"]["id"] == first["id"]
        assert _order_count(conn1, user_id) == 1
        assert _stock(conn1, variant_id) == 4
    finally:
        conn1.close()


def test_checkout_token_of_another_buyer_is_rejected(conn) -> None:
    owner = _add_user(conn)
    stranger = _add_user(conn)
    _product_id, variant_id = _add_product(conn, stock=5)
    _put_in_cart(conn, owner, variant_id, 1)
    token = str(uuid.uuid4())

    shop.checkout(conn, owner, "Владелец", "Адрес", checkout_token=token)

    _put_in_cart(conn, stranger, variant_id, 1)
    with pytest.raises(ValueError, match="другим покупателем"):
        shop.checkout(conn, stranger, "Чужой", "Адрес", checkout_token=token)

    assert _order_count(conn, stranger) == 0
    assert _stock(conn, variant_id) == 4


def test_malformed_checkout_token_raises(conn) -> None:
    user_id = _add_user(conn)
    _product_id, variant_id = _add_product(conn)
    _put_in_cart(conn, user_id, variant_id, 1)

    with pytest.raises(ValueError, match="checkout_token"):
        shop.checkout(conn, user_id, "Получатель", "Адрес", checkout_token="not-a-uuid")

    assert _order_count(conn, user_id) == 0


# --- Начисление при completed ----------------------------------------------


def test_earn_only_on_completed_and_floors(conn) -> None:
    user_id = _add_user(conn)
    _product_id, variant_id = _add_product(conn, price="199.00", stock=5)
    _put_in_cart(conn, user_id, variant_id, 1)

    order = shop.checkout(conn, user_id, "Получатель", "Адрес")
    order_id = order["id"]

    # floor(5 % от 199) = floor(9.95) = 9, но пока заказ не выполнен — 0.
    assert order["points_earned"] == 9
    assert _balance(conn, user_id) == 0
    assert _ledger(conn, order_id) == []

    assert shop.admin_set_status(conn, order_id, "accepted") is True
    assert _balance(conn, user_id) == 0

    assert shop.admin_set_status(conn, order_id, "completed") is True
    assert _balance(conn, user_id) == 9
    assert _ledger(conn, order_id) == [{"kind": "earn", "amount": 9}]

    # Повторное completed невалидно — второго начисления нет.
    assert shop.admin_set_status(conn, order_id, "completed") is False
    assert _balance(conn, user_id) == 9
    assert len(_ledger(conn, order_id)) == 1


def test_admin_invalid_transitions(conn) -> None:
    user_id = _add_user(conn)
    _product_id, variant_id = _add_product(conn)
    _put_in_cart(conn, user_id, variant_id, 1)
    order_id = shop.checkout(conn, user_id, "Получатель", "Адрес")["id"]

    # new нельзя сразу завершить или вернуть в new.
    assert shop.admin_set_status(conn, order_id, "completed") is False
    assert shop.admin_set_status(conn, order_id, "new") is False
    assert shop.admin_set_status(conn, 999_999, "accepted") is False
    assert _status(conn, order_id) == "new"

    assert shop.admin_set_status(conn, order_id, "accepted") is True
    assert shop.admin_set_status(conn, order_id, "new") is False
    assert shop.admin_set_status(conn, order_id, "accepted") is False


# --- Отмена покупателем -----------------------------------------------------


def test_customer_cancel_new_refunds_once(conn) -> None:
    user_id = _add_user(conn, points=1000)
    stranger = _add_user(conn)
    _product_id, variant_id = _add_product(conn, price="200.00", stock=5)
    _put_in_cart(conn, user_id, variant_id, 2)

    order = shop.checkout(
        conn, user_id, "Получатель", "Адрес", points_to_spend=100
    )
    order_id = order["id"]
    assert _stock(conn, variant_id) == 3
    assert _balance(conn, user_id) == 900

    # Чужой покупатель отменить не может.
    assert shop.cancel_order(conn, order_id, stranger) is False
    assert _status(conn, order_id) == "new"
    assert _stock(conn, variant_id) == 3

    assert shop.cancel_order(conn, order_id, user_id) is True
    assert _status(conn, order_id) == "cancelled"
    assert _stock(conn, variant_id) == 5
    assert _balance(conn, user_id) == 1000
    assert _ledger(conn, order_id) == [
        {"kind": "spend", "amount": -100},
        {"kind": "refund", "amount": 100},
    ]

    # Повторная отмена — False, двойного возврата нет.
    assert shop.cancel_order(conn, order_id, user_id) is False
    assert _stock(conn, variant_id) == 5
    assert _balance(conn, user_id) == 1000
    assert len(_ledger(conn, order_id)) == 2


def test_customer_cannot_cancel_accepted_order(conn) -> None:
    user_id = _add_user(conn)
    _product_id, variant_id = _add_product(conn, stock=5)
    _put_in_cart(conn, user_id, variant_id, 1)
    order_id = shop.checkout(conn, user_id, "Получатель", "Адрес")["id"]
    shop.admin_set_status(conn, order_id, "accepted")

    assert shop.cancel_order(conn, order_id, user_id) is False
    assert _status(conn, order_id) == "accepted"
    assert _stock(conn, variant_id) == 4


# --- Отклонение и отмена администратором -----------------------------------


def test_admin_reject_refunds_once(conn) -> None:
    user_id = _add_user(conn, points=1000)
    _product_id, variant_id = _add_product(conn, price="200.00", stock=5)
    _put_in_cart(conn, user_id, variant_id, 2)
    order_id = shop.checkout(
        conn, user_id, "Получатель", "Адрес", points_to_spend=100
    )["id"]

    assert shop.admin_set_status(conn, order_id, "accepted") is True
    assert shop.admin_set_status(conn, order_id, "rejected") is True

    assert _status(conn, order_id) == "rejected"
    assert _stock(conn, variant_id) == 5
    assert _balance(conn, user_id) == 1000
    assert _ledger(conn, order_id) == [
        {"kind": "spend", "amount": -100},
        {"kind": "refund", "amount": 100},
    ]

    # Отклонённый заказ закрыт: ни повторный rejected, ни отмена не проходят.
    assert shop.admin_set_status(conn, order_id, "rejected") is False
    assert shop.cancel_order(conn, order_id, by_admin=True) is False
    assert _stock(conn, variant_id) == 5
    assert _balance(conn, user_id) == 1000
    assert len(_ledger(conn, order_id)) == 2


def test_admin_cancel_accepted_refunds(conn) -> None:
    user_id = _add_user(conn, points=500)
    _product_id, variant_id = _add_product(conn, price="100.00", stock=5)
    _put_in_cart(conn, user_id, variant_id, 1)
    order_id = shop.checkout(
        conn, user_id, "Получатель", "Адрес", points_to_spend=30
    )["id"]

    assert shop.admin_set_status(conn, order_id, "accepted") is True
    assert shop.cancel_order(conn, order_id, by_admin=True) is True

    assert _status(conn, order_id) == "cancelled"
    assert _stock(conn, variant_id) == 5
    assert _balance(conn, user_id) == 500
    assert _ledger(conn, order_id)[-1] == {"kind": "refund", "amount": 30}


# --- Порядок блокировок при возврате остатков -------------------------------


def test_refund_locks_variants_in_product_then_variant_order(dsn: str) -> None:
    """Возврат остатков блокирует варианты в порядке (product_id, variant_id).

    Порядок должен совпадать с shop.checkout и guest_cart.merge_on_login, а не
    идти по номеру variant_id: иначе встречные возврат и заказ с общими
    вариантами берут блокировки в обратном порядке и могут взаимно
    заблокироваться. Тест держит строку, которую возврат обязан взять первой;
    второй вариант заказа в этот момент обязан остаться свободным.
    """
    conn1 = psycopg.connect(dsn, row_factory=dict_row)
    lock_conn = psycopg.connect(dsn, row_factory=dict_row)
    try:
        user_id = _add_user(conn1)
        early_product = _add_product_row(conn1, "Ранний товар")
        late_product = _add_product_row(conn1, "Поздний товар")
        # Вариант позднего товара получает меньший id, раннего — больший:
        # сортировка по variant_id обратна согласованному порядку блокировок.
        late_variant = _add_variant_row(conn1, late_product, color="White")
        early_variant = _add_variant_row(conn1, early_product, color="Black")
        assert late_variant < early_variant

        _put_in_cart(conn1, user_id, early_variant, 1)
        _put_in_cart(conn1, user_id, late_variant, 1)
        order_id = shop.checkout(conn1, user_id, "Получатель", "Адрес")["id"]
        conn1.commit()
        assert _stock(conn1, early_variant) == 4
        assert _stock(conn1, late_variant) == 4

        # Держим строку, которую возврат обязан взять первой: у раннего
        # товара, хотя номер его варианта больше.
        lock_conn.execute("SELECT 1")
        lock_conn.execute(
            "SELECT id FROM product_variants WHERE id = %s FOR UPDATE",
            (early_variant,),
        )

        outcome: dict = {}
        connected = threading.Event()

        def refund() -> None:
            worker = psycopg.connect(dsn, row_factory=dict_row)
            try:
                connected.set()
                outcome["ok"] = shop.cancel_order(worker, order_id, by_admin=True)
                worker.commit()
            except Exception as exc:  # noqa: BLE001 — проверяется ниже
                outcome["error"] = exc
            finally:
                worker.rollback()
                worker.close()

        thread = threading.Thread(target=refund, daemon=True)
        thread.start()
        try:
            assert connected.wait(timeout=5), "соединение не открылось"
            time.sleep(0.6)
            assert thread.is_alive(), (
                "возврат не заблокировался на удерживаемом варианте"
            )
            # Второй вариант заказа ещё не заблокирован: возврат ждёт первый
            # по (product_id, variant_id), а не по номеру variant_id.
            try:
                with conn1.cursor() as cur:
                    cur.execute(
                        "SELECT id FROM product_variants "
                        "WHERE id = %s FOR UPDATE NOWAIT",
                        (late_variant,),
                    )
                    cur.fetchone()
            except psycopg.errors.LockNotAvailable:
                pytest.fail(
                    "возврат заблокировал вариант в порядке variant_id, "
                    "а не (product_id, variant_id)"
                )
            finally:
                conn1.rollback()
        finally:
            lock_conn.commit()

        thread.join(timeout=10)
        assert not thread.is_alive(), "возврат не дождался коммита"
        assert outcome.get("ok") is True, outcome
        assert _stock(conn1, early_variant) == 5
        assert _stock(conn1, late_variant) == 5
        assert _status(conn1, order_id) == "cancelled"
    finally:
        conn1.close()
        lock_conn.close()


# --- Ограничения ledger -----------------------------------------------------


def test_ledger_unique_and_check_constraints(conn) -> None:
    user_id = _add_user(conn, points=1000)
    _product_id, variant_id = _add_product(conn)
    _put_in_cart(conn, user_id, variant_id, 1)
    # Списываем баллы, чтобы в ledger уже была проводка spend.
    order_id = shop.checkout(
        conn, user_id, "Получатель", "Адрес", points_to_spend=10
    )["id"]

    # Вторая проводка того же вида запрещена UNIQUE (order_id, kind).
    with pytest.raises(psycopg.errors.UniqueViolation):
        with conn.transaction():
            conn.execute(
                "INSERT INTO points_ledger (order_id, kind, amount) "
                "VALUES (%s, 'spend', -1)",
                (order_id,),
            )

    # Начисление не может быть отрицательным, вид — только из списка.
    with pytest.raises(psycopg.errors.CheckViolation):
        with conn.transaction():
            conn.execute(
                "INSERT INTO points_ledger (order_id, kind, amount) "
                "VALUES (%s, 'earn', -1)",
                (order_id,),
            )
    with pytest.raises(psycopg.errors.CheckViolation):
        with conn.transaction():
            conn.execute(
                "INSERT INTO points_ledger (order_id, kind, amount) "
                "VALUES (%s, 'gift', 1)",
                (order_id,),
            )

    # После отката savepoint транзакция жива, заказ по-прежнему читается.
    assert _status(conn, order_id) == "new"


# --- Изоляция заказов -------------------------------------------------------


def test_orders_are_visible_only_to_their_owner(conn) -> None:
    first = _add_user(conn)
    second = _add_user(conn)
    _product_id, variant_id = _add_product(conn, stock=10)

    _put_in_cart(conn, first, variant_id, 1)
    first_order = shop.checkout(conn, first, "Первый", "Адрес")["id"]
    _put_in_cart(conn, second, variant_id, 1)
    second_order = shop.checkout(conn, second, "Второй", "Адрес")["id"]

    assert [o["id"] for o in shop.get_user_orders(conn, first)] == [first_order]
    assert [o["id"] for o in shop.get_user_orders(conn, second)] == [second_order]
    assert shop.get_order(conn, first_order, second) is None
    assert shop.get_order(conn, second_order, first) is None
    assert shop.get_order(conn, 999_999, first) is None
    assert len(shop.order_positions(conn, second_order)) == 1
